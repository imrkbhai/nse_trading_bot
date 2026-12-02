"""File-backed store for the Pine Script indicators shown on the chart page."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

SCRIPT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_SOURCE_BYTES = 256 * 1024
CATEGORY = "My scripts"
_TITLE = re.compile(
    r"""^\s*(?:indicator|strategy)\s*\(\s*(?:title\s*=\s*)?(["'])(.+?)\1""",
    re.MULTILINE,
)


class PineStoreError(ValueError):
    pass


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64].strip("-")
    if not slug:
        raise PineStoreError("Name must contain letters or digits")
    return slug


def script_title(source: str, fallback: str) -> str:
    m = _TITLE.search(source)
    return m.group(2).strip() if m else fallback


class PineStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def _path(self, sid: str) -> Path:
        if not SCRIPT_ID.match(sid or ""):
            raise PineStoreError(f"Invalid script id: {sid!r}")
        return self.root / f"{sid}.pine"

    def _ids(self) -> List[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.stem for p in self.root.glob("*.pine") if SCRIPT_ID.match(p.stem))

    def get(self, sid: str) -> str:
        path = self._path(sid)
        if not path.is_file():
            raise KeyError(sid)
        return path.read_text(encoding="utf-8")

    def save(self, sid: str, source: str) -> dict:
        if not isinstance(source, str) or not source.strip():
            raise PineStoreError("Script source is empty")
        if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise PineStoreError("Script is larger than 256 KB")
        path = self._path(sid)
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".pine.tmp")
        tmp.write_text(source, encoding="utf-8", newline="\n")
        tmp.replace(path)
        return self._summary(sid, source)

    def delete(self, sid: str) -> None:
        path = self._path(sid)
        if not path.is_file():
            raise KeyError(sid)
        path.unlink()

    def _summary(self, sid: str, source: str) -> dict:
        path = self._path(sid)
        updated = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat() if path.exists() else None
        return {"id": sid, "title": script_title(source, sid), "updated": updated}

    def list(self) -> List[dict]:
        return [self._summary(sid, self.get(sid)) for sid in self._ids()]

    def manifest(self) -> List[dict]:
        """Indicator-picker entries. Names are the scripts' titles, made unique."""
        entries, seen = [], {}
        for sid in self._ids():
            source = self.get(sid)
            title = script_title(source, sid)
            seen[title] = seen.get(title, 0) + 1
            entries.append((sid, title, source))
        out = []
        for sid, title, source in entries:
            name = title if seen[title] == 1 else f"{title} ({sid})"
            out.append({"id": sid, "name": name, "script": source, "language": "pine",
                        "enabled": False, "category": CATEGORY})
        return out
