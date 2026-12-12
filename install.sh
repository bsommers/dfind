#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
BIN_DIR="${HOME}/.local/bin"

mkdir -p "${BIN_DIR}"
chmod +x "${SCRIPT_DIR}/bin/dfind"
ln -sfn "${SCRIPT_DIR}/bin/dfind" "${BIN_DIR}/dfind"

echo "Installed ${BIN_DIR}/dfind -> ${SCRIPT_DIR}/bin/dfind"
