#!/usr/bin/env bash
# Download Qwen3-VL-2B-Instruct.hef into ~/hailo-models/v5.3.0/genai/ and update manifest.json.
set -euo pipefail

HEF_NAME="Qwen3-VL-2B-Instruct.hef"
HEF_URL="https://dev-public.hailo.ai/v5.3.0/blob/${HEF_NAME}"
EXPECTED_BYTES=3185773502
MIN_FREE_KB=4194304 # 4 GiB minimum free disk space
BUILD_TAG="GenAI v5.3.0"

ROOT="${HAILO_MODELS_V530:-$HOME/hailo-models/v5.3.0}"
DEST_DIR="${ROOT}/genai"
DEST="${DEST_DIR}/${HEF_NAME}"
MANIFEST="${ROOT}/manifest.json"
TMP="${DEST}.part"

ASSUME_YES=0
CHECK_ONLY=0

while (($#)); do
  case "$1" in
    -y|--yes) ASSUME_YES=1 ;;
    --check) CHECK_ONLY=1 ;;
    -h|--help)
      echo "Usage: scripts/fetch_vlm.sh [-y|--yes] [--check]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
  shift
done

if [[ -f "$DEST" ]]; then
  size=$(stat -c %s "$DEST")
  if [[ "$size" == "$EXPECTED_BYTES" ]]; then
    echo "Already present and verified: $DEST ($size bytes)"
    exit 0
  fi
  echo "Existing file has unexpected size ($size bytes, expected $EXPECTED_BYTES): $DEST" >&2
  ((CHECK_ONLY)) && exit 1
fi

if ((CHECK_ONLY)); then
  echo "Missing: $DEST"
  exit 1
fi

mkdir -p "$DEST_DIR"
free_kb=$(df -Pk "$DEST_DIR" | awk 'NR==2 {print $4}')
if [[ -z "$free_kb" ]] || (( free_kb < MIN_FREE_KB )); then
  free_gb=$(awk "BEGIN {printf \"%.2f\", ${free_kb:-0}/1048576}")
  echo "Insufficient free space in $DEST_DIR (${free_gb} GiB free; need at least 4.00 GiB)." >&2
  exit 1
fi

if (( ! ASSUME_YES )); then
  read -r -p "Download ${HEF_NAME} (~3.0 GB) into ${DEST_DIR}? [y/N] " reply
  case "$reply" in
    [yY]|[yY][eE][sS]) ;;
    *) echo "Cancelled."; exit 1 ;;
  esac
fi

echo "Downloading ${HEF_URL} -> ${DEST}"
curl -fL --retry 3 --continue-at - --output "$TMP" "$HEF_URL"
actual_bytes=$(stat -c %s "$TMP")
if [[ "$actual_bytes" != "$EXPECTED_BYTES" ]]; then
  rm -f "$TMP"
  echo "Size mismatch: got ${actual_bytes} bytes, expected ${EXPECTED_BYTES}" >&2
  exit 1
fi

mv "$TMP" "$DEST"
chmod 644 "$DEST"

python3 - "$MANIFEST" "$HEF_NAME" "$DEST" "$EXPECTED_BYTES" "$HEF_URL" "$BUILD_TAG" <<'PY'
import json
import sys
from pathlib import Path

manifest_path = Path(sys.argv[1])
name, dest, size_s, url, build = sys.argv[2:7]
data = {}
if manifest_path.is_file():
    try:
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except ValueError:
        data = {}

models = data.get("models")
if not isinstance(models, dict):
    models = {}
models[name] = {
    "path": dest,
    "subdir": "genai",
    "bytes": int(size_s),
    "url": url,
    "build": build,
}
data["models"] = models
tmp = manifest_path.with_suffix(".tmp")
tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
tmp.replace(manifest_path)
PY

echo "Installed and registered ${HEF_NAME} in ${MANIFEST}"
