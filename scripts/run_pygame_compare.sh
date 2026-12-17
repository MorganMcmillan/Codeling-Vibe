#!/bin/bash
# Usage: scripts/run_rpg_build.sh OUTDIR [PORT] [THREADS]
# Starts its own SmolLM3 server (low priority, one slot, small context), has it build the Crypt game from scratch, and always stops that server.
# Stop early with: kill <this script's pid>   (the trap stops the model server and the build)
set -u
OUT=${1:?outdir}; PORT=${2:-8081}; THREADS=${3:-4}
HERE=$(cd "$(dirname "$0")/.." && pwd)
M=$(ls ~/.cache/huggingface/hub/models--ggml-org--SmolLM3-3B-GGUF/snapshots/*/SmolLM3-Q4_K_M.gguf | head -1)
nice -n 19 ~/bin/llama/llama-server -m "$M" --jinja --chat-template-file "$HERE/codeling/smollm3-tools.jinja" -c 8192 -np 1 -t "$THREADS" --port "$PORT" > "$OUT.llama.log" 2>&1 &
LLAMA=$!
cleanup() { pkill -P "$BUILD" 2>/dev/null; kill "$BUILD" 2>/dev/null; kill "$LLAMA" 2>/dev/null; wait 2>/dev/null; echo "stopped model server $LLAMA"; }
trap cleanup EXIT INT TERM
echo "model server pid $LLAMA"
until curl -sf "localhost:$PORT/health" >/dev/null; do kill -0 "$LLAMA" 2>/dev/null || { echo "model server died"; exit 1; }; sleep 3; done
cd "$HERE" && PYTHONPATH=. nice -n 19 uv run python scripts/pygame_compare.py "$OUT" "http://localhost:$PORT" "${REPS:-3}" &
BUILD=$!
wait "$BUILD"
