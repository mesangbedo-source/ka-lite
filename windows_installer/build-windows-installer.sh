#!/usr/bin/env bash
# Build the self-contained KA Lite Windows installer (.exe).
#
# Requirements:
#   - Wine with 32-bit support
#   - A Wine prefix containing a Windows Python 2.7 with KA Lite and its
#     dependencies installed (see windows_installer/README.md)
#   - rsync
#
# Usage:
#   WINEPREFIX=/path/to/winepy ./build-windows-installer.sh
#
# Optional environment variables:
#   KALITE_COMPRESSION      Inno Setup compression: lzma (default), zip, none
#   KALITE_OUTPUT_BASENAME  Override the installer file name (no .exe)
set -euo pipefail

cd "$(dirname "$0")"

WINEPREFIX="${WINEPREFIX:-/home/woxi/temporary/opencode/kalite-build/winepy}"
PYDIR="$WINEPREFIX/drive_c/Python27"

if [[ ! -x "$PYDIR/python.exe" ]]; then
    echo "ERROR: Windows Python not found at $PYDIR/python.exe" >&2
    echo "Set WINEPREFIX to the prefix that contains C:\\Python27." >&2
    exit 1
fi

echo "==> Staging bundled Python from $PYDIR"
mkdir -p app/python
rsync -a --delete \
    --exclude 'Doc/' \
    --exclude 'Lib/test/' \
    --exclude 'Tools/' \
    --exclude '*.pyo' \
    "$PYDIR/" app/python/

# The Python 2.7 MSI installs python27.dll and the VC90 runtime into
# C:\Windows\system32 rather than the Python directory. Copy them next to
# python.exe so the bundle is relocatable to machines without Python.
for dll in python27.dll msvcr90.dll msvcp90.dll; do
    cp "$WINEPREFIX/drive_c/windows/system32/$dll" app/python/
done

# Sanity checks: the runtime and KA Lite must both be present.
test -f app/python/python.exe
test -f app/python/python27.dll
test -f app/python/msvcr90.dll
test -f app/python/Lib/site-packages/kalite/__init__.py
test -f app/python/Lib/site-packages/kalite/distributed/static/js/distributed/bundles/bundle_common.js

DEFINES=()
if [[ -n "${KALITE_COMPRESSION:-}" ]]; then
    DEFINES+=("/DMyCompression=${KALITE_COMPRESSION}")
fi
if [[ -n "${KALITE_OUTPUT_BASENAME:-}" ]]; then
    DEFINES+=("/DMyOutputBaseFilename=${KALITE_OUTPUT_BASENAME}")
fi

echo "==> Compiling installer with Inno Setup 5"
export WINEPREFIX
export WINEDEBUG="${WINEDEBUG:--all}"
wine "inno-compiler/ISCC.exe" "${DEFINES[@]}" "KALiteSetup.iss"

echo "==> Done"
ls -lh ../dist/*.exe
