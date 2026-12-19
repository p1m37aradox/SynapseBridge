import asyncio
import httpx
import json
import os
import subprocess
import time
import logging
from pathlib import Path

os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("CHROMA_TELEMETRY_IMPL", "none")
os.environ.setdefault("POSTHOG_DISABLED", "1")
os.environ.setdefault("ORT_LOG_SEVERITY_LEVEL", "3")
logging.basicConfig(level=logging.WARNING)

from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters

OLLAMA_URL = "http://localhost:11434/api/chat"
MODEL_NAME = "qwen3.5:2b"
MAX_TOOL_STEPS = 5
DEFAULT_BROWSE_ROOT = "/mnt/SynapseBridge" if os.path.isdir("/mnt/SynapseBridge") else os.getcwd()
PALACE_PATH = os.environ.get("MEMPALACE_PALACE", "/mnt/SynapseBridge/palace")

AUTOLOAD_ON_START = True
AUTOSAVE_ON_STOP = True
PRECOMPACT_MAX_MESSAGES = 6

#HALF WAS 2800
PRECOMPACT_MAX_CHARS = 1400
PRECOMPACT_CTX_RATIO = 0.55

MAX_PREVIEW_ENTRIES = 25
FULL_LISTING_PATH = Path("/tmp/synapse_last_dir_listing.json")

DIARY_DEFAULT_LAST_N = 3
DIARY_MAX_LINES = 250
DIARY_MAX_TOKENS = 500
SNIPPET_CONTEXT_LINES = 20
CHARS_PER_TOKEN_EST = 4
MAX_TOOL_RESULT_CHARS = DIARY_MAX_TOKENS * CHARS_PER_TOKEN_EST

stream = True
think = False
keep_alive = -1
num_ctx = 3072
num_batch = 256
num_predict = 512
temperature = 0.2
top_p = 0.8

SAVE_HOOK_SCRIPT = os.environ.get("MEMPAL_SAVE_HOOK", "/path/to/mempalace/hooks/mempal_save_hook.sh")
PRECOMPACT_HOOK_SCRIPT = os.environ.get("MEMPAL_PRECOMPACT_HOOK", "/path/to/mempalace/hooks/mempal_precompact_hook.sh")

MEMORY_KEYWORDS = {
    "remember", "save", "store", "recall", "forget", "search",
    "memory", "memories", "memorize", "retrieve", "find", "lookup",
    "diary", "note", "notes", "journal", "wake", "status"
}
DIRECTORY_KEYWORDS = {
    "file", "files", "folder", "folders", "directory", "directories",
    "dir", "ls", "tree", "path", "scripts", "repo", "read", "open", "view", "cat", "inspect", "write", "edit", "update", "create", "append"
}

NO_TOOL_PHRASES = {
    "do not execute", "don't execute", "do not run", "don't run",
    "do not call", "don't call", "do not use", "don't use",
    "skip tools", "skip tool", "no tools", "no tool"
}


