"""
radio_library.py - keeps track of the songs in the Nightcore folder and decides
what plays next.

Pure standard library (no Discord, no yt-dlp), so it is easy to test on its own.

Rules:
  * Songs play in a shuffled "bag": every song plays once before any repeats.
  * A song that appears in the folder after startup (because the downloader
    fetched it) jumps to the front of the upcoming queue, so new playlist
    additions are heard soon instead of after the whole bag is used up.
  * Files younger than `settle_seconds` are ignored, so a half-converted mp3
    is never put on air.
"""
from __future__ import annotations

import random
import time
from collections import deque
from pathlib import Path


class TrackLibrary:
    def __init__(self, folder: Path | str, extension: str = "mp3", settle_seconds: float = 20.0):
        self.folder = Path(folder)
        self.extension = extension.lstrip(".").lower()
        self.settle_seconds = settle_seconds
        self._known: set[Path] = set()
        self._queue: deque[Path] = deque()
        self._last: Path | None = None
        self._initialised = False

    @property
    def count(self) -> int:
        return len(self._known)

    def scan(self) -> list[Path]:
        """All finished audio files currently in the folder."""
        if not self.folder.is_dir():
            return []
        now = time.time()
        found = []
        for p in self.folder.iterdir():
            if not p.is_file() or p.suffix.lower() != f".{self.extension}":
                continue
            try:
                if now - p.stat().st_mtime < self.settle_seconds:
                    continue
            except OSError:
                continue
            found.append(p)
        return found

    def refresh(self) -> list[Path]:
        """Re-read the folder. Returns the files that appeared since the last refresh."""
        current = set(self.scan())
        new = sorted(current - self._known)
        gone = self._known - current
        self._known = current

        if gone:
            self._queue = deque(p for p in self._queue if p in current)
        if self._initialised and new:
            random.shuffle(new)
            self._queue = deque(new + list(self._queue))   # new songs go first
        self._initialised = True
        return new

    def next_track(self) -> Path | None:
        """Pick the next song to put on air (None if the folder is empty)."""
        self.refresh()
        if not self._known:
            return None
        if not self._queue:
            self._refill()
        path = self._queue.popleft()
        self._last = path
        return path

    def _refill(self) -> None:
        tracks = list(self._known)
        random.shuffle(tracks)
        # don't open a new cycle with the song that just played
        if len(tracks) > 1 and tracks[0] == self._last:
            tracks[0], tracks[-1] = tracks[-1], tracks[0]
        self._queue = deque(tracks)
