#!/bin/bash
# 🌉 SYNAPSE BRIDGE - MASTER CONTROL
SESSION="Synapse"
ENV_FILE="/mnt/SynapseBridge/scripts/.sb-env-master"
VERSION="v0.1.6-beta"

if ! command -v tmux >/dev/null 2>&1; then
    echo "❌ tmux is not installed or not in PATH."
    exit 1
fi

if [ -f "$ENV_FILE" ]; then
    # shellcheck disable=SC1090
    source "$ENV_FILE"
fi

wait_for_ready() {
    local target="$1"
    local max_wait="${2:-6}"
    local elapsed=0

    while [ "$elapsed" -lt "$max_wait" ]; do
        if tmux capture-pane -pt "$target" -S -5 2>/dev/null | grep -qE '[$#>]'; then
            return 0
        fi
        sleep 0.5
        elapsed=$((elapsed + 1))
    done
    return 1
}

tmux kill-session -t "$SESSION" 2>/dev/null
echo "🚀 Launching Synapse ${VERSION} Qwen+MemPalace Stack..."

export ANONYMIZED_TELEMETRY=False
export CHROMA_TELEMETRY_IMPL=none
export POSTHOG_DISABLED=1

# 1. MCP
tmux new-session -d -s "$SESSION" -n 'MCP'
tmux send-keys -t "${SESSION}:MCP" "sb-deb" C-m
wait_for_ready "${SESSION}:MCP" 8
tmux send-keys -t "${SESSION}:MCP" "sb-venv-activate" C-m
wait_for_ready "${SESSION}:MCP" 4
tmux send-keys -t "${SESSION}:MCP" "sb-chat" C-m

# Optional: WEBUI
# tmux new-window -t "$SESSION" -n 'WEBUI'
# tmux send-keys -t "${SESSION}:WEBUI" "sb-deb" C-m
# wait_for_ready "${SESSION}:WEBUI" 6
# tmux send-keys -t "${SESSION}:WEBUI" "sb-venv-activate" C-m
# wait_for_ready "${SESSION}:WEBUI" 4
# tmux send-keys -t "${SESSION}:WEBUI" "WEBUI_AUTH=False open-webui serve --port 3000" C-m

# 2. VENV
tmux new-window -t "$SESSION" -n 'VENV'
tmux send-keys -t "${SESSION}:VENV" "sb-deb" C-m
wait_for_ready "${SESSION}:VENV" 6
tmux send-keys -t "${SESSION}:VENV" "sb-venv-activate" C-m
wait_for_ready "${SESSION}:VENV" 4
tmux send-keys -t "${SESSION}:VENV" "cd-bridge" C-m
wait_for_ready "${SESSION}:VENV" 1
tmux send-keys -t "${SESSION}:VENV" "mempalace mine ./" C-m


# Optional: DEB
# tmux new-window -t "$SESSION" -n 'DEB'
# tmux send-keys -t "${SESSION}:DEB" "sb-deb" C-m
# wait_for_ready "${SESSION}:DEB" 6
# tmux send-keys -t "${SESSION}:DEB" "cd-bridge" C-m

# Optional: TRMX
# tmux new-window -t "$SESSION" -n 'TRMX'
# tmux send-keys -t "${SESSION}:TRMX" "sb-init" C-m

# 3. OLLAMA
tmux new-window -t "$SESSION" -n 'OLLAMA'
tmux send-keys -t "${SESSION}:OLLAMA" "sb-deb" C-m
wait_for_ready "${SESSION}:OLLAMA" 6
OLLAMA_ENV="OLLAMA_FLASH_ATTENTION=1 OLLAMA_KV_CACHE_TYPE=q8_0 OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NUM_PARALLEL=1 OLLAMA_KEEP_ALIVE=-1"
tmux send-keys -t "${SESSION}:OLLAMA" "$OLLAMA_ENV ollama serve" C-m

# 4. EXIT (unchanged behavior)
tmux new-window -t "$SESSION" -n 'EXIT'
EXIT_UI="clear; echo '🌉 EXIT PORTAL'; echo ' [ PRESS ENTER TO SHUT DOWN ]'; read; tmux kill-session -t $SESSION"
tmux send-keys -t "${SESSION}:EXIT" "$EXIT_UI" C-m

tmux select-window -t "${SESSION}:MCP"
tmux attach-session -t "$SESSION"
