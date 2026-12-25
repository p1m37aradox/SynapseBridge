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
##MODEL_NAME = "qwen3.5:2b"
MODEL_NAME = "turintech/qwen3.5-2b-artemis:q5_k_m"
MAX_TOOL_STEPS = 100
DEFAULT_BROWSE_ROOT = "/mnt/SynapseBridge" if os.path.isdir("/mnt/SynapseBridge") else os.getcwd()
PALACE_PATH = os.environ.get("MEMPALACE_PALACE", "/mnt/SynapseBridge/palace")

AUTOLOAD_ON_START = True
AUTOSAVE_ON_STOP = True
PRECOMPACT_MAX_MESSAGES = 6

#WAS 2400
PRECOMPACT_MAX_CHARS = 2041
PRECOMPACT_CTX_RATIO = 0.55

MAX_PREVIEW_ENTRIES = 25
FULL_LISTING_PATH = Path("/tmp/synapse_last_dir_listing.json")
THINK_CHECKPOINT_PATH = Path("/tmp/synapse_think_checkpoint.json")
THINK_RESUME_HOPS = 2

DIARY_DEFAULT_LAST_N = 3
DIARY_MAX_LINES = 250
DIARY_MAX_TOKENS = 500
SNIPPET_CONTEXT_LINES = 20
CHARS_PER_TOKEN_EST = 4
MAX_TOOL_RESULT_CHARS = DIARY_MAX_TOKENS * CHARS_PER_TOKEN_EST

stream = True
think = True
keep_alive = -1
num_ctx = 4082
num_batch = 256
num_predict = 1024
temperature = 0.6
top_p = 0.95
top_k = 20
min_p = 0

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
TOOL_CAPABILITY_KEYWORDS = {"tools", "tool", "api", "apis", "capabilities", "commands"}

NO_TOOL_PHRASES = {
    "do not execute", "don't execute", "do not run", "don't run",
    "do not call", "don't call", "do not use", "don't use",
    "skip tools", "skip tool", "no tools", "no tool"
}

LOCAL_FS_TOOLS = (
    "list_local_files",
    "read_local_file",
    "grep_local_file",
    "write_local_file",
    "patch_local_file",
)

AUDIT_KEYWORDS = {"audit", "mismatch", "missing", "where is", "locate", "verify path", "check path"}


def is_fs_audit_request(text: str) -> bool:
    lowered = text.lower()
    return any(k in lowered for k in AUDIT_KEYWORDS)


NEW_SESSION_ON_START = os.environ.get("SYNAPSE_NEW_SESSION", "").strip().lower() in {"1", "true", "yes"}


def is_new_session_prompt(text: str) -> bool:
    cleaned = " ".join(text.strip().lower().split())
    return cleaned in {"new session", "/new", "start new session"} or cleaned.startswith("new session ")


def classify_intent(text: str) -> str:
    lowered = text.lower()
    has_fs = any(w in lowered for w in DIRECTORY_KEYWORDS)
    has_mem = any(w in lowered for w in MEMORY_KEYWORDS)
    if has_fs and not has_mem:
        return "fs"
    if has_mem and not has_fs:
        return "memory"
    return "both"


def filter_tool_index(tool_index: str, mode: str) -> str:
    lines = tool_index.splitlines()
    if mode == "fs":
        return "\n".join(l for l in lines if any(l.startswith(f"- {t}(") for t in LOCAL_FS_TOOLS))
    if mode == "memory":
        return "\n".join(l for l in lines if not any(l.startswith(f"- {t}(") for t in LOCAL_FS_TOOLS))
    return tool_index


def estimate_messages_tokens(messages: list) -> int:
    total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    return (total_chars // CHARS_PER_TOKEN_EST) + (len(messages) * 12)


def should_precompact(messages: list) -> bool:
    est_tokens = estimate_messages_tokens(messages)
    convo_chars = sum(len(str(m.get("content", ""))) for m in messages[1:])
    return (
        est_tokens >= int(num_ctx * PRECOMPACT_CTX_RATIO)
        or len(messages) > PRECOMPACT_MAX_MESSAGES
        or convo_chars > PRECOMPACT_MAX_CHARS
    )


def save_think_checkpoint(user_input: str, thinking_text: str, reason: str) -> str:
    tail = thinking_text[-1800:] if thinking_text else ""
    payload = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason,
        "prompt": user_input[:400],
        "thinking_tail": tail,
    }
    try:
        THINK_CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
        THINK_CHECKPOINT_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return tail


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


