#!/usr/bin/env bash
# Install the KA Lite Khan Academy video archive worker.
#
#   sudo ./install.sh \
#     --content-db /srv/ka-lite/content/database/content_khan_en.sqlite \
#     --content-root /srv/ka-lite/content \
#     --archive-root /srv/ka-lite/khan-video-archive
#
# The worker is installed but deliberately not enabled or started: the
# operator decides when bandwidth, storage and YouTube cookies are available.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)

PREFIX=${KA_PREFIX:-/opt/khan-video-archive}
CONTENT_ROOT=${KA_KALITE_CONTENT:-/srv/ka-lite/content}
# Default to the content mount: hardlinks and generic deployments should not
# depend on a second filesystem being mounted.  Override for a large archive
# pool if you accept copy/symlink publishing or a same-mount export store.
ARCHIVE_ROOT=${KA_ARCHIVE_ROOT:-$(dirname "$CONTENT_ROOT")/khan-video-archive}
CONTENT_DB=${KA_CONTENT_DB:-$CONTENT_ROOT/database/content_khan_en.sqlite}
EXPORT_STAGING=${KA_EXPORT_STAGING:-}
SERVICE_USER=${KA_SERVICE_USER:-khan-archive}
SERVICE_GROUP=${KA_SERVICE_GROUP:-}
PUBLISH_MODE=${KA_PUBLISH_MODE:-hardlink}
PUBLISH_HELPER=${KA_PUBLISH_HELPER:-auto}
CONFIG_DIR=${KA_CONFIG_DIR:-/etc/khan-video-archive}
CONFIG_FILE="$CONFIG_DIR/archive.env"
SYSTEMD_DIR=${KA_SYSTEMD_DIR:-/etc/systemd/system}
UNIT_NAME=${KA_UNIT_NAME:-khan-video-archive}
INSTALL_SYSTEMD=${KA_INSTALL_SYSTEMD:-1}
CREATE_USER=${KA_CREATE_USER:-1}
LINK_CLI=${KA_LINK_CLI:-1}
ALLOW_SEPARATE_ARCHIVE=${KA_ALLOW_SEPARATE_ARCHIVE:-0}
SKIP_CHECKS=${KA_SKIP_CHECKS:-0}
YTDLP_PROXY=${KA_YTDLP_PROXY:-}
YTDLP_COOKIES=${KA_YTDLP_COOKIES:-}
YTDLP_JS_RUNTIME=${KA_YTDLP_JS_RUNTIME:-node}
KALITE_CONTAINER=${KA_KALITE_CONTAINER:-}

usage() {
    cat <<'EOF'
Install the KA Lite Khan Academy video archive worker.

  sudo ./install.sh \
    --content-db /srv/ka-lite/content/database/content_khan_en.sqlite \
    --content-root /srv/ka-lite/content \
    --archive-root /srv/ka-lite/khan-video-archive

The worker is installed but deliberately not enabled or started: the
operator decides when bandwidth, storage and YouTube cookies are available.

Options may also be supplied as KA_* environment variables.  Useful flags:
  --no-systemd              install files and config only (unprivileged)
  --no-user                 do not create the service account
  --unit-name NAME          systemd unit name (default khan-video-archive)
  --config-dir DIR          where archive.env is written
  --prefix DIR              application prefix
  --publish-mode MODE       hardlink, symlink, or copy
  --allow-separate-archive  permit archive media on another mount
  --no-link                 do not install /usr/local/bin/ka-archive
  --skip-checks             do not fail on missing tools/content DB
EOF
}

need_root() {
    if [[ $(id -u) -ne 0 ]]; then
        echo "ERROR: this step needs root (run with sudo)." >&2
        exit 1
    fi
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --prefix) PREFIX=$2; shift 2 ;;
        --archive-root) ARCHIVE_ROOT=$2; shift 2 ;;
        --content-root) CONTENT_ROOT=$2; shift 2 ;;
        --content-db) CONTENT_DB=$2; shift 2 ;;
        --staging) EXPORT_STAGING=$2; shift 2 ;;
        --user) SERVICE_USER=$2; shift 2 ;;
        --group) SERVICE_GROUP=$2; shift 2 ;;
        --publish-mode) PUBLISH_MODE=$2; shift 2 ;;
        --publish-helper) PUBLISH_HELPER=$2; shift 2 ;;
        --config-dir) CONFIG_DIR=$2; CONFIG_FILE="$CONFIG_DIR/archive.env"; shift 2 ;;
        --unit-name) UNIT_NAME=$2; shift 2 ;;
        --no-systemd) INSTALL_SYSTEMD=0; shift ;;
        --no-user) CREATE_USER=0; shift ;;
        --no-link) LINK_CLI=0; shift ;;
        --allow-separate-archive) ALLOW_SEPARATE_ARCHIVE=1; shift ;;
        --skip-checks) SKIP_CHECKS=1; shift ;;
        --proxy) YTDLP_PROXY=$2; shift 2 ;;
        --cookies) YTDLP_COOKIES=$2; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

