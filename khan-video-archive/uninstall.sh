#!/usr/bin/env bash
# Remove the application, configuration and systemd unit.  Archive media,
# metadata and KA Lite content are deliberately preserved.
set -euo pipefail

PREFIX=${KA_PREFIX:-/opt/khan-video-archive}
CONFIG_DIR=${KA_CONFIG_DIR:-/etc/khan-video-archive}
SYSTEMD_DIR=${KA_SYSTEMD_DIR:-/etc/systemd/system}
UNIT_NAME=${KA_UNIT_NAME:-khan-video-archive}
UNIT="$SYSTEMD_DIR/$UNIT_NAME.service"

if [[ $(id -u) -ne 0 && ( "$PREFIX" == /opt/* || "$CONFIG_DIR" == /etc/* ) ]]; then
    echo "ERROR: run with sudo to remove system paths." >&2
    exit 1
fi

if [[ -f "$UNIT" ]]; then
    systemctl stop "$UNIT_NAME" 2>/dev/null || true
    systemctl disable "$UNIT_NAME" 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    rm -f /usr/local/bin/ka-archive
fi

rm -f "$CONFIG_DIR/archive.env"
rmdir "$CONFIG_DIR" 2>/dev/null || true
rm -rf "$PREFIX"

cat <<EOF
Removed $PREFIX and $CONFIG_DIR/archive.env.
Preserved (delete manually if desired):
  archive media / metadata : \${KA_ARCHIVE_ROOT:-/srv/khan-video-archive}
  KA Lite content          : \${KA_KALITE_CONTENT:-/srv/ka-lite/content}
EOF
