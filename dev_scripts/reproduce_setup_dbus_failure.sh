#!/usr/bin/env bash
set -Eeuo pipefail

# Reproduce the pre-fix setup failure caused by an existing .venv without
# system-site-package access. The original environment is moved aside so it
# can be restored with --restore.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
UV_BIN="${REPO_DIR}/uv"
VENV_DIR="${REPO_DIR}/.venv"
BACKUP_DIR="${REPO_DIR}/.venv.before-dbus-repro"

usage() {
    echo "Usage: sudo $0 [--restore]"
}

if [ "${1:-}" = "--restore" ]; then
    if [ ! -d "${BACKUP_DIR}" ]; then
        echo "No backup found at ${BACKUP_DIR}" >&2
        exit 1
    fi
    if [ -e "${VENV_DIR}" ]; then
        echo "Refusing to overwrite current ${VENV_DIR}; move it aside first." >&2
        exit 1
    fi
    mv "${BACKUP_DIR}" "${VENV_DIR}"
    echo "Restored ${VENV_DIR}"
    exit 0
fi

if [ "${#}" -ne 0 ]; then
    usage >&2
    exit 2
fi

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root so the conditioned environment matches the deployed setup." >&2
    usage >&2
    exit 2
fi

if [ ! -x "${UV_BIN}" ]; then
    echo "Vendored uv not found or not executable: ${UV_BIN}" >&2
    exit 1
fi

if [ -e "${BACKUP_DIR}" ]; then
    echo "Backup already exists at ${BACKUP_DIR}; run --restore first." >&2
    exit 1
fi

if ! python3 -c "import dbus" >/dev/null 2>&1; then
    echo "System Python cannot import dbus; install python3-dbus first." >&2
    exit 1
fi

if [ -e "${VENV_DIR}" ]; then
    mv "${VENV_DIR}" "${BACKUP_DIR}"
    echo "Saved existing .venv as ${BACKUP_DIR}"
fi

cd "${REPO_DIR}"
"${UV_BIN}" venv
"${UV_BIN}" sync --inexact

echo "venv setting:"
grep -E '^[[:space:]]*include-system-site-packages' "${VENV_DIR}/pyvenv.cfg" || true

echo "System Python dbus import: PASS"
if "${UV_BIN}" run python -c "import dbus" >/dev/null 2>&1; then
    echo "Unexpected result: uv Python can import dbus; reproduction failed." >&2
    exit 1
fi

echo "uv Python dbus import: FAIL (expected)"
echo "Pre-fix setup failure state reproduced."
echo "Restore with: sudo ${SCRIPT_DIR}/$(basename "${BASH_SOURCE[0]}") --restore"