case "$PUBLISH_MODE" in
    copy|hardlink|symlink|link) ;;
    *) echo "ERROR: publish mode must be copy, hardlink, or symlink" >&2; exit 2 ;;
esac
[[ "$PUBLISH_MODE" == "link" ]] && PUBLISH_MODE=hardlink
[[ -z "$SERVICE_GROUP" ]] && SERVICE_GROUP=$SERVICE_USER

if [[ "$INSTALL_SYSTEMD" == 1 || "$CONFIG_DIR" == /etc/* || "$CREATE_USER" == 1 ]]; then
    need_root
fi

# --- dependency checks -----------------------------------------------------
check_deps() {
    local missing=0
    python3 - <<'PY' || missing=1
import sys
if sys.version_info < (3, 10):
    raise SystemExit("python3 >= 3.10 required")
PY
    for tool in yt-dlp ffmpeg ffprobe; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            echo "MISSING: $tool" >&2
            missing=1
        fi
    done
    if [[ ! -f "$CONTENT_DB" ]]; then
        echo "MISSING: content database $CONTENT_DB" >&2
        echo "  Point --content-db at KA Lite's content_khan_en.sqlite." >&2
        missing=1
    fi
    if [[ "$missing" == 0 ]]; then
        echo "Dependencies OK (python3, yt-dlp, ffmpeg, ffprobe)."
    fi
    return "$missing"
}

if [[ "$SKIP_CHECKS" != 1 ]]; then
    check_deps || {
        echo "Install the missing tools, or rerun with --skip-checks." >&2
        exit 1
    }
fi

# --- service account and directories --------------------------------------
if [[ "$CREATE_USER" == 1 ]]; then
    if ! id "$SERVICE_USER" >/dev/null 2>&1; then
        useradd --system --home-dir "$ARCHIVE_ROOT" --shell /usr/sbin/nologin \
            --user-group "$SERVICE_USER"
        SERVICE_GROUP=$(id -gn "$SERVICE_USER")
        echo "Created service account $SERVICE_USER:$SERVICE_GROUP"
    else
        SERVICE_GROUP=$(id -gn "$SERVICE_USER")
    fi
fi

install -d -m 0755 "$PREFIX"
install -d -m 0755 "$ARCHIVE_ROOT"
install -d -m 0755 "$ARCHIVE_ROOT/Khan-Academy-Archive"
install -d -m 0755 "$ARCHIVE_ROOT/Khan-Academy-Archive/metadata"
install -d -m 0755 "$ARCHIVE_ROOT/Khan-Academy-Archive/playlists"
install -d -m 0755 "$ARCHIVE_ROOT/backups"

# The export store must share a filesystem with content for hardlinks.
if [[ -z "$EXPORT_STAGING" ]]; then
    if [[ "$PUBLISH_MODE" == "hardlink" || "$PUBLISH_MODE" == "symlink" ]]; then
        EXPORT_STAGING="$CONTENT_ROOT/.khan-video-archive/exports"
    else
        EXPORT_STAGING="$ARCHIVE_ROOT/exports-staging"
    fi
fi
install -d -m 0755 "$EXPORT_STAGING"

mount_of() {
    findmnt -T "$1" -o TARGET -n 2>/dev/null || stat -c %m "$1"
}

if [[ "$PUBLISH_MODE" == "hardlink" ]]; then
    content_mount=$(mount_of "$CONTENT_ROOT")
    export_mount=$(mount_of "$EXPORT_STAGING")
    if [[ "$content_mount" != "$export_mount" ]]; then
        echo "ERROR: hardlink mode needs the export store and content on one mount:" >&2
        echo "  content: $CONTENT_ROOT ($content_mount)" >&2
        echo "  export : $EXPORT_STAGING ($export_mount)" >&2
        echo "Put the export store under the content mount (the default), or" >&2
        echo "use --publish-mode symlink|copy." >&2
        exit 1
    fi
fi

if [[ "$ALLOW_SEPARATE_ARCHIVE" != 1 ]]; then
    content_mount=$(mount_of "$CONTENT_ROOT")
    archive_mount=$(mount_of "$ARCHIVE_ROOT")
    if [[ "$content_mount" != "$archive_mount" ]]; then
        echo "ERROR: content and archive are on different mounts:" >&2
        echo "  content: $CONTENT_ROOT ($content_mount)" >&2
        echo "  archive: $ARCHIVE_ROOT ($archive_mount)" >&2
        echo "Generic layouts keep both under one mount. If the canonical media" >&2
        echo "must live elsewhere, place KA_EXPORT_STAGING on the content mount" >&2
        echo "and rerun with --allow-separate-archive." >&2
        exit 1
    fi
fi

if [[ "$CREATE_USER" == 1 ]]; then
    chown -R "$SERVICE_USER:$SERVICE_GROUP" "$ARCHIVE_ROOT" "$EXPORT_STAGING"
fi

# --- install application ---------------------------------------------------
rsync -a --delete \
    --exclude '__pycache__' \
    "$HERE/ka_archive" "$HERE/tests" "$HERE/dedupe-hardlink.py" \
    "$HERE/README.md" "$HERE/CONTRIBUTION.md" "$HERE/LICENSE" "$PREFIX/" 2>/dev/null || {
        cp -a "$HERE/ka_archive" "$HERE/tests" "$HERE/dedupe-hardlink.py" \
            "$HERE/README.md" "$HERE/CONTRIBUTION.md" "$HERE/LICENSE" "$PREFIX/"
    }

install -d -m 0750 "$CONFIG_DIR"
umask 027
cat > "$CONFIG_FILE" <<EOF
# Generated by khan-video-archive/install.sh
KA_ARCHIVE_ROOT=$ARCHIVE_ROOT
KA_CONTENT_DB=$CONTENT_DB
KA_KALITE_CONTENT=$CONTENT_ROOT
KA_EXPORT_STAGING=$EXPORT_STAGING
KA_PUBLISH_MODE=$PUBLISH_MODE
KA_PUBLISH_HELPER=$PUBLISH_HELPER
KA_KALITE_CONTAINER=$KALITE_CONTAINER
KA_YTDLP_PROXY=$YTDLP_PROXY
KA_YTDLP_COOKIES=$YTDLP_COOKIES
KA_YTDLP_JS_RUNTIME=$YTDLP_JS_RUNTIME
EOF
chmod 0640 "$CONFIG_FILE"
if [[ $(id -u) -eq 0 ]]; then
    chown "root:$SERVICE_GROUP" "$CONFIG_DIR" "$CONFIG_FILE"
    chmod 0750 "$CONFIG_DIR"
fi

install -d -m 0755 "$PREFIX/bin"
sed -e "s|@PREFIX@|$PREFIX|g" \
    -e "s|@CONFIG@|$CONFIG_FILE|g" \
    "$HERE/bin/ka-archive.in" > "$PREFIX/bin/ka-archive"
chmod 0755 "$PREFIX/bin/ka-archive"

if [[ "$INSTALL_SYSTEMD" == 1 ]]; then
    sed -e "s|@PREFIX@|$PREFIX|g" \
        -e "s|@ARCHIVE@|$ARCHIVE_ROOT|g" \
        -e "s|@USER@|$SERVICE_USER|g" \
        -e "s|@GROUP@|$SERVICE_GROUP|g" \
        -e "s|@CONFIG@|$CONFIG_FILE|g" \
        "$HERE/systemd/khan-video-archive.service.in" \
        > "$SYSTEMD_DIR/$UNIT_NAME.service"
    chmod 0644 "$SYSTEMD_DIR/$UNIT_NAME.service"
    if [[ "$LINK_CLI" == 1 && "$UNIT_NAME" == "khan-video-archive" ]]; then
        ln -sfn "$PREFIX/bin/ka-archive" /usr/local/bin/ka-archive
    fi
    systemctl daemon-reload
    echo "Installed $SYSTEMD_DIR/$UNIT_NAME.service (not enabled)."
else
    echo "Systemd unit skipped (--no-systemd)."
fi

cat <<EOF

Installed:
  application : $PREFIX
  config      : $CONFIG_FILE
  archive     : $ARCHIVE_ROOT
  exports     : $EXPORT_STAGING
  publish     : $PUBLISH_MODE (helper: $PUBLISH_HELPER)

Next steps:
  1. Review $CONFIG_FILE (proxy/cookies if needed).
  2. Initialize the index and queue:
       ka-archive index
       ka-archive select
       ka-archive init
       ka-archive queue
  3. Start the worker:
       sudo systemctl start khan-video-archive
       journalctl -u khan-video-archive -f
  4. Publish exports (the worker does this automatically):
       ka-archive publish --link

The service is NOT enabled at boot.  Enable it explicitly only after the
archive pool, network and cookies are known to be available.
EOF
