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

Directory listings and gamelists are cached, trusted for a few seconds, then
revalidated by modification time, and the roots are resolved once rather
than per game: a page of cards whose folders were read moments ago costs no
filesystem calls but a `stat` per cover found, which matters on a network
share.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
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

    Thread-safe; one instance serves every folder library. Directory listings
    and parsed gamelists are trusted for `fresh_for` seconds without touching
    the disk, then revalidated by modification time, so rendering a page
    costs almost no filesystem calls once its folders have been read.
    """

    def __init__(self, max_dirs: int = 2048, max_gamelists: int = 256,
                 fresh_for: float = 10.0):
        self._lock = threading.Lock()
        self._fresh_for = fresh_for
        # dir -> (read at, mtime_ns, {casefold name: name})
        self._dirs = _Bounded(max_dirs)
        # gamelist path -> (read at, mtime_ns, size, {key: [rel]})
        self._lists = _Bounded(max_gamelists)
        # root -> (read at, resolved root or None)
        self._roots = _Bounded(64)

    # -- cached disk reads --------------------------------------------------

    def _names(self, directory: Path) -> dict[str, str]:
        """A directory's entries by case-folded name; empty when it is absent."""
        key = str(directory)
        now = time.monotonic()
        with self._lock:
            cached = self._dirs.hit(key)
        if cached is not None and now - cached[0] < self._fresh_for:
            return cached[2]
        try:
            mtime = directory.stat().st_mtime_ns
        except OSError:
            with self._lock:
                self._dirs.put(key, (now, None, {}))
            return {}
        if cached is not None and cached[1] == mtime:
            with self._lock:
                self._dirs.put(key, (now, mtime, cached[2]))
            return cached[2]
        names: dict[str, str] = {}
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    names.setdefault(entry.name.casefold(), entry.name)
        except OSError:
            names = {}
        with self._lock:
            self._dirs.put(key, (now, mtime, names))
        return names

    def _gamelist(self, directory: Path) -> dict[str, list[str]]:
        """`directory/gamelist.xml` as {case-folded game path: [art paths]}.

        Both sides are relative to `directory`, normalised. Found with one
        `stat` (frontends write the name in lower case), never by listing a
        platform folder that may hold tens of thousands of ROMs. A file that
        is too big, declares a DOCTYPE or ENTITY, or does not parse gives
        nothing.
        """
        path = directory / "gamelist.xml"
        key = str(path)
        now = time.monotonic()
        with self._lock:
            cached = self._lists.hit(key)
        if cached is not None and now - cached[0] < self._fresh_for:
            return cached[3]
        try:
            st = path.stat()
        except OSError:
            with self._lock:
                self._lists.put(key, (now, None, None, {}))
            return {}
        if cached is not None and cached[1:3] == (st.st_mtime_ns, st.st_size):
            with self._lock:
                self._lists.put(key, (now, *cached[1:]))
            return cached[3]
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
            self._lists.put(key, (now, st.st_mtime_ns, st.st_size, art))
        return art

    def resolved_roots(self, *roots: Path | None) -> tuple[Path, ...]:
        """The given roots, resolved, cached like a directory listing."""
        out = []
        now = time.monotonic()
        for root in roots:
            if root is None:
                continue
            key = str(root)
            with self._lock:
                cached = self._roots.hit(key)
            if cached is None or now - cached[0] >= self._fresh_for * 6:
                try:
                    resolved = Path(root).resolve()
                except (OSError, RuntimeError):
                    resolved = None
                cached = (now, resolved)
                with self._lock:
                    self._roots.put(key, cached)
            if cached[1] is not None:
                out.append(cached[1])
        return tuple(out)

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
        for index, entry in enumerate(entries):
            directory = entry.parent
            # A gamelist in this folder or any above it, up to the platform,
            # may list the entry by its path relative to that gamelist.
            for listing in folders[index:]:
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
        roots = self.resolved_roots(library_root, media_root)
        for candidate in self.candidates(launch, library_root, media_root):
            path = safe_image(candidate, roots)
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

    The final component is opened without following a symlink, where the
    platform allows it, and the opened file itself is checked to be a regular
    file under the size cap, so swapping it for a link after the check
    cannot reach outside the roots. Returns None when the file is no longer
    safe or its bytes are not an image, whatever its name says.
    """
    safe = safe_image(path, roots)
    if safe is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(safe, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_IMAGE_BYTES:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(MAX_IMAGE_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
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


#: What a lookup callback reports back to `CoverLookup`.
LOOKED_UP = "looked-up"      # the provider answered (found or not)
FAILED = "failed"            # unreachable or refused: back off a while
QUOTA = "quota"              # the provider's allowance is spent: stop for the day
BUSY = "busy"                # another provider run has the provider: wait a bit


def _next_utc_midnight(now: float) -> float:
    return (int(now // 86400) + 1) * 86400.0


class CoverLookup:
    """Provider cover lookups for folder games, one at a time, off the page.

    `request` only queues: the Library page never waits on a provider. A
    single worker thread runs `lookup(job)` for each queued game, pausing
    between lookups, and exits when the queue is empty. Bounds:

    * the queue is de-duplicated and holds at most `max_pending` games;
      anything dropped is asked for again the next time its card is shown;
    * at most `daily_budget` lookups per UTC day, so browsing a large library
      cannot spend a provider quota that import identification relies on;
    * a failed lookup stops the worker for `backoff` seconds and a spent
      quota until the next UTC day; the queue is cleared, nothing is
      remembered about those games, and their cards ask again later.

    `flush` runs after every `flush_every` lookups and whenever the worker
    stops, so answers reach disk in batches rather than one write each.
    """

    MAX_PENDING = 500
    PAUSE = 1.0
    DAILY_BUDGET = 2000
    BACKOFF = 600.0
    BUSY_WAIT = 60.0
    FLUSH_EVERY = 25

    def __init__(self, lookup, *, flush=None, pause: float | None = None,
                 max_pending: int | None = None, daily_budget: int | None = None,
                 backoff: float | None = None, clock=time.time):
        self._lookup = lookup
        self._flush = flush
        self._pause = self.PAUSE if pause is None else pause
        self._max = self.MAX_PENDING if max_pending is None else max_pending
        self._budget = self.DAILY_BUDGET if daily_budget is None else daily_budget
        self._backoff = self.BACKOFF if backoff is None else backoff
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: OrderedDict[str, dict] = OrderedDict()
        self._running: str = ""
        self._thread: threading.Thread | None = None
        self._paused_until = 0.0
        self._day = -1
        self._spent = 0

    def paused_until(self) -> float:
        """Unix time before which no lookup is queued, or 0."""
        with self._lock:
            return self._paused_until

    def request(self, key: str, job: dict) -> bool:
        """Queue one lookup; False when paused, already queued, or full."""
        with self._lock:
            if self._clock() < self._paused_until:
                return False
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

    def _stop(self, until: float) -> None:
        """Pause until `until` and forget the queue (called with the lock held)."""
        self._paused_until = until
        self._pending.clear()

    def _take(self):
        """The next job, or None when the worker should exit."""
        with self._lock:
            now = self._clock()
            day = int(now // 86400)
            if day != self._day:
                self._day, self._spent = day, 0
            if self._spent >= self._budget:
                self._stop(_next_utc_midnight(now))
            if not self._pending or now < self._paused_until:
                self._running = ""
                return None
            key, job = self._pending.popitem(last=False)
            self._running = key
            self._spent += 1
            return key, job

    def _run(self) -> None:
        done = 0
        try:
            while (taken := self._take()) is not None:
                key, job = taken
                try:
                    outcome = self._lookup(job)
                except Exception:  # enhancement only: a failed lookup leaves the card blank
                    log.debug("cover lookup failed for %s", key, exc_info=True)
                    outcome = FAILED
                with self._lock:
                    self._running = ""
                    now = self._clock()
                    if outcome == QUOTA:
                        self._stop(_next_utc_midnight(now))
                    elif outcome == FAILED:
                        self._stop(now + self._backoff)
                    elif outcome == BUSY:
                        self._spent -= 1
                        self._stop(now + self.BUSY_WAIT)
                if outcome == LOOKED_UP:
                    done += 1
                    if done % self.FLUSH_EVERY == 0:
                        self._call_flush()
                if self._pause:
                    time.sleep(self._pause)
        finally:
            self._call_flush()
            with self._lock:
                self._thread = None
                # A request that arrived while this worker was finishing saw
                # it alive and did not start another; start one for it now.
                if self._pending and self._clock() >= self._paused_until:
                    self._thread = threading.Thread(target=self._run,
                                                    name="romarr-cover-lookup", daemon=True)
                    self._thread.start()

    def _call_flush(self) -> None:
        if self._flush is None:
            return
        try:
            self._flush()
        except Exception:  # a failed save is retried at the next flush
            log.warning("could not save cover lookups", exc_info=True)

    def wait(self, timeout: float = 5.0) -> bool:
        """Block until the worker has stopped (tests and shutdown); True when it did."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                idle = not self._pending and not self._running and self._thread is None
            if idle:
                return True
            time.sleep(0.01)
        return False
