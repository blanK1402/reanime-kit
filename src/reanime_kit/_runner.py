"""Downloads one reanime episode and reports its progress as JSON lines.

The caller runs it in a process of its own, one episode at a time, with
``python -I -X utf8 -m reanime_kit._runner '<job as JSON>'`` (see ``download.EpisodeDownload``): a pause
freezes the process and a cancel stops it. It imports only the standard library and reanimdl.

reanimdl is used for what is hard to redo: finding the stream (the FlixCloud player, its WASM
helper and the encrypted playlists), undoing the segments' image wrapper and AES, and muxing
the MKV. The download itself is done here, because reanimdl keeps a whole episode in memory and
starts it again from zero when one segment fails. Here:

- Each segment is written to the job's ``parts`` folder as soon as it arrives (through a
  temporary name, so a cut never leaves half a file), and a later run only asks for the missing
  ones. The parts are checked against a manifest, so a run never mixes two different streams.
- A segment that fails is asked for again with exponential backoff and jitter; one that still
  fails waits for the next pass. Passes go on while they make progress, and a run of passes
  without any progress (the connection is down) waits longer each time before giving up.
- Concurrency adapts: it starts at ``threads``, halves when requests time out or the
  connection drops, and climbs back one at a time after a run of successes.
- Links that expire (HTTP 401/403/404/410, which also happens after a long pause) end the pass
  early, and the stream is resolved again for fresh links before the next one.
- The MKV is muxed from the files on disk, not from memory, into the parts folder, and only
  moved to ``output`` once it is complete.

Each line on stdout is one JSON object:

- ``{"event": "stage", "stage": "resolving" | "download" | "compile"}``
- ``{"event": "progress", "done", "total", "bytes", "bytes_total", "speed", "eta"}``: segments
  done and in all, bytes on disk, the estimated size of the episode, bytes per second, seconds left
- ``{"event": "compile", "percent"}``
- ``{"event": "note", "message"}``: something the user should know, the download goes on
- ``{"event": "done", "path", "size"}``
- ``{"event": "error", "message"}``, then exit code 1
"""

import asyncio
import io
import json
import random
import shutil
import sys
import threading
import time
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Tries of one request within a pass, with backoff between them.
ATTEMPTS = 5
#: Backoff: BACKOFF_BASE_S * 2^n seconds, at most BACKOFF_MAX_S, plus up to 50% jitter.
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 20.0
#: Passes in a row without a single new segment before the episode fails, and the wait before
#: each of them: about ten minutes without connection are tolerated.
IDLE_WAITS_S = (10, 20, 40, 60, 90, 120, 120, 120)
#: The fewest requests at the same time when the connection is in trouble.
MIN_THREADS = 2
#: Concurrency is cut at most once in this many seconds, so one bad moment does not take it to
#: the floor.
CUT_EVERY_S = 5.0
#: A segment request that receives nothing for this long is given up and tried again. reanime's
#: API is slower, so its requests get API_READ_TIMEOUT_S.
READ_TIMEOUT_S = 30
API_READ_TIMEOUT_S = 90
CONNECT_TIMEOUT_S = 15
#: HTTP answers that need fresh links instead of a retry in place.
EXPIRED_STATUS = {401, 403, 404, 410}
#: Free space kept on the drive beyond what the MKV needs.
SPARE_BYTES = 200 * 1024 * 1024
#: How often progress is written while segments arrive.
REPORT_EVERY_S = 0.5
#: The speed is the average over this many seconds, so it does not jump with each segment.
SPEED_WINDOW_S = 10.0
MANIFEST = "manifest.json"
#: Changes when the layout of the parts folder changes, so old parts are not misread.
LAYOUT = 1

_print_lock = threading.Lock()


def emit(**data: object) -> None:
    with _print_lock:
        print(json.dumps(data), flush=True)


class Failed(Exception):
    """The episode cannot be downloaded now. The message is shown to the user."""


class Expired(Exception):
    """The CDN refused a link: the stream must be resolved again."""