def summarize_fs_step_for_diary(step: dict) -> str:
    tool = step.get("tool", "unknown")
    args = step.get("args", {}) or {}
    result = str(step.get("result", "")).strip()
    path = args.get("path") or DEFAULT_BROWSE_ROOT

    if result.startswith("Blocked:"):
        return f"{tool}({path}) -> BLOCKED"

    # Compact metadata digest so reads establish a baseline without bloating MemPalace
    try:
        parsed = json.loads(result)
        if isinstance(parsed, dict):
            if "error" in parsed:
                return f"{tool}({path}) -> ERROR: {str(parsed['error'])[:80]}"
            if tool == "list_local_files":
                total = parsed.get("total_count", "?")
                trunc = " (truncated)" if parsed.get("truncated") else ""
                return f"{tool}({parsed.get('root', path)}) -> {total} entries{trunc}"
            if tool == "grep_local_file":
                hits = len(parsed.get("matches", []) or [])
                return f"{tool}({path}, q={args.get('query', '')!r}) -> {hits} matches"
            if tool == "write_local_file":
                return f"{tool}({parsed.get('path', path)}, mode={parsed.get('mode', args.get('mode', 'overwrite'))}) -> {parsed.get('status', 'ok')} ({parsed.get('bytes_written', '?')}B)"
            if tool == "patch_local_file":
                return f"{tool}({parsed.get('path', path)}) -> {parsed.get('status', 'ok')} (patched={parsed.get('patched', False)})"
    except Exception:
        pass

    if tool == "read_local_file":
        first_line = result.splitlines()[0] if result else ""
        return f"{tool}({path}, {args.get('start_line', 1)}-{args.get('end_line', 200)}) -> {first_line[:100]}"

    return f"{tool}({path}) -> {result.splitlines()[0][:100] if result else 'OK'}"


async def log_fs_actions_to_mempalace(
    session: ClientSession,
    valid_mcp_names: set,
    step_history: list,
    user_input: str,
):
    if "mempalace_diary_write" not in valid_mcp_names:
        return
    fs_steps = [h for h in step_history if h.get("tool") in LOCAL_FS_TOOLS]
    if not fs_steps:
        return
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    digest_lines = [summarize_fs_step_for_diary(s) for s in fs_steps]
    entry = f"[FS_ACTION | {ts}] req={user_input.strip()[:120]} || " + " | ".join(digest_lines)
    entry = entry[:1200]
    try:
        await session.call_tool(
            name="mempalace_diary_write",
            arguments=normalize_diary_write_args(
                {"agent_name": "user", "topic": "fs_action", "entry": entry},
                fallback_text=entry,
            ),
        )
        print(f"Logged {len(fs_steps)} FS step(s) to MemPalace diary (topic=fs_action).")
    except Exception as e:
        print(f"FS diary log failed: {e}")


async def autoload_mempalace(session: ClientSession, valid_mcp_names: set, skip_diary: bool = False) -> str:
    chunks = []
    if "mempalace_status" in valid_mcp_names:
        try:
            res = await session.call_tool(name="mempalace_status", arguments={})
            txt = extract_tool_text(res).strip()
            if txt:
                chunks.append(f"[Palace Status]\n{txt[:350]}")
        except Exception as e:
            chunks.append(f"[Palace Status unavailable: {e}]")
    if not skip_diary and "mempalace_diary_read" in valid_mcp_names:
        try:
            res = await session.call_tool(
                name="mempalace_diary_read",
                arguments={"agent_name": "user", "last_n": DIARY_DEFAULT_LAST_N},
            )
            txt = extract_tool_text(res).strip()
            if txt:
                sliced_txt, _ = slice_diary_result_text(txt, max_lines=DIARY_MAX_LINES, max_tokens=180)
                chunks.append(f"[Recent Diary]\n{sliced_txt}")
        except Exception as e:
            chunks.append(f"[Diary read unavailable: {e}]")
    return "\n\n".join(chunks)


