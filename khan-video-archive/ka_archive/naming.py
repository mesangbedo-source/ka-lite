"""Deterministic, filesystem-safe naming.

Convention (frozen):

    NNNNN_Video_Title_[YouTubeID].ext       for media
    Human_Readable_Folder                   for curriculum folders

Rules enforced here:
  * no whitespace anywhere in a filename or folder name
  * five-digit zero-padded global index
  * original YouTube id preserved verbatim inside square brackets
  * forbidden / dangerous characters removed
  * visible title truncated on a UTF-8 character boundary
  * folder collisions resolved deterministically
"""
from __future__ import annotations

import re
import unicodedata

# Path separators, Windows-reserved characters, and control characters.
_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_WS = re.compile(r"\s+")
_MULTI_US = re.compile(r"_{2,}")
# Characters that are legal on most filesystems but hostile to shells,
# HTML, torrent UIs and SMB shares.  Deliberately NOT stripped: apostrophes
# (including the curly form used by Khan Academy titles such as "it’s"),
# commas, and ordinary punctuation that carries meaning in a lesson title.
_HOSTILE = re.compile(r"[`$&;!(){}\[\]<>|*?~^%\\]")


def _truncate_bytes(text: str, max_bytes: int) -> str:
    """Truncate on a UTF-8 character boundary so we never emit invalid bytes."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes]
    # Drop a trailing partial multi-byte sequence.
    while cut:
        try:
            return cut.decode("utf-8")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def sanitize(text: str, max_bytes: int = 80, keep_hostile: bool = False) -> str:
    """Convert an arbitrary title into a safe, space-free filename component."""
    if text is None:
        text = ""
    out = unicodedata.normalize("NFC", str(text))
    out = _FORBIDDEN.sub(" ", out)
    if not keep_hostile:
        out = _HOSTILE.sub(" ", out)
    out = _WS.sub("_", out.strip())
    out = _MULTI_US.sub("_", out)
    out = out.strip("_.-")
    out = _truncate_bytes(out, max_bytes)
    out = out.strip("_.-")
    out = _MULTI_US.sub("_", out)
    return out or "untitled"


def folder_name(title: str, max_bytes: int = 120) -> str:
    """Folder names follow the same rules but keep more bytes."""
    return sanitize(title, max_bytes=max_bytes)


def media_basename(index: int, title: str, youtube_id: str,
                   max_bytes: int = 80) -> str:
    """`NNNNN_Title_With_Underscores_[YouTubeID]` (no extension)."""
    safe = sanitize(title, max_bytes=max_bytes)
    return f"{index:05d}_{safe}_[{youtube_id}]"


def media_filename(index: int, title: str, youtube_id: str, ext: str,
                   max_bytes: int = 80) -> str:
    if not ext.startswith("."):
        ext = "." + ext
    return media_basename(index, title, youtube_id, max_bytes) + ext


def uniquify(names: list[str]) -> list[str]:
    """Resolve sibling collisions deterministically, preserving order.

    The first occurrence keeps the bare name; later ones get `_2`, `_3`, ...
    Callers must pass names in curriculum sort order so the result is stable.
    """
    seen: dict[str, int] = {}
    result: list[str] = []
    for name in names:
        key = name.lower()
        if key not in seen:
            seen[key] = 1
            result.append(name)
        else:
            seen[key] += 1
            candidate = f"{name}_{seen[key]}"
            while candidate.lower() in seen:
                seen[key] += 1
                candidate = f"{name}_{seen[key]}"
            seen[candidate.lower()] = 1
            result.append(candidate)
    return result