class Retryable(Exception):
    """A request failed in a way that may work on another try."""

    def __init__(self, message: str, network: bool = False) -> None:
        super().__init__(message)
        #: A timeout or a dropped connection: a sign that there are too many requests at once.
        self.network = network


# ---------------------------------------------------------------- files


def write_atomic(path: Path, data: bytes) -> None:
    """Writes through a temporary name, so a stopped run never leaves half a file."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def present(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def size_of(path: Path) -> int:
    return path.stat().st_size


# ---------------------------------------------------------------- concurrency


class Limiter:
    """How many requests run at once: cut in half on network trouble, raised by one after as many
    successes in a row as the current limit."""

    def __init__(self, maximum: int) -> None:
        self.maximum = max(1, maximum)
        self.floor = min(MIN_THREADS, self.maximum)
        self.limit = self.maximum
        self.active = 0
        self.streak = 0
        self.last_cut = 0.0
        self.cond = asyncio.Condition()

    async def __aenter__(self) -> None:
        async with self.cond:
            await self.cond.wait_for(lambda: self.active < self.limit)
            self.active += 1

    async def __aexit__(self, *_: object) -> None:
        async with self.cond:
            self.active -= 1
            self.cond.notify_all()

    def success(self) -> None:
        self.streak += 1
        if self.limit < self.maximum and self.streak >= self.limit:
            self.limit += 1
            self.streak = 0
            asyncio.get_running_loop().create_task(self._wake())

    def trouble(self) -> None:
        self.streak = 0
        now = time.monotonic()
        if self.limit > self.floor and now - self.last_cut >= CUT_EVERY_S:
            self.limit = max(self.floor, self.limit // 2)
            self.last_cut = now

    async def _wake(self) -> None:
        async with self.cond:
            self.cond.notify_all()


class Throttle:
    """Keeps the whole download under a speed: each segment, once received, waits until the bytes
    before it would have been sent at that speed. The segments share it, so more threads do not
    make the download faster than the limit.

    The limit can change while the episode downloads: the app writes it to ``control``, a JSON file
    with ``speed_limit`` in bytes a second (0 is no limit), which is read again every second."""

    #: Seconds between two reads of the control file, and the longest a segment sleeps without looking at it.
    CHECK_EVERY_S = 1.0

    def __init__(self, bytes_per_second: int, control: Path | None = None) -> None:
        self.rate = max(0, bytes_per_second)
        self.control = control
        self.checked = 0.0
        self.free_at = 0.0

    def refresh(self) -> None:
        if self.control is None:
            return
        now = time.monotonic()
        if now - self.checked < self.CHECK_EVERY_S:
            return
        self.checked = now
        try:
            value = json.loads(self.control.read_text(encoding="utf-8")).get("speed_limit")
        except (OSError, ValueError, AttributeError):
            return
        if isinstance(value, int) and value >= 0:
            self.rate = value

    async def take(self, size: int) -> None:
        self.refresh()
        if self.rate <= 0:
            return
        now = time.monotonic()
        # A slot booked under an older, slower limit is not kept longer than this limit asks.
        start = max(now, min(self.free_at, now + size / self.rate))
        self.free_at = start + size / self.rate
        # Sleeps in short turns, so a new limit (or none) is seen before a long wait ends.
        while (left := start - time.monotonic()) > 0:
            await asyncio.sleep(min(left, self.CHECK_EVERY_S))
            self.refresh()
            if self.rate <= 0:
                return


#: The speed limit of the running job. A runner process does one episode.
THROTTLE: Throttle | None = None


def backoff(attempt: int) -> float:
    delay = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2**attempt)
    return delay * (1 + random.random() / 2)


# ---------------------------------------------------------------- progress


class Progress:
    """Segments and bytes on disk."""

    def __init__(self, done: int, total: int, size: int) -> None:
        self.done = done
        self.total = total
        self.size = size
        self.samples: deque[tuple[float, int]] = deque()
        self.last_report = 0.0

    def add(self, size: int) -> None:
        self.done += 1
        self.size += size
        self.report()

    def report(self, force: bool = False) -> None:
        """Writes the progress, at most every REPORT_EVERY_S unless forced."""
        now = time.monotonic()
        self.samples.append((now, self.size))
        while len(self.samples) > 2 and now - self.samples[0][0] > SPEED_WINDOW_S:
            self.samples.popleft()
        if not force and now - self.last_report < REPORT_EVERY_S:
            return
        self.last_report = now
        first_time, first_size = self.samples[0]
        elapsed = now - first_time
        speed = (self.size - first_size) / elapsed if elapsed >= 1 else None
        # Video and audio segments alternate, so the ones done tell the size of the whole episode.
        size_total = round(self.size / self.done * self.total) if self.done else None
        eta = None
        if speed and size_total:
            eta = max(0, round((size_total - self.size) / speed))
        emit(
            event="progress",
            done=self.done,
            total=self.total,
            bytes=self.size,
            bytes_total=size_total,
            speed=round(speed) if speed else None,
            eta=eta,
        )

    def stalled(self) -> None:
        """No bytes are arriving: the speed shown must not stay at its last value."""
        self.samples.clear()
        self.report(force=True)


# ---------------------------------------------------------------- the stream


@dataclass
class Track:
    """The video or one audio track: its segments, by position, and where they are saved."""

    key: str
    label: str
    language: str
    folder: Path
    playlist: Any
    files: list[Path] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.playlist.segments)

    @property
    def init_file(self) -> Path:
        return self.folder / "init.bin"


@dataclass
class Resolved:
    stream: Any
    tracks: list[Track]
    #: Which server the stream came from. Two servers may encode the episode differently, so
    #: their segments are never mixed.
    server: str
    note: str | None = None


def servers_for(servers: Any, audio: str) -> list:
    if audio == "eng":
        # A dub server, else a sub server whose stream also carries the English track.
        return servers.dub + servers.sub
    if audio == "dual":
        return servers.sub + servers.dub
    # Never a dub server: its only audio would be the English one.
    return servers.sub


def server_key(server: Any) -> str:
    return f"{server.data_type}/{server.name}"


async def resolve(
    session: Any, api: Any, job: dict, parts: Path, prefer: str | None = None
) -> Resolved:
    """Finds the stream of the episode and reads its playlists. The server `prefer` (the one the
    saved segments came from) is tried first; a server that fails is skipped for the next one.
    Servers differ in what they offer (on 2026-12-17 HD-1 had 1080p only, HD-2 also 480p): a
    stream whose video is taller than the quality asked for is kept aside while the next servers
    are tried, and used only when none has that quality or lower."""
    from reanimdl.flixcloud import resolve_stream
    from reanimdl.hls import load_playlist, select_audio, select_video

    number = int(job["number"])
    audio = job["audio"]
    candidates = servers_for(await api.servers(job["anime_id"], number), audio)
    candidates.sort(key=lambda server: server_key(server) != prefer)
    if not candidates:
        raise Failed(f"Episode {number} has no playable stream")

    asked = quality_height(job["quality"])
    taller: Resolved | None = None
    errors: list[str] = []
    for server in candidates:
        try:
            stream = await resolve_stream(session, server.url)
            video = select_video(stream, asked)
            too_tall = bool(video.height and video.height > asked)
            if too_tall and taller is not None:
                continue
            audios = select_audio(
                stream,
                preferred="dub" if audio == "eng" else "sub",
                dual=audio == "dual",
                group_id=video.group_id,
            )
            video_playlist = await load_playlist(session, stream, video.url)
            audio_playlists = [await load_playlist(session, stream, c.url) for c in audios]
        except Exception as exc:  # the next server may work
            errors.append(f"{server.name}: {exc}")
            continue

        if audio == "eng" and audios and not any(is_english(c.language, c.name) for c in audios):
            errors.append(f"{server.name}: no English audio")
            continue
        note = None
        if audio == "dual" and len(audios) < 2:
            note = "Only one audio track was available"

        tracks = [Track("video", video.label, "", parts / "video", video_playlist)]
        for index, (choice, playlist) in enumerate(zip(audios, audio_playlists, strict=True)):
            tracks.append(
                Track(
                    f"audio{index}",
                    choice.label,
                    choice.language,
                    parts / f"audio{index}",
                    playlist,
                )
            )
        for track in tracks:
            track.files = [track.folder / f"{s.index:05d}.seg" for s in track.playlist.segments]
        if not tracks[0].count:
            errors.append(f"{server.name}: the playlist has no segments")
            continue
        resolved = Resolved(stream, tracks, server_key(server), note)
        if too_tall:
            taller = resolved
            continue
        return resolved

    if taller is not None:
        taller.note = taller.note or f"No server had {asked}p or lower: {taller.tracks[0].label}"
        return taller

    if audio == "eng" and errors and all(error.endswith("no English audio") for error in errors):
        raise Failed(f"Episode {number} has no English audio")
    # Most often reanime or FlixCloud did not answer: worth trying again.
    raise Retryable("The stream could not be found: " + "; ".join(errors)[:250])


def quality_height(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 100_000


def is_english(language: str, name: str) -> bool:
    text = f"{language} {name}".lower()
    return any(word in text for word in ("eng", "english", "dub"))


def manifest_of(resolved: Resolved) -> dict:
    return {
        "layout": LAYOUT,
        "server": resolved.server,
        "tracks": [
            {"key": t.key, "label": t.label, "language": t.language, "count": t.count}
            for t in resolved.tracks
        ],
    }


def prepare_parts(parts: Path, resolved: Resolved) -> None:
    """Keeps the parts of an earlier run only when they belong to the same stream."""
    path = parts / MANIFEST
    wanted = manifest_of(resolved)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = None
    if saved != wanted and parts.is_dir():
        shutil.rmtree(parts, ignore_errors=True)
    parts.mkdir(parents=True, exist_ok=True)
    for track in resolved.tracks:
        track.folder.mkdir(parents=True, exist_ok=True)
        # Left by a run that was stopped while writing.
        for leftover in track.folder.glob("*.tmp"):
            leftover.unlink(missing_ok=True)
    write_atomic(path, json.dumps(wanted).encode("utf-8"))


def same_tracks(old: Resolved, new: Resolved) -> bool:
    return manifest_of(old) == manifest_of(new)


# ---------------------------------------------------------------- requests


async def fetch(session: Any, url: str) -> bytes:
    """One request. Raises Expired or Retryable."""
    import aiohttp
    from reanimdl.flixcloud import MEDIA_HEADERS

    segment_timeout = aiohttp.ClientTimeout(
        total=None, sock_connect=CONNECT_TIMEOUT_S, sock_read=READ_TIMEOUT_S
    )
    try:
        async with session.get(url, headers=MEDIA_HEADERS, timeout=segment_timeout) as response:
            if response.status in EXPIRED_STATUS:
                raise Expired(f"HTTP {response.status}")
            if not response.ok:
                raise Retryable(f"HTTP {response.status}")
            data = await response.read()
            expected = response.headers.get("content-length")
            if (
                not response.headers.get("content-encoding")
                and expected
                and expected.isdigit()
                and int(expected) != len(data)
            ):
                raise Retryable("incomplete answer", network=True)
            if not data:
                raise Retryable("empty answer")
            if THROTTLE is not None:
                await THROTTLE.take(len(data))
            return data
    except (Expired, Retryable):
        raise
    except TimeoutError:
        raise Retryable("no data for too long", network=True) from None
    except aiohttp.ClientConnectorError as exc:
        raise Retryable(f"cannot connect to {exc.host}", network=True) from None
    except (aiohttp.ClientError, OSError) as exc:
        raise Retryable(f"{type(exc).__name__}: {exc}"[:160], network=True) from None


async def fetch_with_retries(session: Any, url: str, limiter: Limiter) -> bytes:
    """A request tried ATTEMPTS times with backoff. Expired is raised at once."""
    last = "unknown error"
    for attempt in range(ATTEMPTS):
        try:
            async with limiter:
                data = await fetch(session, url)
            limiter.success()
            return data
        except Retryable as exc:
            last = str(exc)
            if exc.network:
                limiter.trouble()
        if attempt + 1 < ATTEMPTS:
            await asyncio.sleep(backoff(attempt))
    raise Retryable(last)


class Keys:
    """The AES keys of a stream, each asked for once however many segments need it."""

    def __init__(self, session: Any, limiter: Limiter) -> None:
        self.session = session
        self.limiter = limiter
        self.values: dict[str, bytes] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    async def get(self, url: str) -> bytes:
        if url in self.values:
            return self.values[url]
        lock = self.locks.setdefault(url, asyncio.Lock())
        async with lock:
            if url not in self.values:
                key = await fetch_with_retries(self.session, url, self.limiter)
                if len(key) != 16:
                    raise Expired(f"the CDN sent a key of {len(key)} bytes")
                self.values[url] = key
        return self.values[url]


def decode(segment: Any, data: bytes, key: bytes | None) -> bytes:
    """Undoes the image wrapper and the AES of a segment, as reanimdl does."""
    from Crypto.Cipher import AES
    from reanimdl.hls import _decrypt_segment, _default_iv, decode_wrapped_segment

    data = decode_wrapped_segment(segment.url, data)
    if key is not None:
        if len(data) % AES.block_size:
            raise Retryable("encrypted segment with a bad length")
        data = _decrypt_segment(data, key, segment.iv or _default_iv(0, segment.index))
    return data


# ---------------------------------------------------------------- download


@dataclass
class Pass:
    failed: int = 0
    expired: bool = False
    last_error: str | None = None


async def download_init(session: Any, track: Track, limiter: Limiter) -> None:
    from reanimdl.hls import decode_wrapped_segment

    url = track.playlist.init_url
    if not url or present(track.init_file):
        return
    data = await fetch_with_retries(session, url, limiter)
    await asyncio.to_thread(write_atomic, track.init_file, decode_wrapped_segment(url, data))


async def download_pass(
    session: Any, resolved: Resolved, limiter: Limiter, progress: Progress
) -> Pass:
    """One round over the segments still missing. A segment that fails is left for the next pass;
    an expired link ends the pass early, since every later request would be refused too."""
    result = Pass()
    keys = Keys(session, limiter)
    stop = asyncio.Event()

    for track in resolved.tracks:
        try:
            await download_init(session, track, limiter)
        except Expired as exc:
            return Pass(expired=True, last_error=f"the link was refused ({exc})")
        except Retryable as exc:
            return Pass(failed=1, last_error=str(exc))

    async def one(track: Track, index: int) -> None:
        segment = track.playlist.segments[index]
        try:
            key = await keys.get(segment.key_url) if segment.key_url else None
            data = await fetch_with_retries(session, segment.url, limiter)
            data = await asyncio.to_thread(decode, segment, data, key)
            await asyncio.to_thread(write_atomic, track.files[index], data)
        except Expired as exc:
            result.expired = True
            result.last_error = f"the link was refused ({exc})"
            stop.set()
            return
        except Retryable as exc:
            result.failed += 1
            result.last_error = str(exc)
            return
        progress.add(len(data))

    # Video and audio alternate, so every track moves forward together.
    queue: asyncio.Queue[tuple[Track, int]] = asyncio.Queue()
    for index in range(max(track.count for track in resolved.tracks)):
        for track in resolved.tracks:
            if index < track.count and not present(track.files[index]):
                queue.put_nowait((track, index))

    async def worker() -> None:
        # One worker per request slot, not one task per segment: a pass over a thousand
        # segments does not keep a thousand tasks waiting.
        while not stop.is_set():
            try:
                track, index = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            await one(track, index)

    await asyncio.gather(*(worker() for _ in range(limiter.maximum)))
    return result


def missing(resolved: Resolved) -> int:
    count = sum(1 for track in resolved.tracks for path in track.files if not present(path))
    inits = sum(1 for t in resolved.tracks if t.playlist.init_url and not present(t.init_file))
    return count + inits


async def download_all(
    session: Any, api: Any, job: dict, parts: Path, resolved: Resolved
) -> Resolved:
    """Passes over the missing segments until none is left. Between passes the stream is
    resolved again, for fresh links; while no pass makes progress, the waits grow."""
    limiter = Limiter(int(job.get("threads") or 8))
    total = sum(track.count for track in resolved.tracks)
    saved = [p for track in resolved.tracks for p in track.files if present(p)]
    progress = Progress(len(saved), total, sum(size_of(p) for p in saved))
    progress.report(force=True)

    idle = 0
    while missing(resolved):
        before = progress.done
        result = await download_pass(session, resolved, limiter, progress)
        if not missing(resolved):
            break
        progressed = progress.done > before
        if progressed:
            idle = 0
            wait = 2.0
        else:
            if idle >= len(IDLE_WAITS_S):
                reason = f": {result.last_error}" if result.last_error else ""
                left = missing(resolved)
                raise Failed(f"{left} of {total} segments could not be downloaded{reason}")
            wait = IDLE_WAITS_S[idle]
            idle += 1
            progress.stalled()
        await asyncio.sleep(wait)
        # Resolving takes 30 s to over 2 minutes (the player's WASM runs in pure Python), so the
        # links are renewed only when one was refused, or when a whole pass got nothing with them.
        if progressed and not result.expired:
            continue
        try:
            fresh = await resolve(session, api, job, parts, prefer=resolved.server)
        except Exception:
            continue  # offline: the next pass tries the old links, then this is tried again
        if same_tracks(resolved, fresh):
            resolved = fresh
    progress.report(force=True)
    return resolved


# ---------------------------------------------------------------- subtitles and fonts


async def download_assets(
    session: Any, resolved: Resolved, parts: Path, skip_expired: bool
) -> tuple[list, list]:
    """Subtitles (needed: a network error fails the episode, to be carried on later) and fonts
    (optional). A refused subtitle link raises Expired, so the caller can resolve the stream
    again; with `skip_expired` (fresh links already) it is skipped with a note."""
    limiter = Limiter(4)
    folder = parts / "assets"
    folder.mkdir(parents=True, exist_ok=True)

    async def get(url: str, path: Path) -> bytes:
        if present(path):
            return path.read_bytes()
        data = await fetch_with_retries(session, url, limiter)
        await asyncio.to_thread(write_atomic, path, data)
        return data

    return await download_subtitles(resolved, folder, get, skip_expired), await download_fonts(resolved, folder, get)


async def download_subtitles(resolved: Resolved, folder: Path, get: Any, skip_expired: bool) -> list:
    from reanimdl.mux import MediaSource, SubtitleTrack
    from reanimdl.utils import language_code

    subtitles = []
    for index, subtitle in enumerate(resolved.stream.subtitles):
        try:
            data = await get(subtitle.url, folder / f"sub{index:02d}")
        except Expired:
            if not skip_expired:
                raise
            language = subtitle.language or "unknown"
            emit(event="note", message=f"The {language} subtitles were not available")
            continue
        except Retryable as exc:
            raise Failed(f"The subtitles could not be downloaded: {exc}") from None
        subtitles.append(
            SubtitleTrack(
                source=MediaSource.from_bytes(data, format=subtitle_format(subtitle.format)),
                language=language_code(subtitle.language),
                title=subtitle.language or f"Subtitle {index + 1}",
                default=subtitle.default,
            )
        )
    return subtitles


async def download_fonts(resolved: Resolved, folder: Path, get: Any) -> list:
    from reanimdl.mux import Attachment, font_mimetype

    attachments = []
    for index, url in enumerate(resolved.stream.fonts[:30]):
        suffix = Path(url.split("?", 1)[0]).suffix.lower()
        if suffix not in {".ttf", ".otf", ".woff", ".woff2"}:
            suffix = ".ttf"
        name = f"{index:02d}{suffix}"
        try:
            data = await get(url, folder / f"font{name}")
        except (Expired, Retryable):
            continue  # the subtitles still show, in another font
        attachments.append(Attachment(name=name, mimetype=font_mimetype(name), data=data))
    return attachments


def subtitle_format(value: str) -> str:
    name = (value or "").lower()
    if name in {"ass", "ssa"}:
        return "ass"
    if name == "vtt":
        return "webvtt"
    return "srt"


# ---------------------------------------------------------------- mux


class FilesReader(io.RawIOBase):
    """A read-only, seekable view over files on disk, one after another, so the muxer reads the
    segments without loading the episode into memory."""

    def __init__(self, paths: list[Path]) -> None:
        super().__init__()
        self.paths = [p for p in paths if present(p)]
        self.starts: list[int] = []
        total = 0
        for path in self.paths:
            self.starts.append(total)
            total += size_of(path)
        self.size = total
        self.position = 0
        self.open_index = -1
        self.handle: Any = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}[whence]
        self.position = max(0, base + offset)
        return self.position

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        written = 0
        while written < len(view) and self.position < self.size:
            index = bisect_right(self.starts, self.position) - 1
            if index != self.open_index:
                if self.handle:
                    self.handle.close()
                self.handle = self.paths[index].open("rb")  # kept open between reads
                self.open_index = index
            self.handle.seek(self.position - self.starts[index])
            count = self.handle.readinto(view[written:])
            if not count:
                break
            written += count
            self.position += count
        return written

    def close(self) -> None:
        if self.handle:
            self.handle.close()
            self.handle = None
        super().close()


@dataclass(frozen=True)
class FileSource:
    """Stands in for reanimdl's in-memory MediaSource: the muxer only calls `open()` and reads
    `format`."""

    paths: tuple[Path, ...]
    readers: list = field(default_factory=list, compare=False, hash=False)
    format: str | None = None

    def open(self) -> FilesReader:
        reader = FilesReader(list(self.paths))
        self.readers.append(reader)
        return reader


def source_of(track: Track) -> FileSource:
    paths = ([track.init_file] if track.playlist.init_url else []) + track.files
    return FileSource(tuple(paths))


def check_space(folder: Path, needed: int) -> None:
    free = shutil.disk_usage(folder).free
    if free < needed + SPARE_BYTES:
        raise Failed(
            f"Not enough free space on the drive of {folder}: "
            f"{(needed + SPARE_BYTES) // 2**20} MB needed, {free // 2**20} MB free"
        )


def mux(job: dict, resolved: Resolved, subtitles: list, attachments: list, target: Path) -> None:
    from reanimdl.mux import AudioTrack, Chapter, mux_to_matroska
    from reanimdl.utils import language_code

    video_source = source_of(resolved.tracks[0])
    audios = [
        AudioTrack(
            # A FileSource does what the muxer asks of a MediaSource.
            source=source_of(track),  # pyright: ignore[reportArgumentType]
            language=language_code(track.language or track.label),
            title=track.label,
            default=position == 0,
        )
        for position, track in enumerate(resolved.tracks[1:])
    ]
    chapters = [Chapter(start=c.start, end=c.end, title=c.title) for c in resolved.stream.chapters]
    number = int(job["number"])
    title = str(job.get("title") or "")
    done = threading.Event()

    def report() -> None:
        # The muxer reads the video in order, so how far its reader is tells how far the mux is.
        while not done.wait(1.0):
            readers = video_source.readers
            if readers and readers[0].size:
                percent = round(100 * readers[0].position / readers[0].size, 1)
                emit(event="compile", percent=min(percent, 100.0))

    reporter = threading.Thread(target=report, daemon=True)
    reporter.start()
    try:
        mux_to_matroska(
            target,
            video=video_source,  # pyright: ignore[reportArgumentType]
            audios=audios,
            subtitles=subtitles,
            attachments=attachments,
            chapters=chapters,
            metadata={
                "title": f"{title} - Episode {number:02d}",
                "show": title,
                "episode_sort": str(number),
            },
        )
    finally:
        done.set()
        reporter.join(timeout=2)


# ---------------------------------------------------------------- run


def saved_server(parts: Path) -> str | None:
    """The server the segments of an earlier run came from."""
    try:
        server = json.loads((parts / MANIFEST).read_text(encoding="utf-8")).get("server")
    except (OSError, ValueError, AttributeError):
        return None
    return server if isinstance(server, str) else None


async def find_stream(session: Any, api: Any, job: dict, parts: Path) -> Resolved:
    """Resolves the stream, trying again with backoff while reanime or FlixCloud do not answer.
    The server of the segments already saved goes first, so they are not lost."""
    last = "no answer"
    prefer = saved_server(parts)
    for attempt in range(ATTEMPTS):
        try:
            return await resolve(session, api, job, parts, prefer=prefer)
        except Failed:
            raise
        except Retryable as exc:
            last = str(exc)
        except Exception as exc:  # reanime or FlixCloud did not answer: try again
            last = f"{type(exc).__name__}: {exc}"
        if attempt + 1 < ATTEMPTS:
            await asyncio.sleep(backoff(attempt + 1))
    prefix = "The stream could not be found"
    raise Failed((last if last.startswith(prefix) else f"{prefix}: {last}")[:300])


async def download(job: dict, parts: Path) -> tuple[Resolved, list, list]:
    import aiohttp
    from reanimdl.api import REANIME_BASE, ReAnimeClient
    from reanimdl.utils import DEFAULT_UA

    global THROTTLE
    threads = max(1, int(job.get("threads") or 8))
    control = job.get("limits_file")
    THROTTLE = Throttle(int(job.get("speed_limit") or 0), Path(control) if control else None)
    timeout = aiohttp.ClientTimeout(
        total=None,
        connect=CONNECT_TIMEOUT_S,
        sock_connect=CONNECT_TIMEOUT_S,
        sock_read=API_READ_TIMEOUT_S,
    )
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    async with aiohttp.ClientSession(
        headers=headers,
        timeout=timeout,
        connector=aiohttp.TCPConnector(limit=threads + 4, ttl_dns_cache=300),
        proxy=job.get("proxy") or None,
    ) as session:
        api = ReAnimeClient(session, job.get("base_url") or REANIME_BASE)

        emit(event="stage", stage="resolving")
        resolved = await find_stream(session, api, job, parts)
        if resolved.note:
            emit(event="note", message=resolved.note)
        prepare_parts(parts, resolved)

        emit(event="stage", stage="download")
        resolved = await download_all(session, api, job, parts, resolved)
        try:
            subtitles, attachments = await download_assets(session, resolved, parts, False)
        except Expired:
            # The links expired over a long download: fresh ones for the subtitles.
            fresh = await find_stream(session, api, job, parts)
            subtitles, attachments = await download_assets(session, fresh, parts, True)
    return resolved, subtitles, attachments


def same_drive(first: Path, second: Path) -> bool:
    return first.resolve().drive.lower() == second.resolve().drive.lower()


def run(job: dict) -> None:
    output = Path(job["output"])
    parts = Path(job["parts"])
    if present(output):
        emit(event="done", path=str(output), size=size_of(output))
        return

    resolved, subtitles, attachments = asyncio.run(download(job, parts))

    emit(event="stage", stage="compile")
    files = [p for track in resolved.tracks for p in track.files if present(p)]
    check_space(parts, sum(size_of(p) for p in files))
    target = parts / "episode.mkv"
    target.unlink(missing_ok=True)
    try:
        mux(job, resolved, subtitles, attachments, target)
    except Exception as exc:
        raise Failed(f"The episode could not be muxed: {exc}"[:300]) from None
    if not present(target):
        raise Failed("The episode could not be muxed")

    output.parent.mkdir(parents=True, exist_ok=True)
    if not same_drive(output.parent, target):
        check_space(output.parent, size_of(target))
    shutil.move(target, output)
    shutil.rmtree(parts, ignore_errors=True)
    emit(event="done", path=str(output), size=size_of(output))


def main() -> None:
    try:
        run(json.loads(sys.argv[1]))
    except Failed as exc:
        emit(event="error", message=str(exc)[:300])
        sys.exit(1)
    except Exception as exc:  # the service shows the message to the user
        emit(event="error", message=f"{type(exc).__name__}: {exc}"[:300])
        sys.exit(1)


if __name__ == "__main__":
    main()
