#!/usr/bin/env bash
# Crea un ZIP listo para compartir con el DMG, su checksum y el LEEME.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DIST_DIR="${PROJECT_DIR}/dist"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "${PROJECT_DIR}/src/computer/__init__.py")"
VERSION="${VERSION:-0.2.0}"
ARCH="$(uname -m)"

DMG="${DIST_DIR}/COMPUTER-${VERSION}-macOS-${ARCH}.dmg"
SHA="${DIST_DIR}/COMPUTER-${VERSION}-macOS-${ARCH}.sha256"
LEEME="${DIST_DIR}/LEEME_INSTALACION.txt"
ZIP="${DIST_DIR}/COMPUTER-${VERSION}-macOS-${ARCH}-para-compartir.zip"

if [[ ! -f "${DMG}" ]]; then
  echo "ERROR: no existe ${DMG}. Compila primero con ./scripts/build_macos_pkg.sh"
  exit 1
fi
if [[ ! -f "${LEEME}" ]]; then
  echo "ERROR: falta ${LEEME}"
  exit 1
fi

STAGE="$(mktemp -d)"
trap 'rm -rf "${STAGE}"' EXIT
cp "${DMG}" "${STAGE}/"
cp "${LEEME}" "${STAGE}/"
if [[ -f "${SHA}" ]]; then
  grep "COMPUTER-${VERSION}-macOS-${ARCH}.dmg" "${SHA}" > "${STAGE}/COMPUTER-${VERSION}-macOS-${ARCH}.sha256" || true
fi

rm -f "${ZIP}"
(
  cd "${STAGE}"
  zip -q -r "${ZIP}" .
)

echo "ZIP listo para compartir:"
ls -lh "${ZIP}"
