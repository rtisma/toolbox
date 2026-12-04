#!/usr/bin/env bash
# Shim: run the analyzer in Docker against a directory (or single PDF).
# Usage: ./run.sh <directory-or-pdf>
set -euo pipefail

IMAGE="alectra-analyzer"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <directory-or-pdf>" >&2
  exit 2
fi

target="$1"
if [[ -d "$target" ]]; then
  mount_src="$(cd "$target" && pwd)"
  container_path="/data"
elif [[ -f "$target" ]]; then
  mount_src="$(cd "$(dirname "$target")" && pwd)"
  container_path="/data/$(basename "$target")"
else
  echo "Error: '$target' is not a file or directory" >&2
  exit 2
fi

# Build only if the image is missing; set REBUILD=1 to force.
if [[ -n "${REBUILD:-}" ]] || ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build -q -t "$IMAGE" "$HERE" >&2
fi

# The current directory is mounted writable at /out; statements.csv lands there.
# rates.yaml is mounted over the baked-in copy so edits apply without a rebuild.
exec docker run --rm \
  -v "$mount_src":/data:ro \
  -v "$HERE/rates.yaml":/app/rates.yaml:ro \
  -v "$PWD":/out \
  -w /out \
  "$IMAGE" "$container_path"
