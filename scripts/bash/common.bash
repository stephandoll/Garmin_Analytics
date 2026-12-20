# Shared by the Bash launchers. Never rely on a caller's cwd or activated venv.
set -euo pipefail
umask 077
REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
VENV="$REPO_ROOT/.venv"
VENV_PY="$VENV/bin/python"
cd -- "$REPO_ROOT"

check_python() {
    if ! "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
        echo "Python 3.11+ required. Install Python 3.12, move any outdated .venv aside and rerun bootstrap.sh." >&2
        exit 2
    fi
}

create_venv() {
    if [[ -e "$VENV" ]]; then
        echo "Cannot use $VENV: expected a Linux/macOS venv with bin/python." >&2
        exit 2
    fi
    if command -v python3.12 >/dev/null; then
        python3.12 -m venv "$VENV"
    elif command -v uv >/dev/null; then
        uv python install --no-bin 3.12
        uv venv --python 3.12 --seed "$VENV"
    elif command -v python3.11 >/dev/null; then
        python3.11 -m venv "$VENV"
    elif command -v python3 >/dev/null; then
        check_python python3
        python3 -m venv "$VENV"
    else
        echo "Install Python 3.12 or uv, then rerun bootstrap.sh." >&2
        exit 2
    fi
}

run_module() {
    if [[ ! -x "$VENV_PY" ]]; then
        echo "Missing $VENV_PY. Run scripts/bash/bootstrap.sh first." >&2
        exit 2
    fi
    exec "$VENV_PY" -m "$@"
}
