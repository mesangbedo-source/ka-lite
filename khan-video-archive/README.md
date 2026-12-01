# KA Lite Khan Academy video archive

A resumable, curriculum-ordered archiver for KA Lite 0.17.5. It turns a KA
Lite content database into a structured, self-describing video archive and
publishes H.264/AAC MP4s beside the KA Lite curriculum files.

This is the pipeline that produced the existing 7,770-video archive on the
maintenance host, packaged for reuse. It is **not** part of KA Lite itself and
is not maintained or endorsed by Learning Equality.

## What it does

- Freezes a permanent five-digit index over every unique YouTube video in the
  KA Lite curriculum database.
- Downloads the best available source with `yt-dlp` (no resolution cap).
- Exports a legacy-compatible MP4 (H.264, AAC, `yuv420p`, `+faststart`) for the
  KA Lite 0.17.5 player, preserving source resolution.
- Maintains a persistent priority queue and worker lock.
- Publishes the export into the KA Lite content root as a hardlink (default),
  a relative symlink, or a copy.
- Keeps a rollback copy during quality upgrades and verifies the file KA Lite
  will actually serve.

## Requirements

- Linux with systemd
- Python 3.10+
- `yt-dlp`, `ffmpeg`, `ffprobe`
- A KA Lite 0.17.5 content database (`content_khan_en.sqlite`)
- Optional: Docker, for publishing into a root-owned content directory
- Optional: a proxy and/or Netscape cookie jar for YouTube

No Python packages are required; the toolkit uses the standard library.

## Install

```bash
sudo ./install.sh \
  --content-db /srv/ka-lite/content/database/content_khan_en.sqlite \
  --content-root /srv/ka-lite/content \
  --archive-root /srv/ka-lite/khan-video-archive
```

The defaults keep the archive and content under one mount
(`/srv/ka-lite/...`). The installer refuses a split layout unless
`--allow-separate-archive` is given, because hardlink publishing must not
depend on two filesystems being available.

The installer:

1. checks dependencies and the content database;
2. creates the `khan-archive` service account and archive directories;
3. copies the toolkit to `/opt/khan-video-archive`;
4. writes `/etc/khan-video-archive/archive.env` (mode 0640);
5. installs `/usr/local/bin/ka-archive` and the systemd unit.

It does **not** start or enable the worker. Nothing is downloaded at install
time.

Common options:

```text
--prefix DIR            application prefix (default /opt/khan-video-archive)
--archive-root DIR      canonical archive + metadata (default /srv/khan-video-archive)
--content-root DIR      KA Lite content directory (default /srv/ka-lite/content)
--content-db FILE       KA Lite content_khan_en.sqlite (required)
--staging DIR           permanent export store
--publish-mode MODE     hardlink (default), symlink, or copy
--publish-helper MODE   auto (default), direct, or docker
--user NAME             service account (default khan-archive)
--proxy URL             passed to yt-dlp
--cookies FILE          Netscape cookie jar
--unit-name NAME        systemd unit name (default khan-video-archive)
--no-link               do not install /usr/local/bin/ka-archive
--no-systemd            files/config only (usable unprivileged for testing)
--no-user               do not create the service account
--allow-separate-archive  canonical media may live on another mount
--skip-checks           bypass dependency checks
```

## First run

```bash
ka-archive index
ka-archive select
ka-archive init
ka-archive queue
sudo systemctl start khan-video-archive
journalctl -u khan-video-archive -f
```

`index`, `select` and `init` are idempotent. `queue` builds the persistent
work queue; `run` is the worker used by systemd.

## Publish modes

The export store (`KA_EXPORT_STAGING`) is the permanent home of the validated
MP4s. Content entries are created atomically:

| mode | content entry | requirements |
| --- | --- | --- |
| `hardlink` | regular file sharing the export inode | export store and content on one filesystem |
| `symlink` | relative symlink into the export store | export store under the content mount |
| `copy` | independent copy; staged file removed | enough free space |

**Hardlink is the default** because it works through the Docker bind mount and
keeps the upgrade/rollback path safe: replacing the staged file does not
change the old content inode until the swap is verified. Symlink mode is
supported for simple publish-only installations; `ka-archive upgrade` refuses
it because a symlink follows the staging path and cannot preserve the previous
file for rollback.

