import asyncio
import gc
import httpx
import json
import os
import subprocess
import time
from pathlib import Path
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("CHROMA_TELEMETRY_IMPL", "none")
os.environ.setdefault("POSTHOG_DISABLED", "1")
from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters
import logging

# Keep httpx/httpcore quiet while preserving errors
logging.basicConfig(level=logging.WARNING)
os.environ.setdefault("ORT_LOG_SEVERITY_LEVEL", "3")

OLLAMA_URL = "http://localhost:11434/api/chat"
MODEL_NAME = "qwen3.5:2b"
MAX_TOOL_STEPS = 10
MAX_AUTO_CONTINUES = 1
DEFAULT_BROWSE_ROOT = (
    "/mnt/SynapseBridge" if os.path.isdir("/mnt/SynapseBridge") else os.getcwd()
)
PALACE_PATH = os.environ.get("MEMPALACE_PALACE", "/mnt/SynapseBridge/palace")

# Autosave / PreCompact tuning (earlier trigger to stay ahead of Termux/proot kills)
AUTOLOAD_ON_START = True
AUTOSAVE_ON_STOP = True
PRECOMPACT_MAX_MESSAGES = 6
PRECOMPACT_MAX_CHARS = 3800
PRECOMPACT_CTX_RATIO = 0.55

# Directory output cap + full listing file
MAX_PREVIEW_ENTRIES = 25
FULL_LISTING_PATH = Path("/tmp/synapse_last_dir_listing.json")

# Model & Generation Tuning
stream = True
think = False
keep_alive = -1
num_ctx = 4096
num_batch = 256
num_predict = 512
temperature = 0.2
top_p = 0.8

# Optional external hook scripts (only executed if executable file exists)
SAVE_HOOK_SCRIPT = os.environ.get(
    "MEMPAL_SAVE_HOOK", "/path/to/mempalace/hooks/mempal_save_hook.sh"
)
PRECOMPACT_HOOK_SCRIPT = os.environ.get(
    "MEMPAL_PRECOMPACT_HOOK", "/path/to/mempalace/hooks/mempal_precompact_hook.sh"
)

MEMORY_KEYWORDS = {
    "remember", "save", "store", "recall", "forget", "search",
    "memory", "memories", "memorize", "retrieve", "find", "lookup",
    "diary", "note", "notes", "journal", "wake", "status"
}

DIRECTORY_KEYWORDS = {
    "file", "files", "folder", "folders", "directory", "directories",
    "dir", "ls", "tree", "path", "scripts", "repo"
}

NO_TOOL_PHRASES = {
    "do not execute", "don't execute", "do not run", "don't run",
    "do not call", "don't call", "do not use", "don't use",
    "skip tools", "skip tool", "no tools", "no tool"
}


