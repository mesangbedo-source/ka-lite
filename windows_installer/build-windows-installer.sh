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
#   KALITE_COMPRESSION       Inno Setup compression: lzma (default), zip, none
#   KALITE_OUTPUT_BASENAME   Override the installer file name (no .exe)
#   KALITE_CONTENT_DB_SOURCE Curriculum DB to bundle
#                            (default /opt/ka-lite/database/staging/content_khan_en.sqlite)
#   KALITE_ALLOW_EMPTY_CONTENT  Build without a curriculum DB (legacy)
set -euo pipefail

cd "$(dirname "$0")"

WINEPREFIX="${WINEPREFIX:-/home/woxi/temporary/opencode/kalite-build/winepy}"
PYDIR="$WINEPREFIX/drive_c/Python27"
CONTENT_DB_SOURCE="${KALITE_CONTENT_DB_SOURCE:-/opt/ka-lite/database/staging/content_khan_en.sqlite}"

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

# Bundle the English curriculum database so first launch does not create the
# 0-byte content_khan_en.sqlite that hides every topic and the Videos menu.
mkdir -p app/ka-lite-content
rm -f app/ka-lite-content/content_khan_en.sqlite
if [[ -f "$CONTENT_DB_SOURCE" ]]; then
    cp "$CONTENT_DB_SOURCE" app/ka-lite-content/content_khan_en.sqlite
    size=$(stat -c %s app/ka-lite-content/content_khan_en.sqlite)
    if (( size < 1048576 )); then
        echo "ERROR: curriculum database is too small: $CONTENT_DB_SOURCE" >&2
        exit 1
    fi
    echo "Bundled curriculum DB: $((size / 1048576)) MB"
elif [[ "${KALITE_ALLOW_EMPTY_CONTENT:-0}" != 1 ]]; then
    echo "ERROR: curriculum DB not found: $CONTENT_DB_SOURCE" >&2
    echo "Set KALITE_CONTENT_DB_SOURCE, or KALITE_ALLOW_EMPTY_CONTENT=1." >&2
    exit 1
else
    echo "WARNING: building without a curriculum database" >&2
fi

# Sanity checks: the runtime and KA Lite must both be present.
test -f app/python/python.exe
test -f app/python/python27.dll
test -f app/python/msvcr90.dll
test -f app/python/Lib/site-packages/kalite/__init__.py
test -f app/python/Lib/site-packages/kalite/distributed/static/js/distributed/bundles/bundle_common.js
if [[ "${KALITE_ALLOW_EMPTY_CONTENT:-0}" != 1 ]]; then
    test -f app/ka-lite-content/content_khan_en.sqlite
fi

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
