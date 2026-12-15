#!/usr/bin/env bash
# Copyright 2026 Xiaotian Qiu.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SKILL_NAME="agent-warroom"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CANONICAL_DIR="${HOME}/.agents/skills/${SKILL_NAME}"
BIN_DIR="${HOME}/.local/bin"

SKILL_TARGETS=(
  "${HOME}/.gemini/config/skills/${SKILL_NAME}"
  "${HOME}/.claude/skills/${SKILL_NAME}"
  "${HOME}/.codex/skills/${SKILL_NAME}"
)

if [[ "${1:-}" == "--uninstall" ]]; then
  echo "Uninstalling ${SKILL_NAME} symlinks..."
  for target in "${SKILL_TARGETS[@]}"; do
    if [[ -L "${target}" ]]; then
      rm -f "${target}"
      echo "  Removed ${target}"
    fi
  done
  if [[ -L "${CANONICAL_DIR}" ]]; then
    rm -f "${CANONICAL_DIR}"
    echo "  Removed ${CANONICAL_DIR}"
  fi
  if [[ -L "${BIN_DIR}/warroom" ]]; then
    rm -f "${BIN_DIR}/warroom"
    echo "  Removed ${BIN_DIR}/warroom"
  fi
  echo "Done."
  exit 0
fi

chmod +x "${REPO_DIR}/scripts/roomctl.py" "${REPO_DIR}/scripts/warroom_server.py"

mkdir -p "$(dirname "${CANONICAL_DIR}")"
if [[ "${REPO_DIR}" != "${CANONICAL_DIR}" ]]; then
  rm -rf "${CANONICAL_DIR}"
  ln -sfn "${REPO_DIR}" "${CANONICAL_DIR}"
fi
echo "[OK] Linked canonical skill: ${CANONICAL_DIR} -> ${REPO_DIR}"

for target in "${SKILL_TARGETS[@]}"; do
  mkdir -p "$(dirname "${target}")"
  rm -rf "${target}"
  ln -sfn "${CANONICAL_DIR}" "${target}"
  echo "[OK] Linked agent skill:     ${target}"
done

mkdir -p "${BIN_DIR}"
ln -sfn "${CANONICAL_DIR}/scripts/roomctl.py" "${BIN_DIR}/warroom"
echo "[OK] Linked CLI shortcut:    ${BIN_DIR}/warroom"

echo ""
echo "Installation complete! Launch the Web War Room UI anytime with:"
echo "  warroom serve --port 8765 --open"