def estimate_messages_tokens(messages: list) -> int:
    total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    return (total_chars // CHARS_PER_TOKEN_EST) + (len(messages) * 12)


def should_precompact(messages: list) -> bool:
    est_tokens = estimate_messages_tokens(messages)
    total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    return (
        est_tokens >= int(num_ctx * PRECOMPACT_CTX_RATIO)
        or len(messages) > PRECOMPACT_MAX_MESSAGES
        or total_chars > PRECOMPACT_MAX_CHARS
    )


def extract_target_snippets(
    text: str,
    query: str,
    ctx_lines: int = SNIPPET_CONTEXT_LINES,
    max_lines: int = DIARY_MAX_LINES,
) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    terms = [w.strip(".,?!()[]{}:'\"/").lower() for w in query.split() if len(w) >= 3]
    terms = [t for t in terms if t not in MEMORY_KEYWORDS and t not in DIRECTORY_KEYWORDS]
    if not terms:
        return "\n".join(lines[:max_lines]) + f"\n...[capped at {max_lines} lines]"

    matched_indices = set()
    for idx, line in enumerate(lines):
        low = line.lower()
        if any(t in low for t in terms):
            start = max(0, idx - ctx_lines)
            end = min(len(lines), idx + ctx_lines + 1)
            matched_indices.update(range(start, end))

    if not matched_indices:
        return "\n".join(lines[:max_lines]) + f"\n...[no keyword hit; capped at {max_lines} lines]"

    sorted_idx = sorted(matched_indices)[:max_lines]
    out, prev = [], None
    for i in sorted_idx:
        if prev is not None and i > prev + 1:
            out.append(f"... [gap lines {prev + 1}-{i}] ...")
        out.append(f"{i + 1}: {lines[i]}")
        prev = i
    return "\n".join(out)


def slice_diary_result_text(
    raw_text: str,
    query: str = "",
    max_lines: int = DIARY_MAX_LINES,
    max_tokens: int = DIARY_MAX_TOKENS,
) -> tuple[str, dict]:
    before_chars = len(raw_text)
    max_chars = max_tokens * CHARS_PER_TOKEN_EST
    try:
        data = json.loads(raw_text)
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            for entry in data["entries"]:
                content = entry.get("content")
                if isinstance(content, str):
                    entry["content"] = extract_target_snippets(content, query, max_lines=max_lines)
            trimmed = json.dumps(data, ensure_ascii=False)
        else:
            trimmed = extract_target_snippets(raw_text, query, max_lines=max_lines)
    except Exception:
        trimmed = extract_target_snippets(raw_text, query, max_lines=max_lines)

    if len(trimmed) > max_chars:
        trimmed = trimmed[:max_chars] + f"\n...[capped at ~{max_tokens} tokens]"

    return trimmed, {
        "before_chars": before_chars,
        "before_est_tokens": before_chars // CHARS_PER_TOKEN_EST,
        "after_chars": len(trimmed),
        "after_est_tokens": len(trimmed) // CHARS_PER_TOKEN_EST,
    }


def normalize_diary_write_args(tool_args: dict, fallback_text: str = "") -> dict:
    args = dict(tool_args or {})
    args["agent_name"] = "user"
    args.setdefault("topic", "agent_note")
    entry_val = args.get("entry")
    if not isinstance(entry_val, str) or not entry_val.strip():
        for alias in ("content", "note", "text", "message", "summary"):
            alias_val = args.pop(alias, None)
            if isinstance(alias_val, str) and alias_val.strip():
                entry_val = alias_val.strip()
                break
            if alias_val is not None and not isinstance(alias_val, str):
                entry_val = json.dumps(alias_val)
                break
    if not isinstance(entry_val, str) or not entry_val.strip():
        entry_val = (
            f"Session note: {fallback_text.strip()[:500]}"
            if fallback_text and fallback_text.strip()
            else "Session checkpoint note."
        )
    args["entry"] = entry_val.strip()
    return args


def normalize_diary_read_args(tool_args: dict, default_last_n: int = DIARY_DEFAULT_LAST_N) -> dict:
    args = dict(tool_args or {})
    if not isinstance(args.get("agent_name"), str) or not args["agent_name"].strip():
        args["agent_name"] = "user"
    if "last_n" not in args or args["last_n"] is None:
        args["last_n"] = default_last_n
    else:
        try:
            args["last_n"] = max(1, min(int(args["last_n"]), default_last_n))
        except (ValueError, TypeError):
            args["last_n"] = default_last_n
    return args


def run_hook_script(script_path: str, event_name: str, payload: dict):
    if not script_path or not os.path.isfile(script_path) or not os.access(script_path, os.X_OK):
        return
    try:
        env = os.environ.copy()
        env["MEMPALACE_PALACE"] = PALACE_PATH
        env["SYNAPSE_HOOK_EVENT"] = event_name
        subprocess.run([script_path], input=json.dumps(payload), text=True, env=env, timeout=30, check=False)
    except Exception as e:
        print(f"Hook [{event_name}] skipped/failed: {e}")


def extract_tool_text(tool_result) -> str:
    if hasattr(tool_result, "content") and tool_result.content:
        if isinstance(tool_result.content, list):
            return "\n".join(getattr(item, "text", str(item)) for item in tool_result.content)
        return getattr(tool_result.content, "text", str(tool_result.content))
    return ""

async def autoload_mempalace(session: ClientSession, valid_mcp_names: set) -> str:
    chunks = []
    if "mempalace_status" in valid_mcp_names:
        try:
            res = await session.call_tool(name="mempalace_status", arguments={})
            txt = extract_tool_text(res).strip()
            if txt:
                chunks.append(f"[Palace Status]\n{txt[:700]}")
        except Exception as e:
            chunks.append(f"[Palace Status unavailable: {e}]")
    if "mempalace_diary_read" in valid_mcp_names:
        try:
            res = await session.call_tool(
                name="mempalace_diary_read",
                arguments={"agent_name": "user", "last_n": DIARY_DEFAULT_LAST_N},
            )
            txt = extract_tool_text(res).strip()
            if txt:
                sliced_txt, _ = slice_diary_result_text(txt, max_lines=DIARY_MAX_LINES, max_tokens=300)
                chunks.append(f"[Recent Diary]\n{sliced_txt}")
        except Exception as e:
            chunks.append(f"[Diary read unavailable: {e}]")
    return "\n\n".join(chunks)


def build_compact_summary(messages: list, keep_last: int = 2) -> tuple[str, list]:
    system_msg = messages[0]
    conversation = messages[1:]
    if len(conversation) <= keep_last:
        return "", messages
    older, recent = conversation[:-keep_last], conversation[-keep_last:]
    lines = [f"{m.get('role', 'user')}: {' '.join(str(m.get('content', '')).split())[:180]}" for m in older]
    summary_text = " | ".join(lines)[-1200:]
    return summary_text, [system_msg, {"role": "system", "content": f"[PreCompact Checkpoint Summary]: {summary_text}"}] + recent


async def autosave_checkpoint(session: ClientSession, valid_mcp_names: set, messages: list, reason: str):
    non_system = [m for m in messages if m.get("role") != "system"]
    if not non_system:
        return
    compact_lines = [f"{m.get('role', 'user')}={' '.join(str(m.get('content', '')).split())[:150]}" for m in non_system[-6:]]
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    prefix = f"[SESSION_COMPLETED | {timestamp}] STATUS: COMPLETED | " if reason == "stop" else f"[{reason} | {timestamp}] "
    entry_text = (prefix + " || ".join(compact_lines))[:1200]
    hook_event = "PreCompact" if reason == "precompact" else "Stop"
    run_hook_script(PRECOMPACT_HOOK_SCRIPT if reason == "precompact" else SAVE_HOOK_SCRIPT, hook_event, {"reason": reason, "entry": entry_text})
    if "mempalace_diary_write" in valid_mcp_names:
        try:
            await session.call_tool(
                name="mempalace_diary_write",
                arguments=normalize_diary_write_args(
                    {"agent_name": "user", "topic": f"session_{reason}", "entry": entry_text},
                    fallback_text=entry_text,
                ),
            )
            print(f"Autosaved [{reason}] to MemPalace diary.")
        except Exception as e:
            print(f"Autosave [{reason}] failed: {e}")


def list_local_files(path: str = None, max_depth: int = 2) -> str:
    raw_path = path.strip() if isinstance(path, str) and path.strip() else DEFAULT_BROWSE_ROOT
    target = Path(os.path.expanduser(raw_path)).resolve()
    if not target.exists():
        return json.dumps({"error": f"Path not found: {target}"})
    if not target.is_dir():
        return json.dumps({"path": str(target), "type": "file", "size_bytes": target.stat().st_size})

    depth_limit = max(1, min(int(max_depth or 2), 3))
    base_parts = len(target.parts)
    entries = []
    for root, dirs, files in os.walk(target):
        root_path = Path(root)
        if len(root_path.parts) - base_parts >= depth_limit:
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if d not in {".git", "__pycache__", "venv", ".venv", "node_modules"})
        for d in dirs:
            entries.append({"type": "dir", "path": str((root_path / d).relative_to(target))})
        for f in sorted(files):
            fp = root_path / f
            try:
                size = fp.stat().st_size
            except OSError:
                size = None
            entries.append({"type": "file", "path": str(fp.relative_to(target)), "size_bytes": size})

    preview = entries[:MAX_PREVIEW_ENTRIES]
    saved_path = None
    if len(entries) > MAX_PREVIEW_ENTRIES:
        try:
            FULL_LISTING_PATH.parent.mkdir(parents=True, exist_ok=True)
            FULL_LISTING_PATH.write_text(
                json.dumps({"root": str(target), "total_count": len(entries), "entries": entries}, indent=2),
                encoding="utf-8",
            )
            saved_path = str(FULL_LISTING_PATH)
        except OSError:
            pass
    return json.dumps(
        {
            "root": str(target),
            "total_count": len(entries),
            "preview_count": len(preview),
            "truncated": len(entries) > MAX_PREVIEW_ENTRIES,
            "full_listing_file": saved_path,
            "entries": preview,
        },
        indent=2,
    )