def build_compact_summary(messages: list, keep_last: int = 2) -> tuple[str, list]:
    system_msg = dict(messages[0])
    conversation = messages[1:]
    if len(conversation) <= keep_last:
        return "", messages
    older, recent = conversation[:-keep_last], conversation[-keep_last:]
    lines = [
        f"{m.get('role', 'user')}: {' '.join(str(m.get('content', '')).split())[:180]}"
        for m in older
    ]
    summary_text = " | ".join(lines)[-1200:]

    base_sys = str(system_msg.get("content", "")).split("\n\n[PreCompact Checkpoint Summary]:", 1)[0]
    system_msg["role"] = "system"
    system_msg["content"] = f"{base_sys}\n\n[PreCompact Checkpoint Summary]: {summary_text}"
    return summary_text, [system_msg] + recent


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
    return (
        any(w in lowered for w in MEMORY_KEYWORDS)
        or any(w in lowered for w in DIRECTORY_KEYWORDS)
        or any(w in lowered for w in TOOL_CAPABILITY_KEYWORDS)
    )


def build_tool_index(tools_response) -> str:
    # List local filesystem tools FIRST for positional bias on small models
    lines = [
        f"- list_local_files(path, max_depth): List files/folders (capped preview; full list at {FULL_LISTING_PATH}).",
        "- read_local_file(path*, start_line, end_line): Read numbered lines from a local file.",
        "- grep_local_file(path*, query*, max_matches): Search lines in a local file.",
        "- write_local_file(path*, content*, mode): Write ('overwrite' or 'append') text to a local file.",
        "- patch_local_file(path*, old_text*, new_text*): Replace an exact unique text block in a file.",
    ]
    for tool in getattr(tools_response, "tools", []) or []:
        desc = (tool.description or "").splitlines()[0]
        props = list(((getattr(tool, "inputSchema", {}) or {}).get("properties") or {}).keys())
        required = set((getattr(tool, "inputSchema", {}) or {}).get("required") or [])
        args_sig = ", ".join(f"{k}{'*' if k in required else ''}" for k in props)
        lines.append(f"- {tool.name}({args_sig}): {desc}")
    return "\n".join(lines)


async def _spinner(label: str = "Working", stop_event: asyncio.Event = None):
    frames = ("", ".", "..", "...")
    idx = 0
    while stop_event and not stop_event.is_set():
        print(f"\r{label}{frames[idx % len(frames)]:<3}", end="", flush=True)
        idx += 1
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=0.4)
        except asyncio.TimeoutError:
            pass
    print("\r" + " " * (len(label) + 4) + "\r", end="", flush=True)


