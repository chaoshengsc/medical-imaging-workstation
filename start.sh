#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

USE_DEMO=0
FORCE_FETCH=0
NO_FETCH=0
APP_ARGS=()

print_help() {
  cat <<'EOF'
Medical Imaging Workstation (MUI) one-step launcher

Usage:
  ./start.sh [launcher options] [main.py options]

Launcher options:
  --demo           Generate synthetic CT phantom DICOM into ./demo_dicom if absent and load it
  --fetch-models   Check / download external ONNX weights from GitHub Releases before launch
  --no-fetch       Skip automatic download check when models/organs.onnx.data is absent
  -h, --help       Show this help message and exit

Examples:
  ./start.sh
  ./start.sh --demo
  ./start.sh --data /path/to/dicom_dir
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --demo)
      USE_DEMO=1
      shift
      ;;
    --fetch-models)
      FORCE_FETCH=1
      shift
      ;;
    --no-fetch)
      NO_FETCH=1
      shift
      ;;
    -h|--help)
      print_help
      exit 0
      ;;
    *)
      APP_ARGS+=("$1")
      shift
      ;;
  esac
done

has_runtime_deps() {
  local py_bin="$1"
  "$py_bin" -c "import sys, PySide6, pydicom, numpy, scipy, skimage, onnxruntime, SimpleITK; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1
}

resolve_python() {
  if [[ -n "${MUI_PYTHON:-}" ]] && has_runtime_deps "$MUI_PYTHON"; then
    echo "$MUI_PYTHON"
    return 0
  fi

  local cand
  for cand in python python3; do
    if command -v "$cand" >/dev/null 2>&1 && has_runtime_deps "$cand"; then
      command -v "$cand"
      return 0
    fi
  done

  local venv_py="$ROOT_DIR/.venv/bin/python"
  if [[ -x "$venv_py" ]] && has_runtime_deps "$venv_py"; then
    echo "$venv_py"
    return 0
  fi

  local base_py=""
  for cand in python3 python; do
    if command -v "$cand" >/dev/null 2>&1 && "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
      base_py="$(command -v "$cand")"
      break
    fi
  done

  if [[ -z "$base_py" ]]; then
    echo "[ERROR] Python >= 3.10 is required. Install Python 3.10+ or activate conda env 'dicom_gui'." >&2
    exit 1
  fi

  if [[ ! -x "$venv_py" ]]; then
    echo "[SETUP] Creating virtual environment in $ROOT_DIR/.venv ..."
    "$base_py" -m venv "$ROOT_DIR/.venv"
  fi
  echo "[SETUP] Installing workstation dependencies from requirements.txt ..."
  "$venv_py" -m pip install --upgrade pip
  "$venv_py" -m pip install -r "$ROOT_DIR/requirements.txt"
  echo "$venv_py"
}

PY="$(resolve_python)"

if [[ "$FORCE_FETCH" -eq 1 ]]; then
  "$PY" "$ROOT_DIR/tools/fetch_models.py" || \
    echo "[WARN] Some model weights could not be downloaded; continuing with available features." >&2
elif [[ "$NO_FETCH" -eq 0 && ! -f "$ROOT_DIR/models/organs.onnx.data" ]]; then
  echo "[INFO] models/organs.onnx.data not found; attempting download from GitHub Releases ..."
  "$PY" "$ROOT_DIR/tools/fetch_models.py" --only organs || \
    echo "[WARN] Could not fetch organs.onnx.data; AI organ segmentation will use classical fallback." >&2
fi

if [[ "$USE_DEMO" -eq 1 ]]; then
  DEMO_DIR="$ROOT_DIR/demo_dicom"
  if ! compgen -G "$DEMO_DIR/*.dcm" >/dev/null; then
    echo "[DEMO] Generating synthetic CT DICOM phantom in $DEMO_DIR ..."
    "$PY" "$ROOT_DIR/tools/generate_demo_dicom.py" --output "$DEMO_DIR"
  fi
  APP_ARGS+=(--data "$DEMO_DIR")
fi

exec "$PY" "$ROOT_DIR/main.py" "${APP_ARGS[@]}"