If the content directory is root-owned (the usual Docker layout), publishing
retries inside a throw-away `alpine` container. Set `KA_PUBLISH_HELPER=direct`
to forbid that, or `docker` to require it. The helper is intentionally not the
KA Lite service image: a container from that image can join the compose log
stream and abort the KA Lite stack.

## Configuration

All paths are environment variables read by `ka_archive/config.py`. The
installed defaults live in `/etc/khan-video-archive/archive.env`. Important
knobs:

| variable | meaning |
| --- | --- |
| `KA_ARCHIVE_ROOT` | canonical archive, metadata, state |
| `KA_CONTENT_DB` | KA Lite content database (read-only) |
| `KA_KALITE_CONTENT` | content directory served by KA Lite |
| `KA_EXPORT_STAGING` | permanent export store |
| `KA_PUBLISH_MODE` | `hardlink`, `symlink`, or `copy` |
| `KA_PUBLISH_HELPER` | `auto`, `direct`, or `docker` |
| `KA_KALITE_CONTAINER` | container name for optional `videoscan` |
| `KA_YTDLP_PROXY` | passed explicitly to every yt-dlp call |
| `KA_YTDLP_COOKIES` | Netscape cookie jar; enables `--ignore-config` |
| `KA_EXPORT_CRF`, `KA_EXPORT_PRESET` | x264 quality settings |

## Layout

```
/srv/ka-lite/
  khan-video-archive/
    Khan-Academy-Archive/
    01-Math/<topic>/.../NNNNN_Title_[YouTubeID].mp4|mkv|webm
    metadata/            index, manifests, state, logs, checksums
    playlists/           M3U8 playlists
  backups/               rollback copies during upgrades
  exports-staging/       export store when not inside content
```

Generated media, state, cookies and credentials are never committed. See
`.gitignore`.

## Testing

```bash
cd khan-video-archive
python3 -m unittest discover -s tests -v
```

The suite covers naming, index, export decisions, queue ordering, capacity,
upgrades, deduplication, and the new hardlink/symlink/copy publishing paths.
Database-dependent tests skip automatically when `KA_CONTENT_DB` is absent.

## Operational notes

- The worker is deliberately not `WantedBy`-enabled at install time. Start it
  when the archive pool, network and cookies are available.
- `systemctl stop` finishes the current item (up to `TimeoutStopSec=300`).
- Exit codes `0`, `3`, `4`, `6` mean queue exhausted, storage reserve reached,
  interrupted, or only unavailable content remains; they are not restarts.
- YouTube is a moving target. Re-downloads produce different bytes; checksums
  pin the published archive and must not be silently refreshed.
- KA Lite 0.17.5 only. Kolibri is not addressed.

## Validation

Validated on 2026-11-30 with the real 91 MB KA Lite content database:

- `python3 -m unittest discover -s tests`: **130 tests OK**, 18 DB-dependent
  tests skipped when the database was absent.
- Unprivileged installer run into a temporary prefix produced a working
  `ka-archive` wrapper and environment file.
- `ka-archive index` built the full **8,033-video** global index from 11,235
  curriculum references; `ka-archive init` initialised the state database.
- `ka-archive publish --link` created a hardlink (`st_nlink=2`, same inode) and
  `ffprobe` read H.264 through the content path.
- `ka-archive publish --mode symlink` created a relative symlink
  (`.khan-video-archive/exports/<id>.mp4`) that resolved and probed correctly.
- A real systemd install (isolated unit name and paths) passed
  `systemd-analyze verify`; `systemctl start` ran the worker as its service
  account and exited 0, and a `systemd-run` smoke test completed in 98 ms.
- The split-mount guard rejected an archive on `/dev/shm` with content on
  `/home` exactly as intended.
- The existing production `khan-video-archive.service` was not modified.

No live YouTube download was attempted during this validation; network,
proxy and cookie availability are operator concerns.

## Provenance and AI disclosure

The archival toolkit was written with AI assistance (the `pi` coding agent,
DeepSeek V4.1 Flash) and reviewed against the recovered curriculum database.
The human owner decided licensing and publication. It is not Learning
Equality code and no upstream pull request is implied.

See `CONTRIBUTION.md` for the full provenance note, AI disclosure, upstream
policy review, validation environment, and known limitations.

KA Lite itself is MIT-licensed by Learning Equality. See the repository
`LICENSE` and the copy in this directory.