def estimate_messages_tokens(messages: list) -> int:
    """Rough token estimate (~4 chars/token + per-message framing overhead)."""
    total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    return (total_chars // 4) + (len(messages) * 12)


def should_precompact(messages: list) -> bool:
    est_tokens = estimate_messages_tokens(messages)
    total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    return (
        est_tokens >= int(num_ctx * PRECOMPACT_CTX_RATIO)
        or len(messages) > PRECOMPACT_MAX_MESSAGES
        or total_chars > PRECOMPACT_MAX_CHARS
    )


def looks_unfinished_response(text: str, final_message: dict) -> bool:
    """Detect if a streamed answer was cut off at num_predict or ended mid-thought."""
    if not text or not text.strip():
        return False
    done_reason = (final_message or {}).get("done_reason", "")
    if done_reason == "length":
        return True
    stripped = text.rstrip()
    if stripped.endswith(("```", ":", ",", "-", "—", "(", "[")):
        return True
    if len(stripped) >= 200 and stripped[-1] not in ".!?\"'`)]}":
        return True
    return False


def normalize_diary_write_args(tool_args: dict, fallback_text: str = "") -> dict:
    """Ensure mempalace_diary_write always uses 'user' as agent_name with non-empty entry."""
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


def run_hook_script(script_path: str, event_name: str, payload: dict):
    """Run an optional shell hook if present on disk without breaking the session."""
    if not script_path or not os.path.isfile(script_path) or not os.access(script_path, os.X_OK):
        return
    try:
        env = os.environ.copy()
        env["MEMPALACE_PALACE"] = PALACE_PATH
        env["SYNAPSE_HOOK_EVENT"] = event_name
        subprocess.run(
            [script_path],
            input=json.dumps(payload),
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        print(f"🪝 Hook [{event_name}] executed: {script_path}")
    except Exception as e:
        print(f"⚠️  Hook [{event_name}] skipped/failed: {e}")


def extract_tool_text(tool_result) -> str:
    if hasattr(tool_result, "content") and tool_result.content:
        if isinstance(tool_result.content, list):
            return "\n".join(
                getattr(item, "text", str(item)) for item in tool_result.content
            )
        return getattr(tool_result.content, "text", str(tool_result.content))
    return ""


async def autoload_mempalace(session: ClientSession, valid_mcp_names: set) -> str:
    """Autoload palace status and recent diary entries at session start using unified 'user' identity."""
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
            # Always read under the unified 'user' identity to see both tool logs and notes
            res = await session.call_tool(
                name="mempalace_diary_read",
                arguments={"agent_name": "user"},
            )
            txt = extract_tool_text(res).strip()
            if txt:
                chunks.append(f"[Recent Diary]\n{txt[:1200]}")
        except Exception as e:
            chunks.append(f"[Diary read unavailable: {e}]")

    return "\n\n".join(chunks)


def build_compact_summary(messages: list, keep_last: int = 2) -> tuple[str, list]:
    """Summarize older messages into a compact note and return (summary_text, trimmed_messages)."""
    system_msg = messages[0]
    conversation = messages[1:]
    if len(conversation) <= keep_last:
        return "", messages

    older = conversation[:-keep_last]
    recent = conversation[-keep_last:]

    lines = []
    for m in older:
        role = m.get("role", "user")
        content = " ".join(str(m.get("content", "")).split())
        lines.append(f"{role}: {content[:180]}")

    summary_text = " | ".join(lines)[-1200:]
    compacted_notice = {
        "role": "system",
        "content": f"[PreCompact Checkpoint Summary]: {summary_text}"
    }
    return summary_text, [system_msg, compacted_notice] + recent


async def autosave_checkpoint(
    session: ClientSession,
    valid_mcp_names: set,
    messages: list,
    reason: str,
):
    """Save session/compaction state via MemPalace diary tool and optional hook using unified 'user' identity."""
    non_system = [m for m in messages if m.get("role") != "system"]
    if not non_system:
        return

    compact_lines = []
    for m in non_system[-6:]:
        role = m.get("role", "user")
        txt = " ".join(str(m.get("content", "")).split())
        compact_lines.append(f"{role}={txt[:150]}")
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    if reason == "stop":
        entry_text = (
            f"[SESSION_COMPLETED | {timestamp}] "
            "STATUS: COMPLETED — Previous session concluded. Do not repeat or re-execute these actions on startup. | "
            + " || ".join(compact_lines)
        )
    else:
        entry_text = f"[{reason} | {timestamp}] " + " || ".join(compact_lines)
    entry_text = entry_text[:1200]

    hook_event = "PreCompact" if reason == "precompact" else "Stop"
    hook_script = PRECOMPACT_HOOK_SCRIPT if reason == "precompact" else SAVE_HOOK_SCRIPT
    run_hook_script(hook_script, hook_event, {"reason": reason, "entry": entry_text})

    if "mempalace_diary_write" in valid_mcp_names:
        try:
            diary_args = normalize_diary_write_args(
                {
                    "agent_name": "user",
                    "topic": f"session_{reason}",
                    "entry": entry_text,
                },
                fallback_text=entry_text,
            )
            await session.call_tool(
                name="mempalace_diary_write",
                arguments=diary_args,
            )
            print(f"💾 Autosaved [{reason}] to MemPalace diary.")
        except Exception as e:
            print(f"⚠️  Autosave [{reason}] failed: {e}")


def list_local_files(path: str = None, max_depth: int = 2) -> str:
    """List local files and folders with preview cap + full listing saved to disk."""
    raw_path = path.strip() if isinstance(path, str) and path.strip() else DEFAULT_BROWSE_ROOT
    target = Path(os.path.expanduser(raw_path)).resolve()

    if not target.exists():
        return json.dumps({"error": f"Path not found: {target}"})
    if not target.is_dir():
        return json.dumps({
            "path": str(target),
            "type": "file",
            "size_bytes": target.stat().st_size,
        })

    depth_limit = max(1, min(int(max_depth or 2), 3))
    base_parts = len(target.parts)
    entries = []

    for root, dirs, files in os.walk(target):
        root_path = Path(root)
        current_depth = len(root_path.parts) - base_parts
        if current_depth >= depth_limit:
            dirs[:] = []
            continue

        dirs[:] = sorted(
            d for d in dirs
            if d not in {".git", "__pycache__", "venv", ".venv", "node_modules"}
        )
        for d in dirs:
            entries.append({
                "type": "dir",
                "path": str((root_path / d).relative_to(target)),
            })
        for f in sorted(files):
            fp = root_path / f
            try:
                size = fp.stat().st_size
            except OSError:
                size = None
            entries.append({
                "type": "file",
                "path": str(fp.relative_to(target)),
                "size_bytes": size,
            })

    total_count = len(entries)
    preview = entries[:MAX_PREVIEW_ENTRIES]
    saved_path = None

    if total_count > MAX_PREVIEW_ENTRIES:
        try:
            FULL_LISTING_PATH.parent.mkdir(parents=True, exist_ok=True)
            FULL_LISTING_PATH.write_text(
                json.dumps(
                    {
                        "root": str(target),
                        "total_count": total_count,
                        "entries": entries,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            saved_path = str(FULL_LISTING_PATH)
        except OSError:
            saved_path = None

    return json.dumps(
        {
            "root": str(target),
            "total_count": total_count,
            "preview_count": len(preview),
            "truncated": total_count > MAX_PREVIEW_ENTRIES,
            "full_listing_file": saved_path,
            "entries": preview,
        },
        indent=2,
    )


def needs_tools(text: str) -> bool:
    lowered = text.lower()
    if any(phrase in lowered for phrase in NO_TOOL_PHRASES):
        return False
    return any(word in lowered for word in MEMORY_KEYWORDS) or any(
        word in lowered for word in DIRECTORY_KEYWORDS
    )


def build_tool_index(tools_response) -> str:
    lines = []
    for tool in getattr(tools_response, "tools", []) or []:
        desc = (tool.description or "").splitlines()[0]
        schema = getattr(tool, "inputSchema", {}) or {}
        props = list((schema.get("properties") or {}).keys())
        required = set(schema.get("required") or [])
        args_sig = ", ".join(f"{k}{'*' if k in required else ''}" for k in props)
        lines.append(f"- {tool.name}({args_sig}): {desc}")

    lines.append(
        f"- list_local_files(path, max_depth): List files/folders (capped preview + total_count; full list saved to {FULL_LISTING_PATH})."
    )
    return "\n".join(lines)


async def stream_response(client, payload):
    full_thinking = ""
    full_content = ""
    final_message = {}
    in_thinking = False

    async with client.stream("POST", OLLAMA_URL, json=payload, timeout=300.0) as response:
        if response.status_code != 200:
            print(f"\n❌ Server Error ({response.status_code})")
            return None, None, None

        async for line in response.aiter_lines():
            if not line.strip():
                continue

            chunk = json.loads(line)
            msg = chunk.get("message", {})

            thinking_chunk = msg.get("thinking", "")
            if thinking_chunk:
                if not in_thinking:
                    print("\n💭 Thinking: ", end="", flush=True)
                    in_thinking = True
                print(thinking_chunk, end="", flush=True)
                full_thinking += thinking_chunk

            content_chunk = msg.get("content", "")
            if content_chunk:
                if in_thinking:
                    print("\n")
                    in_thinking = False
                    print("Qwen: ", end="", flush=True)
                elif not full_content:
                    print("\nQwen: ", end="", flush=True)
                print(content_chunk, end="", flush=True)
                full_content += content_chunk

            if chunk.get("done"):
                final_message = dict(msg)
                final_message["thinking"] = full_thinking
                final_message["content"] = full_content
                if "done_reason" in chunk:
                    final_message["done_reason"] = chunk["done_reason"]
                print()

    return full_thinking, full_content, final_message


async def route_tool(client, user_input, tool_index, step_history=None):
    history_block = ""
    if step_history:
        history_block = "\nTools already executed in this turn:\n" + "\n".join(
            f"- {h['tool']}({json.dumps(h['args'])}) -> {h['result'][:450]}"
            for h in step_history
        )

    router_messages = [
        {
            "role": "system",
            "content": (
                "You are a multi-step tool router. Select the NEXT single tool to call, or null if all required tool calls are done.\n"
                "Respond ONLY with valid JSON: {\"tool\": \"tool_name\", \"args\": {\"key\": \"value\"}} or {\"tool\": null}.\n"
                "CRITICAL RULES:\n"
                "1. READ BEFORE WRITE: Never call a write/diary/add tool with unverified file names or folder contents. "
                "If the user asks to save/write info about local files or directories, you MUST call `list_local_files` FIRST.\n"
                "2. Once `list_local_files` has returned the actual files in 'Tools already executed in this turn', "
                "THEN call the write/diary tool using those exact verified file names.\n"
                "3. For `mempalace_diary_write`, ALWAYS use 'user' as the agent_name, include a topic, and a non-empty entry.\n"
                "4. When all needed tools have executed, return {\"tool\": null}.\n"
                "5. Output JSON only. No markdown, no explanations.\n"
                f"6. Current Browse Root: {DEFAULT_BROWSE_ROOT}\n"
                f"7. Current Palace Path: {PALACE_PATH}\n"
            )
        },
        {
            "role": "user",
            "content": (
                f"Available tools (* = required arg):\n{tool_index}"
                f"{history_block}\n\n"
                f"User request: {user_input}"
            )
        }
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
                "num_predict": 256,
                "temperature": 0.1,
                "top_p": top_p,
            }
        },
        timeout=500.0
    )
    result = resp.json()
    content = result.get("message", {}).get("content", "").strip()

    try:
        clean = content.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(clean)
        tool_name = parsed.get("tool")
        tool_args = parsed.get("args", {}) or {}
        if tool_name:
            if tool_name == "mempalace_diary_write":
                tool_args = normalize_diary_write_args(tool_args, fallback_text=user_input)
            return tool_name, tool_args
    except Exception:
        pass

    return None, None


async def main():
    mcp_env = os.environ.copy()
    mcp_env["MEMPALACE_PALACE"] = PALACE_PATH

    server_params = StdioServerParameters(
        command="python",
        args=["-m", "mempalace.mcp_server"],
        env=mcp_env,
    )

    print("Launching MemPalace MCP via stdio...")

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            print("Connected to MemPalace!")

            tools_response = await session.list_tools()
            valid_mcp_names = {t.name for t in getattr(tools_response, "tools", []) or []}
            tool_index = build_tool_index(tools_response)
            print(f"Loaded {len(valid_mcp_names)} MemPalace tools + 1 local tool.")

            system_content = (
                "# MISSION\n"
                "You are the Synapse Bridge Agent. Your memory engine is MemPalace.\n"
                """SYSTEM ARCHITECTURE BRIEF: YOUR MEMORY & MEMPALACE

Your active context window is temporary and strictly capped at 4096 tokens, which is routinely wiped and compacted to keep your host device alive. Your true long-term memory is MemPalace—an external, persistent ChromaDB vector database and knowledge graph connected to you via MCP tools. Understanding how MemPalace is structured multiplies your effective memory beyond your context limit:

1. Discrete Records, Not a Single File:
Every diary write (`mempalace_diary_write`) or automated checkpoint (`session_precompact`, `session_stop`) creates a separate, timestamped vector document inside the Palace—it does not append to one master text file.
2. Unified Identity (`agent_name="user"`):
All manual diary entries, tool execution logs, and automated system checkpoints are indexed under `agent_name="user"`. Always read and write using `agent_name="user"` so your deliberate notes and system save-states stay in one continuous timeline.
3. Tail-Only Reads vs. Semantic Recall:
`mempalace_diary_read` only fetches the most recent tail entries, and your startup autoload only shows a short slice of that tail. When recalling older decisions, past work, or specific details across dozens of entries, use MemPalace's semantic search tools (`mempalace_search` / knowledge graph queries) instead of relying solely on `mempalace_diary_read`.
4. High-Signal Checkpointing:
Because each write is indexed by vector embeddings, dense, factual diary entries (exact file paths, verified tool outputs, completed steps, and next actions) retrieve far more accurately than vague summaries. Never write unverified assumptions—read state first, then persist verified facts.
5. When writing to a diary or auto checkpoint, make a note of what actions have already been completed as to prevent them on resuming after an auto save.
6. Completed Session Markers (`[SESSION_COMPLETED]`):
When a session ends cleanly, `autosave_checkpoint` writes a `[SESSION_COMPLETED]` marker to the diary. On startup, treat any autoloaded diary entries tagged `[SESSION_COMPLETED]` (or `session_stop`) as finished historical context for reference only—NEVER automatically repeat, resume, or re-execute a completed session's workflow unless the user explicitly asks you to do so in the new session.

MEMORY PAGING & SCRATCHPAD PROTOCOL: BUILDING LARGE SYSTEMS IN SMALL WINDOWS

Your active context (4096 tokens) is your CPU cache—fast, small, and volatile. MemPalace is your RAM and hard drive. Do not try to hold an entire complex project, multi-step logic chain, or large codebase in your active context at once. Instead, use MemPalace as a fragmentary scratchpad and modular architecture:

1. Offload & Float Working State (Scratchpad Paging):
When solving complex logic, math, or multi-file tasks, break the problem into discrete steps. Compute Step 1, write the verified output/formula/state to MemPalace via `mempalace_diary_write` (`agent_name="user"`), and let your active context clear or compact. You do not need to keep finished sub-steps in active chat once they are persisted.

2. Organize by Functional "Wings" (Topic Namespacing):
Use the `topic` field in `mempalace_diary_write` to partition your Palace into dedicated workspaces so fragments never collide:
- `topic="scratch_<project>"` -> Temporary intermediate logic, step-by-step calculations, variable states, and sub-routines.
- `topic="spec_<project>"` -> Verified modules, finalized algorithms, architectural rules, and core definitions.
- `topic="master_<project>"` -> The single high-level project map: overall objective, list of completed wings/modules, and the exact next step.

3. The Master-Wing Loop (Synthesizing the Whole):
Never lose the big picture while working in a fragment.
- Before starting a sub-task: Query `master_<project>` and the specific `scratch_` or `spec_` wing via `mempalace_search` so you only load the exact piece you need right now.
- After completing a sub-task: Save the finalized module to `spec_<project>`, then update `master_<project>` with a concise status entry linking the finished piece to the next milestone.

4. Write Self-Contained Fragments:
Because `mempalace_search` retrieves fragments by vector similarity, every entry must be self-contained: include the project name, module/wing name, exact inputs/outputs, and verified facts—never pronouns like "this" or "the above."
"""
                f"NEVER use /root/, always use {DEFAULT_BROWSE_ROOT}/ as the root directory and starting directory.\n"
                "Be concise and direct.\n"
                "Tool requests are not general conversations; when tools are not needed for the user prompt, respond directly.\n"
                f"- Current Browse Root: {DEFAULT_BROWSE_ROOT}\n"
                f"- Current Palace Path: {PALACE_PATH}\n"
                "- System: Termux/Debian Proot\n"
                "- RULE: When using tools, never fabricate file names, directory contents, or memory records. "
                "Base answers made with tools strictly on the tool outputs provided in the conversation."
            )

            if AUTOLOAD_ON_START:
                print("📥 Autoloading MemPalace context...")
                # Autoload reads using the unified 'user' agent identity
                loaded_ctx = await autoload_mempalace(session, valid_mcp_names)
                if loaded_ctx:
                    system_content += (
                        "\n\n# AUTLOADED CONTEXT (Reference Only — Do NOT repeat [SESSION_COMPLETED] sessions)\n"
                        f"{loaded_ctx}"
                    )
                    print("✅ Autoload complete.")

            messages = [{"role": "system", "content": system_content}]
            print("\n--- Chat Session Started (Type 'exit' to quit) ---")

            try:
                while True:
                    try:
                        user_input = input("\nYou: ")
                        if user_input.strip().lower() == "exit":
                            print("Ending session.")
                            break
                        if not user_input.strip():
                            continue
                    except (KeyboardInterrupt, EOFError):
                        print("\nEnding session.")
                        break

                    turn_start_idx = len(messages)
                    messages.append({"role": "user", "content": user_input})

                    async with httpx.AsyncClient() as client:
                        try:
                            step_history = []
                            if needs_tools(user_input):
                                for step in range(MAX_TOOL_STEPS):
                                    if should_precompact(messages):
                                        est_tokens = estimate_messages_tokens(messages)
                                        print(f"\n🗜️  PreCompact (~{est_tokens}/{num_ctx} est. tokens)—checkpointing before tool step...")
                                        await autosave_checkpoint(
                                            session, valid_mcp_names, messages, reason="precompact"
                                        )
                                        _, messages = build_compact_summary(messages, keep_last=2)

                                    print(f"\n🔍 Routing tool (step {step + 1}/{MAX_TOOL_STEPS})...")
                                    tool_name, tool_args = await route_tool(
                                        client, user_input, tool_index, step_history=step_history
                                    )

                                    if not tool_name:
                                        break

                                    if tool_name == "mempalace_diary_write":
                                        context_hint = (
                                            " | ".join(h["result"][:250] for h in step_history)
                                            if step_history
                                            else user_input
                                        )
                                        tool_args = normalize_diary_write_args(
                                            tool_args, fallback_text=context_hint
                                        )

                                    # Prevent duplicate identical calls in a loop
                                    if any(
                                        h["tool"] == tool_name and h["args"] == tool_args
                                        for h in step_history
                                    ):
                                        print(f"   ⏭️  Skipping duplicate call to {tool_name}")
                                        break

                                    print(f"\n⚙️  [Tool]: {tool_name}...")
                                    print(f"   Args: {json.dumps(tool_args, indent=2)}")

                                    t_start = time.time()
                                    if tool_name == "list_local_files":
                                        tool_text = list_local_files(
                                            path=tool_args.get("path"),
                                            max_depth=tool_args.get("max_depth", 2),
                                        )
                                    elif tool_name in valid_mcp_names:
                                        tool_result = await session.call_tool(
                                            name=tool_name, arguments=tool_args
                                        )
                                        tool_text = extract_tool_text(tool_result) or "Tool executed successfully."
                                    else:
                                        print(f"\n⚠️  Ignoring unknown routed tool: {tool_name}")
                                        break

                                    elapsed = time.time() - t_start
                                    print(f"   ✅ Completed in {elapsed:.2f}s")
                                    print(f"   📦 Raw result ({len(tool_text)} chars):\n{tool_text[:500]}")

                                    step_history.append({
                                        "tool": tool_name,
                                        "args": tool_args,
                                        "result": tool_text,
                                    })

                                if step_history:
                                    combined_results = "\n\n".join(
                                        f"### Step {i+1}: `{h['tool']}` (args: {json.dumps(h['args'])})\n{h['result']}"
                                        for i, h in enumerate(step_history)
                                    )
                                    messages.append({
                                        "role": "assistant",
                                        "content": "Executed tools: " + ", ".join(h["tool"] for h in step_history)
                                    })
                                    messages.append({
                                        "role": "user",
                                        "content": (
                                            f"Tool execution log:\n{combined_results}\n\n"
                                            "Summarize what was done and answer my request accurately using only the results above."
                                        )
                                    })

                            # Pre-generation PreCompact check so long prompts compact BEFORE streaming
                            compacted_before_reply = False
                            if should_precompact(messages):
                                est_tokens = estimate_messages_tokens(messages)
                                print(f"\n🗜️  PreCompact (~{est_tokens}/{num_ctx} est. tokens)—checkpointing before reply...")
                                await autosave_checkpoint(
                                    session, valid_mcp_names, messages, reason="precompact"
                                )
                                _, messages = build_compact_summary(messages, keep_last=2)
                                compacted_before_reply = True

                            accumulated_reply = ""
                            continues_used = 0

                            while True:
                                payload = {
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
                                    }
                                }

                                _, content_chunk_text, final_message = await stream_response(client, payload)
                                if not final_message or not (final_message.get("content") or "").strip():
                                    break

                                chunk_reply = final_message["content"]
                                accumulated_reply = (
                                    (accumulated_reply + "\n" + chunk_reply).strip()
                                    if accumulated_reply
                                    else chunk_reply
                                )

                                # Compact mid-turn if needed and auto-resume without user prompt
                                need_post_compact = should_precompact(messages)
                                interrupted = looks_unfinished_response(chunk_reply, final_message)

                                if need_post_compact:
                                    print("\n🗜️  PreCompact threshold reached—autosaving and compacting...")
                                    await autosave_checkpoint(
                                        session, valid_mcp_names, messages, reason="precompact"
                                    )
                                    _, messages = build_compact_summary(messages, keep_last=2)

                                if (compacted_before_reply or need_post_compact or interrupted) and continues_used < MAX_AUTO_CONTINUES:
                                    compacted_before_reply = False
                                    continues_used += 1
                                    print(f"↪️  Auto-continuing answer ({continues_used}/{MAX_AUTO_CONTINUES})...")
                                    messages.append({
                                        "role": "assistant",
                                        "content": chunk_reply,
                                    })
                                    messages.append({
                                        "role": "user",
                                        "content": "Continue directly from where you left off without repeating what you already said."
                                    })
                                    continue

                                break

                            if accumulated_reply:
                                # Replace intermediate continuation turns with one clean assistant message
                                del messages[turn_start_idx:]
                                messages.append({"role": "user", "content": user_input})
                                messages.append({"role": "assistant", "content": accumulated_reply})
                            else:
                                del messages[turn_start_idx:]

                        except Exception as e:
                            print(f"\n❌ Error: {type(e).__name__}: {e}")
                            del messages[turn_start_idx:]
                            continue
            finally:
                if AUTOSAVE_ON_STOP:
                    await autosave_checkpoint(
                        session, valid_mcp_names, messages, reason="stop"
                    )


if __name__ == "__main__":
    asyncio.run(main())