#!/bin/bash
# Build Ultron.app (menu-bar launcher for the macOS desktop app) and package it
# into a DMG under dist/. Usage: deploy/macos/build_app.sh [version]
set -euo pipefail

VERSION="${1:-1.2.0}"
HERE="$(cd "$(dirname "$0")" && pwd -P)"
ROOT="$(cd "${HERE}/../.." && pwd -P)"
OUT="${ROOT}/dist"
BUILD="${ROOT}/build/macos"
APP="${BUILD}/Ultron.app"
ICON="${ROOT}/frontend/src-tauri/icons/icon.icns"

rm -rf "${APP}"
mkdir -p "${APP}/Contents/MacOS" "${APP}/Contents/Resources" "${OUT}"

install -m 755 "${HERE}/app/Ultron" "${APP}/Contents/MacOS/Ultron"
sed "s/__VERSION__/${VERSION}/g" "${HERE}/app/Info.plist" > "${APP}/Contents/Info.plist"
if [ -f "${ICON}" ]; then
  cp "${ICON}" "${APP}/Contents/Resources/Ultron.icns"
else
  echo "warning: ${ICON} not found; building without an icon" >&2
fi
printf 'APPL????' > "${APP}/Contents/PkgInfo"

# Ad-hoc signature (required for Apple Silicon; not notarized).
codesign --force --deep --sign - "${APP}" >/dev/null 2>&1 || \
  echo "warning: ad-hoc codesign failed; the bundle was left unsigned" >&2

STAGE="${BUILD}/dmg"
DMG="${OUT}/Ultron-${VERSION}-macOS.dmg"
rm -rf "${STAGE}" "${DMG}"
mkdir -p "${STAGE}"
cp -R "${APP}" "${STAGE}/Ultron.app"
ln -s /Applications "${STAGE}/Applications"

hdiutil create -quiet -volname "Ultron ${VERSION}" -srcfolder "${STAGE}" \
  -fs HFS+ -format UDZO -ov "${DMG}"
rm -rf "${STAGE}"
shasum -a 256 "${DMG}" | tee "${DMG}.sha256"
echo "Built ${APP}"
echo "Built ${DMG}"