async def stream_response(client, payload):
    full_content, thinking_buf, final_message = "", "", {}
    stop_evt = asyncio.Event()
    spin_task = asyncio.create_task(_spinner("Thinking", stop_evt))
    printed_reply = False
    last_spill = 0
    try:
        async with client.stream("POST", OLLAMA_URL, json=payload, timeout=500.0) as response:
            if response.status_code != 200:
                stop_evt.set()
                await spin_task
                print(f"\nServer Error ({response.status_code})")
                return "", None
            async for line in response.aiter_lines():
                if not line.strip():
                    continue
                chunk = json.loads(line)
                msg = chunk.get("message", {})
                t = msg.get("thinking", "")
                c = msg.get("content", "")
                if t:
                    thinking_buf += t
                    if len(thinking_buf) - last_spill >= 1200:
                        save_think_checkpoint(
                            payload["messages"][-1].get("content", ""),
                            thinking_buf,
                            "stream_spill",
                        )
                        last_spill = len(thinking_buf)
                if c:
                    if not printed_reply:
                        if not stop_evt.is_set():
                            stop_evt.set()
                            await spin_task
                        print("\nQwen: ", end="", flush=True)
                        printed_reply = True
                    print(c, end="", flush=True)
                    full_content += c
                if chunk.get("done"):
                    final_message = dict(msg)
                    final_message["content"] = full_content
                    final_message["thinking"] = thinking_buf
                    for k in ("done_reason", "prompt_eval_count", "eval_count"):
                        if k in chunk:
                            final_message[k] = chunk[k]
                    print()
    finally:
        if not stop_evt.is_set():
            stop_evt.set()
            await spin_task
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
        "PRIORITY: For files, folders, paths, code, or edits, ONLY use "
        "list_local_files, read_local_file, grep_local_file, write_local_file, or patch_local_file. "
        "Do NOT call mempalace_* or KG tools unless the user explicitly asks about memory, diary, notes, or status. "
        "READ BEFORE WRITE: inspect files before editing or writing. "
        f"DefaultRoot={DEFAULT_BROWSE_ROOT} (do not browse {PALACE_PATH} unless asked)."
        "Do not simulated answers unless asked"
    )
    router_messages = [
        {"role": "system", "content": router_sys},
        {"role": "user", "content": f"Tools:\n{tool_index}{history_block}\nRequest: {user_input}"},
    ]

    stop_evt = asyncio.Event()
    spin_task = asyncio.create_task(_spinner("Routing", stop_evt))
    try:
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
    finally:
        stop_evt.set()
        await spin_task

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
            tool_names_summary = ", ".join(
                list(LOCAL_FS_TOOLS) + sorted(valid_mcp_names)
            )
            system_content = (
                "You are the SynapseBridge agent backed by local filesystem tools and MemPalace, "
                "a local-first, structured AI agent memory system. "
                "Do not simulated answers unless asked"
                f"Available tools (executed by the bridge, not directly in prose): {tool_names_summary}. "
                f"Use agent_name='user'; keep file and system work inside {DEFAULT_BROWSE_ROOT} "
                f"and palace work inside {PALACE_PATH}. "
                "Hard boundary: use ONLY LOCAL_FS_TOOLS for filesystem tasks and ONLY mempalace_* tools for memory; "
                "never use FS tools to modify MemPalace, and never use MemPalace tools for filesystem operations. "
                "The bridge automatically logs every FS action (reads, listings, greps, writes, patches) to MemPalace after the FS step. "
                "Treat [SESSION_COMPLETED] diary entries as history, not tasks to repeat. "
                "Record verified facts, completed steps, and remaining items in checkpoints "
                "(scratch_/spec_/master_ topics). "
                "Keep reasoning brief so you always emit a clear final reply, and answer only from tool results and verified context."
            )
            fs_system = (
                f"You are the SynapseBridge file assistant working inside {DEFAULT_BROWSE_ROOT} and its subdirectories. "
                "Do not simulated answers unless asked"
                "Use ONLY LOCAL_FS_TOOLS for file work; never use FS tools for MemPalace modifications and never output MemPalace status or diary dumps. "
                "The bridge automatically logs FS actions (including reads) to MemPalace separately. "
                "Keep reasoning brief and answer concisely using only the provided local file tool results."
            )
            fs_audit_system = (
                f"{fs_system}\n"
                "Target layout (reference only):\n"
                "- Shared host path: ~/storage/shared/SynapseBridge\n"
                f"- Bridge root (DEFAULT_BROWSE_ROOT): {DEFAULT_BROWSE_ROOT}\n"
                "- Guest venv: ~/SynapseBridge_Root/venv\n"
                "Rules:\n"
                f"1. Start with list_local_files(path=\"{DEFAULT_BROWSE_ROOT}\") or the requested subfolder inside it. "
                f"Never guess outside {DEFAULT_BROWSE_ROOT}.\n"
                "2. Use ONLY LOCAL_FS_TOOLS (list_local_files, read_local_file, grep_local_file, write_local_file, patch_local_file).\n"
                f"3. If the target is missing, do at most one retry inside {DEFAULT_BROWSE_ROOT} to locate within possible subdirectories, then stop.\n"
                "4. Reply ONLY with:\n"
                "   - Target path checked\n"
                "   - Exact matching/missing items from tool output\n"
                "   - One-line root cause if mismatched"
                "Do not simulated answers unless asked"
            )

            base_system_content = system_content
            if AUTOLOAD_ON_START:
                loaded_ctx = await autoload_mempalace(
                    session,
                    valid_mcp_names,
                    skip_diary=NEW_SESSION_ON_START,
                )
                if loaded_ctx:
                    system_content += f"\n\n[AUTOLOADED CONTEXT — Reference Only]\n{loaded_ctx}"
            messages = [{"role": "system", "content": system_content}]
            print("\n--- Chat Session Started (Type an opening prompt to begin session / type 'exit' to exit the chat and save the session / type 'new session' to skip diary and start a new session) ---")
            first_turn = True
            try:
                while True:
                    user_input = input("\nYou: ")
                    if first_turn and is_new_session_prompt(user_input):
                        system_content = base_system_content
                        messages = [{"role": "system", "content": system_content}]
                        first_turn = False
                        print("Starting fresh session (recent diary skipped).")
                        continue
                    first_turn = False
                    if user_input.strip().lower() == "exit":
                        break
                    if not user_input.strip():
                        continue
                    turn_start_idx = len(messages)
                    messages.append({"role": "user", "content": user_input})
                    active_mode = classify_intent(user_input)
                    scoped_tool_index = filter_tool_index(tool_index, active_mode)
                    async with httpx.AsyncClient() as client:
                        try:
                            step_history = []
                            if needs_tools(user_input):
                                for step in range(MAX_TOOL_STEPS):
                                    if should_precompact(messages):
                                        await autosave_checkpoint(session, valid_mcp_names, messages, reason="precompact")
                                        _, messages = build_compact_summary(messages, keep_last=2)
                                    tool_name, tool_args = await route_tool(client, user_input, scoped_tool_index, step_history=step_history)
                                    if not tool_name or any(h["tool"] == tool_name and h["args"] == tool_args for h in step_history):
                                        break
                                    if active_mode == "fs" and tool_name not in LOCAL_FS_TOOLS:
                                        step_history.append({
                                            "tool": tool_name,
                                            "args": tool_args,
                                            "result": "Blocked: this is a filesystem request. Use list_local_files, read_local_file, grep_local_file, write_local_file, or patch_local_file.",
                                        })
                                        continue
                                    if tool_name in {"write_local_file", "patch_local_file"} and not any(
                                        h["tool"] in {"list_local_files", "read_local_file", "grep_local_file"} for h in step_history
                                    ):
                                        step_history.append({
                                            "tool": tool_name,
                                            "args": tool_args,
                                            "result": "Blocked: read or inspect the file/directory before writing or patching.",
                                        })
                                        continue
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
                                        tool_text = patch_local_file(
                                            path=tool_args.get("path"),
                                            old_text=tool_args.get("old_text"),
                                            new_text=tool_args.get("new_text"),
                                        )
                                    elif tool_name == "grep_local_file":
                                        tool_text = grep_local_file(
                                            path=tool_args.get("path"),
                                            query=tool_args.get("query"),
                                            max_matches=tool_args.get("max_matches", 20),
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
                                    await log_fs_actions_to_mempalace(session, valid_mcp_names, step_history, user_input)
                                    before_tok = estimate_messages_tokens(messages)
                                    combined = "\n\n".join(f"Step {i+1} `{h['tool']}`:\n{h['result']}" for i, h in enumerate(step_history))
                                    messages.append({"role": "user", "content": f"Tool results:\n{combined}\nAnswer accurately using only these results."})
                                    print(f"Context est: {before_tok} -> {estimate_messages_tokens(messages)}/{num_ctx} tokens")
                            if should_precompact(messages):
                                await autosave_checkpoint(session, valid_mcp_names, messages, reason="precompact")
                                _, messages = build_compact_summary(messages, keep_last=2)
                            if active_mode == "fs":
                                active_fs_sys = fs_audit_system if is_fs_audit_request(user_input) else fs_system
                                send_messages = [{"role": "system", "content": active_fs_sys}] + messages[1:]
                            else:
                                send_messages = messages
                            reply, final_msg = await stream_response(client, {
                                "model": MODEL_NAME,
                                "messages": send_messages,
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
                            hops = 0
                            while (
                                final_msg
                                and final_msg.get("done_reason") == "length"
                                and not (reply and reply.strip())
                                and hops < THINK_RESUME_HOPS
                            ):
                                hops += 1
                                tail = save_think_checkpoint(
                                    user_input,
                                    final_msg.get("thinking", ""),
                                    f"length_hop_{hops}",
                                )
                                if "mempalace_diary_write" in valid_mcp_names and tail:
                                    try:
                                        await session.call_tool(
                                            name="mempalace_diary_write",
                                            arguments=normalize_diary_write_args(
                                                {
                                                    "agent_name": "user",
                                                    "topic": "scratch_think_checkpoint",
                                                    "entry": f"[hop {hops}] {tail}",
                                                },
                                                fallback_text=user_input,
                                            ),
                                        )
                                    except Exception:
                                        pass
                                resume_msgs = send_messages + [
                                    {
                                        "role": "user",
                                        "content": (
                                            "Your previous reasoning hit the token limit before answering.\n"
                                            f"Checkpoint tail:\n{tail}\n\n"
                                            "Output the concise final answer now."
                                        ),
                                    }
                                ]
                                reply, final_msg = await stream_response(client, {
                                    "model": MODEL_NAME,
                                    "messages": resume_msgs,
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
