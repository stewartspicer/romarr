"""Box art for folder-library games, read back from what is already on disk.

A RomM, Gaseous or Jellyfin library hands ROMarr a cover URL with every game.
A plain folder has no server to ask, so its Library cards were always blank,
even after ROMarr's own media scrape (#542) had saved the art beside the ROMs.

This module finds that art again, in the two layouts the scraper writes and
the frontends read:

* **EmulationStation / RetroBat / Batocera**: `<system>/images/<rom>-thumb.*`
  beside the ROMs, and whatever `<system>/gamelist.xml` points a game at
  (`<thumbnail>`, `<boxart>` or `<image>`), which covers art from Skraper and
  other scrapers that name files their own way.
* **ES-DE**: `downloaded_media/<system>/covers/<rom>.*`.

When nothing is on disk, `CoverLookup` asks the configured metadata
provider (IGDB, ScreenScraper, ...) for a cover in the background, one game at
a time, and the app stores the answer -- found or not -- in the state file, so
a restart does not ask again. Nothing is written into the ROM folders; the
Scrape media run is still the way to save art where frontends read it.

Path safety: a candidate is served only when it resolves to a regular file
inside the library root or its media root, has an image extension, is not
larger than `MAX_IMAGE_BYTES`, and its first bytes are an image. A
`gamelist.xml` entry such as `../../etc/passwd` or an absolute path elsewhere
is dropped, not followed. Callers look games up by an opaque key, never by a
path the client supplies.

Disk reads are cached per directory and revalidated by its modification
time, so a page of 120 cards costs a handful of `stat` calls rather than
hundreds, which matters on a network share.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from pathlib import Path

from . import scrape_media
from .platforms import by_slug

log = logging.getLogger(__name__)

IMAGE_EXTENSIONS = scrape_media.IMAGE_EXTENSIONS
MAX_IMAGE_BYTES = scrape_media.MAX_IMAGE_BYTES
#: A gamelist larger than this is not read for art (the largest real ones,
#: for full arcade sets, are a few MB).
MAX_GAMELIST_BYTES = 32 * 1024 * 1024
#: Gamelist elements that point at box art, best first.
GAMELIST_TAGS = ("thumbnail", "boxart", "image")
#: How far above the launch file a game's own name is looked for: a game
#: folder's launch file sits one or two levels inside it.
MAX_ANCESTORS = 3
CONTENT_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif",
                 ".webp": "image/webp"}


def cover_key(game_id: str) -> str:
    """The opaque key a cover URL carries instead of the game's file path."""
    return hashlib.sha1(str(game_id).encode("utf-8", "surrogatepass")).hexdigest()[:20]