def _resolve_safe_path(raw_path: str) -> Path:
    root = Path(DEFAULT_BROWSE_ROOT).resolve()
    target = Path(os.path.expanduser(raw_path.strip())).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"Access denied: {target} is outside {root}")
    return target


def read_local_file(path: str, start_line: int = 1, end_line: int = 200) -> str:
    if not path or not isinstance(path, str):
        return json.dumps({"error": "Missing 'path' argument."})
    try:
        target = _resolve_safe_path(path)
        if not target.is_file():
            return json.dumps({"error": f"File not found: {target}"})
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        s = max(1, int(start_line or 1))
        e = min(total, max(s, int(end_line or (s + 199))))
        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
        return f"File: {target} (lines {s}-{e} of {total})\n{numbered}"
    except Exception as e:
        return json.dumps({"error": str(e)})

def _confirm_disk_write(action_desc: str) -> bool:
    ans = input(f"\n[Confirm] {action_desc} Proceed? [y/N]: ").strip().lower()
    return ans in {"y", "yes"}


def write_local_file(path: str, content: str, mode: str = "overwrite") -> str:
    if not path or not isinstance(path, str):
        return json.dumps({"error": "Missing 'path' argument."})
    if content is None:
        return json.dumps({"error": "Missing 'content' argument."})
    try:
        target = _resolve_safe_path(path)
        text = str(content)
        if not _confirm_disk_write(f"{mode.upper()} {target} ({len(text)} bytes)"):
            return json.dumps({"status": "cancelled", "reason": "User declined write."})
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == "append" and target.exists():
            with target.open("a", encoding="utf-8") as f:
                f.write(text)
        else:
            target.write_text(text, encoding="utf-8")
        return json.dumps({"status": "ok", "path": str(target), "mode": mode, "bytes_written": len(text)})
    except Exception as e:
        return json.dumps({"error": str(e)})


