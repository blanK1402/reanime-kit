"""Downloading one episode into an MKV, in a process of its own.

``EpisodeDownload`` starts that process, follows what it reports and can freeze, resume or stop it.
The queue (which episode goes next, what is saved, what the user is told) is the caller's.

```python
download = EpisodeDownload(
    "sousou-no-frieren-season-2-5pwd4d", 5, output=Path("E05.mkv"), parts=Path("parts/e05"),
    on_update=lambda progress: print(progress.stage, progress.percent),
)
result = download.run()          # or download.start(), then download.wait() from another thread
```

``pause()`` freezes the process and its children, ``resume()`` thaws them and ``cancel()`` kills
the tree; the segments already saved stay in ``parts``, so the next run carries on from them.
"""

import json
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import process as processes
from .errors import ReanimeError

AUDIO_MODES = ("jpn", "eng", "dual")


@dataclass
class Progress:
    """Where an episode is."""

    #: ``resolving`` (finding the stream), ``download`` (segments) or ``compile`` (the MKV).
    stage: str | None = None
    #: Of the current stage, from 0 to 100.
    percent: float = 0.0
    segments_done: int = 0
    segments_total: int = 0
    bytes_done: int = 0
    #: Estimated from the segments done; None until the first one arrives.
    bytes_total: int | None = None
    #: Bytes per second, averaged over the last seconds.
    speed: int | None = None
    #: Seconds left.
    eta: int | None = None
    #: Something to know about a download that went on, such as a missing audio track.
    note: str | None = None


@dataclass(frozen=True)
class DownloadResult:
    """How a download ended."""

    ok: bool
    #: Stopped by ``cancel()``.
    cancelled: bool
    returncode: int | None
    #: Why it failed (the last thing the process said); None when it did not.
    error: str | None = None


def write_speed_limit(limits_file: Path, bytes_per_second: int) -> None:
    """Writes the speed limit the running download reads again every second (0: no limit)."""
    limits_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = limits_file.with_name(limits_file.name + ".tmp")
    temporary.write_text(json.dumps({"speed_limit": bytes_per_second}), encoding="utf-8")
    temporary.replace(limits_file)


class EpisodeDownload:
    """One episode, downloaded by a process of its own. ``output`` is the final ``.mkv`` and
    ``parts`` the folder where its segments wait; ``speed_limit`` is in bytes a second (0: none)
    and, with ``limits_file``, can be changed while it runs (see ``write_speed_limit``).
    ``on_update`` is called, from a thread of the package, with a copy of the progress each time
    the process reports."""

    def __init__(
        self,
        anime_id: str,
        number: int,
        *,
        output: Path,
        parts: Path,
        title: str = "",
        audio: str = "jpn",
        quality: str = "best",
        threads: int = 8,
        speed_limit: int = 0,
        limits_file: Path | None = None,
        base_url: str | None = None,
        proxy: str | None = None,
        python: Path | str | None = None,
        on_update: Callable[[Progress], None] | None = None,
    ) -> None:
        if audio not in AUDIO_MODES:
            raise ReanimeError("audio_invalid")
        self.anime_id = anime_id
        self.number = number
        self.progress = Progress()
        self._job: dict[str, Any] = {
            "anime_id": anime_id,
            "title": title,
            "number": number,
            "quality": quality,
            "audio": audio,
            "output": str(output),
            "parts": str(parts),
            "threads": threads,
            "speed_limit": speed_limit,
            "limits_file": str(limits_file) if limits_file else None,
            "base_url": base_url,
            "proxy": proxy,
        }
        self._python = str(python) if python else sys.executable
        self._on_update = on_update
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._paused = False
        self._cancelled = False
        self._tail: deque[str] = deque(maxlen=20)
        self._errors: list[str] = []

    # ---------------------------------------------------------------- state

    @property
    def pid(self) -> int | None:
        """The process id while it runs, to remember it across a restart (see ``is_runner``)."""
        process = self._process
        return process.pid if process is not None else None

    @property
    def is_paused(self) -> bool:
        return self._paused

    # ---------------------------------------------------------------- run

    def command(self) -> list[str]:
        # -I ignores PYTHONPATH and the current folder; -X utf8 makes its output UTF-8 on Windows too.
        return [
            self._python,
            "-I",
            "-X",
            "utf8",
            "-m",
            processes.RUNNER_MODULE,
            json.dumps(self._job),
        ]

    def start(self) -> None:
        """Starts the process. A ``pause()`` made before this freezes it as soon as it exists."""
        with self._lock:
            if self._process is not None:
                raise ReanimeError("already_started")
            if self._cancelled:
                return
            process = subprocess.Popen(
                self.command(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT
            )
            self._process = process
            if self._paused:
                processes.suspend(process.pid)
        self._reader = threading.Thread(target=self._read, args=(process,), daemon=True)
        self._reader.start()

    def wait(self) -> DownloadResult:
        """Waits for the process to end. Call it from the thread that runs the episode."""
        process = self._process
        if process is None:
            return DownloadResult(ok=False, cancelled=self._cancelled, returncode=None)
        process.wait()
        if self._reader is not None:
            self._reader.join(timeout=10)
        if self._cancelled:
            return DownloadResult(ok=False, cancelled=True, returncode=process.returncode)
        if process.returncode == 0:
            return DownloadResult(ok=True, cancelled=False, returncode=0)
        error = (self._errors or list(self._tail) or ["The download failed"])[-1]
        return DownloadResult(
            ok=False, cancelled=False, returncode=process.returncode, error=error[:300]
        )

    def run(self) -> DownloadResult:
        """``start()`` and ``wait()``."""
        self.start()
        return self.wait()

    # ---------------------------------------------------------------- control

    def pause(self) -> None:
        """Freezes the download. Before ``start()``, it starts frozen."""
        with self._lock:
            self._paused = True
            if self._process is not None:
                processes.suspend(self._process.pid)

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            if self._process is not None:
                processes.suspend(self._process.pid, resume=True)

    def cancel(self) -> None:
        """Stops the download, even while frozen. The saved segments stay."""
        with self._lock:
            self._cancelled = True
            if self._process is not None:
                processes.stop(self._process)

    # ---------------------------------------------------------------- what the process says

    def _read(self, process: subprocess.Popen[bytes]) -> None:
        """Reads the JSON lines the process writes, and keeps any other text for an error."""
        stream = process.stdout
        if stream is None:
            return
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                self._tail.append(line)
                continue
            if isinstance(event, dict):
                self._apply(event)

    def _apply(self, event: dict[str, Any]) -> None:
        progress = self.progress
        kind = event.get("event")
        if kind == "stage":
            progress.stage = str(event.get("stage") or "") or None
            if progress.stage == "compile":
                progress.percent = 0.0
                progress.speed = None
                progress.eta = None
        elif kind == "progress":
            progress.segments_done = int(event.get("done") or 0)
            progress.segments_total = int(event.get("total") or 0)
            progress.bytes_done = int(event.get("bytes") or 0)
            progress.bytes_total = event.get("bytes_total")
            progress.speed = event.get("speed")
            progress.eta = event.get("eta")
            if progress.segments_total:
                progress.percent = 100.0 * progress.segments_done / progress.segments_total
        elif kind == "compile":
            progress.percent = float(event.get("percent") or 0.0)
        elif kind == "note":
            progress.note = str(event.get("message") or "")[:300] or None
        elif kind == "error":
            self._errors.append(str(event.get("message") or ""))
            return
        else:
            return
        if self._on_update is not None:
            self._on_update(replace(progress))