def _within(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


class _Bounded(OrderedDict):
    """A small least-recently-used map."""

    def __init__(self, size: int):
        super().__init__()
        self.size = size

    def put(self, key, value):
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.size:
            self.popitem(last=False)

    def hit(self, key):
        value = self.get(key)
        if value is not None:
            self.move_to_end(key)
        return value


class CoverIndex:
    """Finds the cover image on disk for a folder-library game.

    Thread-safe; one instance serves every folder library.
    """

    def __init__(self, max_dirs: int = 2048, max_gamelists: int = 256):
        self._lock = threading.Lock()
        self._dirs = _Bounded(max_dirs)          # dir -> (mtime_ns, {casefold name: name})
        self._lists = _Bounded(max_gamelists)    # gamelist -> (mtime_ns, size, {key: [rel]})

    # -- cached disk reads --------------------------------------------------

    def _names(self, directory: Path) -> dict[str, str]:
        """A directory's entries by case-folded name; empty when it is absent."""
        key = str(directory)
        try:
            mtime = directory.stat().st_mtime_ns
        except OSError:
            with self._lock:
                self._dirs.pop(key, None)
            return {}
        with self._lock:
            cached = self._dirs.hit(key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        names: dict[str, str] = {}
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    names.setdefault(entry.name.casefold(), entry.name)
        except OSError:
            return {}
        with self._lock:
            self._dirs.put(key, (mtime, names))
        return names

    def _gamelist(self, directory: Path) -> dict[str, list[str]]:
        """`directory/gamelist.xml` as {case-folded game path: [art paths]}.

        Both sides are relative to `directory`, normalised. A file that is too
        big, declares a DOCTYPE or ENTITY, or does not parse gives nothing.
        """
        names = self._names(directory)
        actual = names.get("gamelist.xml")
        if not actual:
            return {}
        path = directory / actual
        try:
            st = path.stat()
        except OSError:
            return {}
        with self._lock:
            cached = self._lists.hit(str(path))
        if cached is not None and cached[:2] == (st.st_mtime_ns, st.st_size):
            return cached[2]
        art: dict[str, list[str]] = {}
        if st.st_size <= MAX_GAMELIST_BYTES:
            try:
                root = scrape_media._read_gamelist(path)
            except (OSError, ValueError, ET.ParseError):
                root = None
            for game in (root.iter("game") if root is not None else ()):
                rom = _relative(game.findtext("path"))
                if not rom:
                    continue
                found = [rel for tag in GAMELIST_TAGS
                         if (rel := _relative(game.findtext(tag)))]
                if found:
                    art.setdefault(os.path.normpath(rom).casefold(), found)
        with self._lock:
            self._lists.put(str(path), (st.st_mtime_ns, st.st_size, art))
        return art

    # -- lookup -------------------------------------------------------------

    def _named(self, folder: Path, base: str) -> Path | None:
        """`folder/<base>.<image ext>`, matched without regard to case."""
        names = self._names(folder)
        for ext in IMAGE_EXTENSIONS:
            actual = names.get(f"{base}{ext}".casefold())
            if actual:
                return folder / actual
        return None

    def candidates(self, launch: Path, library_root: Path, media_root: Path | None):
        """Every place art for this game could be, best first (unchecked)."""
        launch = Path(launch)
        root = Path(library_root)
        # The launch file, then each folder above it that could be the game
        # (`psx/Game/disc.cue` is the game `psx/Game`), stopping above the
        # platform folder and never leaving the library root.
        entries = [launch]
        for parent in launch.parents:
            if (len(entries) > MAX_ANCESTORS or parent == root
                    or root not in parent.parents or parent.parent == root):
                break
            entries.append(parent)
        folders = [entry.parent for entry in entries]
        for entry in entries:
            directory = entry.parent
            # A gamelist in this folder or any above it, up to the platform,
            # may list the entry by its path relative to that gamelist.
            for listing in folders[folders.index(directory):]:
                rel = os.path.normpath(os.path.relpath(entry, listing)).casefold()
                for art in self._gamelist(listing).get(rel, ()):
                    yield listing / art
            stem = entry.stem if entry == launch else entry.name
            if hit := self._named(directory / "images", f"{stem}-thumb"):
                yield hit
            if media_root is not None:
                system = scrape_media.system_of(directory)
                if hit := self._named(Path(media_root) / system / "covers", stem):
                    yield hit

    def find(self, launch: Path, library_root: Path,
             media_root: Path | None = None) -> Path | None:
        """The first candidate that is a safe image file, or None."""
        roots = []
        for root in (library_root, media_root):
            if root is None:
                continue
            try:
                roots.append(Path(root).resolve())
            except (OSError, RuntimeError):
                continue
        roots_t = tuple(roots)
        for candidate in self.candidates(launch, library_root, media_root):
            path = safe_image(candidate, roots_t)
            if path is not None:
                return path
        return None


def _relative(value: str | None) -> str:
    """A gamelist path as a normalised relative path, or "" when it is unusable."""
    text = str(value or "").strip().replace("\\", "/")
    if not text or "\x00" in text:
        return ""
    text = text.removeprefix("./")
    return os.path.normpath(text) if text else ""


def safe_image(candidate: Path, roots: tuple[Path, ...]) -> Path | None:
    """`candidate`, resolved, when it may be served as a cover; else None.

    It must be a regular file inside one of `roots` (after following any
    symlink), carry an image extension and be no larger than the cap.
    """
    try:
        path = Path(candidate).resolve()
        if not roots or not _within(path, roots):
            return None
        if path.suffix.lower() not in IMAGE_EXTENSIONS:
            return None
        if not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return path


def read_image(path: Path, roots: tuple[Path, ...]) -> tuple[bytes, str] | None:
    """The bytes and content type of a cover, re-checked at read time.

    Returns None when the file is no longer safe or its bytes are not an
    image, whatever its name says.
    """
    safe = safe_image(path, roots)
    if safe is None:
        return None
    try:
        with open(safe, "rb") as handle:
            data = handle.read(MAX_IMAGE_BYTES + 1)
    except OSError:
        return None
    ext = scrape_media.sniff_image(data[:16])
    if not ext or len(data) > MAX_IMAGE_BYTES:
        return None
    return data, CONTENT_TYPES[ext]


# -- provider lookups ---------------------------------------------------------

def _platform_names(platform: str) -> list[str]:
    """The names a release may append for this platform, longest first."""
    plat = by_slug(platform) if platform else None
    names = {str(platform or "")}
    if plat is not None:
        names.update({plat.name, plat.slug, *plat.aliases})
    return sorted((n for n in names if len(n) >= 3), key=len, reverse=True)


def lookup_filename(name: str, file_name: str, local_path: str, platform: str) -> str:
    """The name to search a provider with, as `metadata.identify` expects it.

    A loose ROM is searched by its file name. A game folder is searched by its
    title, with a placeholder extension so `clean_title` does not mistake a
    dot in the title for one. Either way a trailing platform name in the
    title (`Forza Horizon 2 - Xbox 360 (2014)`) is dropped: it is part of no
    game's name and makes the search miss.
    """
    loose = bool(local_path) and Path(local_path).stem == name and file_name
    text, ext = (os.path.splitext(file_name) if loose else (str(name or ""), ".dir"))
    for alias in _platform_names(platform):
        text = re.sub(r"\s*[-\u2013\u2014:]\s*" + re.escape(alias) + r"(?=\s*(?:[\(\[]|$))",
                      "", text, flags=re.IGNORECASE)
    text = text.strip()
    return f"{text}{ext}" if text else ""


class CoverLookup:
    """Provider cover lookups for folder games, one at a time, off the page.

    `request` only queues: the Library page never waits on a provider. A
    single worker thread runs `lookup(job)` for each queued game, pausing
    between lookups to respect provider rate limits, and exits when the queue
    is empty. The queue is bounded and de-duplicated, so a 50,000-game library
    paging through the shelf never builds an unbounded backlog; anything
    dropped is asked for again the next time its card is shown.
    """

    MAX_PENDING = 500
    PAUSE = 1.0

    def __init__(self, lookup, *, pause: float | None = None,
                 max_pending: int | None = None):
        self._lookup = lookup
        self._pause = self.PAUSE if pause is None else pause
        self._max = self.MAX_PENDING if max_pending is None else max_pending
        self._lock = threading.Lock()
        self._pending: OrderedDict[str, dict] = OrderedDict()
        self._running: str = ""
        self._thread: threading.Thread | None = None

    def request(self, key: str, job: dict) -> bool:
        """Queue one lookup; False when it is already queued or the queue is full."""
        with self._lock:
            if key == self._running or key in self._pending or len(self._pending) >= self._max:
                return False
            self._pending[key] = job
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="romarr-cover-lookup",
                                                daemon=True)
                self._thread.start()
        return True

    def pending(self) -> int:
        """Lookups queued or running."""
        with self._lock:
            return len(self._pending) + (1 if self._running else 0)

    def _run(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._running = ""
                    self._thread = None
                    return
                key, job = self._pending.popitem(last=False)
                self._running = key
            try:
                self._lookup(job)
            except Exception:  # enhancement only: a failed lookup leaves the card blank
                log.debug("cover lookup failed for %s", key, exc_info=True)
            with self._lock:
                self._running = ""
            if self._pause:
                time.sleep(self._pause)

    def wait(self, timeout: float = 5.0) -> bool:
        """Block until the queue drains (tests and shutdown); True when it did."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.pending():
                return True
            time.sleep(0.01)
        return False