def patch_local_file(path: str, old_text: str, new_text: str) -> str:
    if not path or not isinstance(path, str):
        return json.dumps({"error": "Missing 'path' argument."})
    if not isinstance(old_text, str) or not old_text:
        return json.dumps({"error": "Missing 'old_text' argument."})
    if new_text is None:
        return json.dumps({"error": "Missing 'new_text' argument."})
    try:
        target = _resolve_safe_path(path)
        if not target.is_file():
            return json.dumps({"error": f"File not found: {target}"})
        body = target.read_text(encoding="utf-8", errors="replace")
        matches = body.count(old_text)
        if matches != 1:
            return json.dumps({"error": f"Expected 1 match, found {matches}."})
        if not _confirm_disk_write(f"PATCH {target}"):
            return json.dumps({"status": "cancelled", "reason": "User declined patch."})
        target.write_text(body.replace(old_text, str(new_text), 1), encoding="utf-8")
        return json.dumps({"status": "ok", "path": str(target), "patched": True})
    except Exception as e:
        return json.dumps({"error": str(e)})
        
def grep_local_file(path: str, query: str, max_matches: int = 20) -> str:
    if not path or not isinstance(path, str):
        return json.dumps({"error": "Missing 'path' argument."})
    if not query or not isinstance(query, str):
        return json.dumps({"error": "Missing 'query' argument."})
    try:
        target = _resolve_safe_path(path)
        if not target.is_file():
            return json.dumps({"error": f"File not found: {target}"})
        q = query.lower()
        cap = max(1, min(int(max_matches or 20), 50))
        hits = []
        for idx, line in enumerate(target.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            if q in line.lower():
                hits.append(f"{idx}: {line[:200]}")
                if len(hits) >= cap:
                    break
        return json.dumps({"path": str(target), "query": query, "matches": hits}, indent=2)
    except Exception as e:
        return json.dumps({"error": str(e)})




def needs_tools(text: str) -> bool:
    lowered = text.lower()
    if any(phrase in lowered for phrase in NO_TOOL_PHRASES):
        return False
    return any(w in lowered for w in MEMORY_KEYWORDS) or any(w in lowered for w in DIRECTORY_KEYWORDS)


def build_tool_index(tools_response) -> str:
    lines = []
    for tool in getattr(tools_response, "tools", []) or []:
        desc = (tool.description or "").splitlines()[0]
        props = list(((getattr(tool, "inputSchema", {}) or {}).get("properties") or {}).keys())
        required = set((getattr(tool, "inputSchema", {}) or {}).get("required") or [])
        args_sig = ", ".join(f"{k}{'*' if k in required else ''}" for k in props)
        lines.append(f"- {tool.name}({args_sig}): {desc}")
    lines.append(f"- list_local_files(path, max_depth): List files/folders (capped preview; full list at {FULL_LISTING_PATH}).")
    lines.append("- read_local_file(path*, start_line, end_line): Read numbered lines from a local file.")
    lines.append("- gre0_local_file(path*, start_line, end_line): Read numbered lines from a local file.")
    lines.append("- write_local_file(path*, content*, mode): Write ('overwrite' or 'append') text to a local file.")
    lines.append("- patch_local_file(path*, old_text*, new_text*): Replace an exact unique text block in a file.")
    desc = (tool.description or "").splitlines()[0][:60]


    return "\n".join(lines)


async def stream_response(client, payload):
    full_content, final_message = "", {}
    async with client.stream("POST", OLLAMA_URL, json=payload, timeout=300.0) as response:
        if response.status_code != 200:
            print(f"\nServer Error ({response.status_code})")
            return "", None
        async for line in response.aiter_lines():
            if not line.strip():
                continue
            chunk = json.loads(line)
            msg = chunk.get("message", {})
            c = msg.get("content", "")
            if c:
                if not full_content:
                    print("\nQwen: ", end="", flush=True)
                print(c, end="", flush=True)
                full_content += c
            if chunk.get("done"):
                final_message = dict(msg)
                final_message["content"] = full_content
                for k in ("done_reason", "prompt_eval_count", "eval_count"):
                    if k in chunk:
                        final_message[k] = chunk[k]
                print()
    return full_content, final_message


async def route_tool(client, user_input, tool_index, step_history=None):
    history_block = ""
    if step_history:
        history_block = "\nTools already executed:\n" + "\n".join(
            f"- {h['tool']}({json.dumps(h['args'])}) -> {h['result'][:350]}" for h in step_history
        )
    router_sys = (
        "Agent=user. Select NEXT single tool or return {\"tool\": null} when done. "
        "Output JSON only: {\"tool\": \"name\", \"args\": {}} or {\"tool\": null}. "
        "READ BEFORE WRITE: never call write/diary tools before inspecting files/state. "
        "Prefer targeted search over full reads. "
        f"Root={DEFAULT_BROWSE_ROOT}, Palace={PALACE_PATH}."
    )
    router_messages = [
        {"role": "system", "content": router_sys},
        {"role": "user", "content": f"Tools:\n{tool_index}{history_block}\nRequest: {user_input}"},
    ]
    resp = await client.post(
        OLLAMA_URL,
        json={
            "model": MODEL_NAME,
            "messages": router_messages,
            "stream": False,
            "think": False,
            "keep_alive": keep_alive,
            "format": "json",
            "options": {
                "num_ctx": num_ctx,
                "num_batch": num_batch,
                "num_predict": 400,
                "temperature": 0.1,
                "top_p": top_p,
            },
        },
        timeout=500.0,
    )
    content = resp.json().get("message", {}).get("content", "").strip()
    try:
        parsed = json.loads(content.replace("```json", "").replace("```", "").strip())
        tool_name = parsed.get("tool")
        tool_args = parsed.get("args", {}) or {}
        if tool_name == "mempalace_diary_write":
            tool_args = normalize_diary_write_args(tool_args, fallback_text=user_input)
        elif tool_name == "mempalace_diary_read":
            tool_args = normalize_diary_read_args(tool_args)
        return tool_name, tool_args
    except Exception:
        return None, None


async def main():
    mcp_env = os.environ.copy()
    mcp_env["MEMPALACE_PALACE"] = PALACE_PATH
    server_params = StdioServerParameters(command="python", args=["-m", "mempalace.mcp_server"], env=mcp_env)
    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools_response = await session.list_tools()
            valid_mcp_names = {t.name for t in getattr(tools_response, "tools", []) or []}
            tool_index = build_tool_index(tools_response)
            system_content = (
                "You are the Synapse Bridge Agent using MemPalace (3072-token active cap). "
                "Always use agent_name='user'. Treat [SESSION_COMPLETED] entries as historical reference only; never auto-repeat completed sessions. "
                "Record verified facts, completed steps, and remaining steps in checkpoints. Use scratch_/spec_/master_ topics when paging multi-step work. "
                f"Never use /root/; root={DEFAULT_BROWSE_ROOT}, palace={PALACE_PATH}."
            )
            if AUTOLOAD_ON_START:
                loaded_ctx = await autoload_mempalace(session, valid_mcp_names)
                if loaded_ctx:
                    system_content += f"\n\n[AUTLOADED CONTEXT — Reference Only]\n{loaded_ctx}"
            messages = [{"role": "system", "content": system_content}]
            print("\n--- Chat Session Started (Type 'exit' to quit) ---")
            try:
                while True:
                    user_input = input("\nYou: ")
                    if user_input.strip().lower() == "exit":
                        break
                    if not user_input.strip():
                        continue
                    turn_start_idx = len(messages)
                    messages.append({"role": "user", "content": user_input})
                    async with httpx.AsyncClient() as client:
                        try:
                            step_history = []
                            if needs_tools(user_input):
                                for step in range(MAX_TOOL_STEPS):
                                    if should_precompact(messages):
                                        await autosave_checkpoint(session, valid_mcp_names, messages, reason="precompact")
                                        _, messages = build_compact_summary(messages, keep_last=2)
                                    tool_name, tool_args = await route_tool(client, user_input, tool_index, step_history=step_history)
                                    if not tool_name or any(h["tool"] == tool_name and h["args"] == tool_args for h in step_history):
                                        break
                                    if tool_name == "list_local_files":
                                        tool_text = list_local_files(path=tool_args.get("path"), max_depth=tool_args.get("max_depth", 2))
                                    elif tool_name == "read_local_file":
                                        tool_text = read_local_file(
                                            path=tool_args.get("path"),
                                            start_line=tool_args.get("start_line", 1),
                                            end_line=tool_args.get("end_line", 200),
                                        )
                                    elif tool_name == "write_local_file":
                                        tool_text = write_local_file(
                                            path=tool_args.get("path"),
                                            content=tool_args.get("content"),
                                            mode=tool_args.get("mode", "overwrite"),
                                        )
                                    elif tool_name == "patch_local_file":
                                        tool_text = patch_local_file(path=tool_args.get("path"),
                                        old_text=tool_args.get("old_text"),
                                        new_text=tool_args.get("new_text"),
                                        )
                                    elif tool_name in valid_mcp_names:
                                        tool_text = extract_tool_text(await session.call_tool(name=tool_name, arguments=tool_args)) or "OK"
                                    else:
                                        break
                                    if tool_name == "mempalace_diary_read":
                                        tool_text, stats = slice_diary_result_text(
                                            tool_text,
                                            query=user_input,
                                            max_lines=DIARY_MAX_LINES,
                                            max_tokens=DIARY_MAX_TOKENS,
                                        )
                                        print(f"Diary slice: {stats['before_est_tokens']} -> {stats['after_est_tokens']} est. tokens")
                                    elif tool_name == "read_local_file":
                                        if len(tool_text) > MAX_TOOL_RESULT_CHARS:
                                            tool_text = tool_text[:MAX_TOOL_RESULT_CHARS] + "\n...[truncated]"
                                    else:
                                        tool_text = extract_target_snippets(tool_text, user_input, max_lines=DIARY_MAX_LINES)
                                        if len(tool_text) > MAX_TOOL_RESULT_CHARS:
                                            tool_text = tool_text[:MAX_TOOL_RESULT_CHARS] + "\n...[truncated]"

                                    step_history.append({"tool": tool_name, "args": tool_args, "result": tool_text})
                                if step_history:
                                    before_tok = estimate_messages_tokens(messages)
                                    combined = "\n\n".join(f"Step {i+1} `{h['tool']}`:\n{h['result']}" for i, h in enumerate(step_history))
                                    messages.append({"role": "user", "content": f"Tool results:\n{combined}\nAnswer accurately using only these results."})
                                    print(f"Context est: {before_tok} -> {estimate_messages_tokens(messages)}/{num_ctx} tokens")
                            if should_precompact(messages):
                                await autosave_checkpoint(session, valid_mcp_names, messages, reason="precompact")
                                _, messages = build_compact_summary(messages, keep_last=2)
                            reply, final_msg = await stream_response(client, {
                                "model": MODEL_NAME,
                                "messages": messages,
                                "stream": stream,
                                "think": think,
                                "keep_alive": keep_alive,
                                "options": {
                                    "num_ctx": num_ctx,
                                    "num_batch": num_batch,
                                    "num_predict": num_predict,
                                    "temperature": temperature,
                                    "top_p": top_p,
                                },
                            })
                            if final_msg and "prompt_eval_count" in final_msg:
                                print(f"Tokens — prompt: {final_msg['prompt_eval_count']}/{num_ctx}, eval: {final_msg.get('eval_count', '?')}")
                            del messages[turn_start_idx:]
                            messages.append({"role": "user", "content": user_input})
                            if reply and reply.strip():
                                messages.append({"role": "assistant", "content": reply.strip()})
                        except Exception as e:
                            print(f"\nError: {type(e).__name__}: {e}")
                            del messages[turn_start_idx:]
            finally:
                if AUTOSAVE_ON_STOP:
                    await autosave_checkpoint(session, valid_mcp_names, messages, reason="stop")


if __name__ == "__main__":
    asyncio.run(main())