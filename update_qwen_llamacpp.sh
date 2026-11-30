#!/usr/bin/env bash
set -euo pipefail

LLAMA_DIR="${LLAMA_DIR:-$HOME/llama.cpp}"
MODEL_DIR="${MODEL_DIR:-$HOME/models}"
REPO="unsloth/Qwen3.5-0.8B-GGUF"
FILE="Qwen3.5-0.8B-Q4_K_M.gguf"

if [ -d "$LLAMA_DIR/.git" ]; then
  echo "[1/2] Updating and rebuilding llama.cpp..."
  git -C "$LLAMA_DIR" pull --ff-only
  cmake -B "$LLAMA_DIR/build" -S "$LLAMA_DIR"
  cmake --build "$LLAMA_DIR/build" -j"$(nproc)"
else
  echo "[1/2] Skipping llama.cpp rebuild ($LLAMA_DIR not found)."
fi

echo "[2/2] Downloading latest $FILE from $REPO..."
mkdir -p "$MODEL_DIR"
huggingface-cli download "$REPO" "$FILE" --local-dir "$MODEL_DIR"

ls -lh "$MODEL_DIR/$FILE"
