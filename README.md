# reanime-kit

A typed wrapper of [`reanimdl`](https://pypi.org/project/reanimdl/) for reanime.to, in the way
yt-dlp is used: the package does the work and reports; the queue, the storage and the texts shown
to a user belong to the program that uses it.

## Now

```python
from reanime_kit import ReanimeClient

client = ReanimeClient()               # base_url=... and proxy=... are optional
for anime in client.search("frieren"):
    print(anime.anime_id, anime.title, anime.year)

for episode in client.episodes("sousou-no-frieren-season-2-5pwd4d"):
    print(episode.number, episode.title, episode.aired, episode.dubbed)
```

The calls are synchronous (each runs its own event loop), so they can be used from a thread.
Failures raise `ReanimeError`, which has a `code` (such as `unreachable` or `failed`) and `params`;
the program decides what to tell its user.

## Downloading an episode

```python
from pathlib import Path
from reanime_kit import EpisodeDownload

download = EpisodeDownload(
    "sousou-no-frieren-season-2-5pwd4d", 5,
    output=Path("Frieren - Episode 05.mkv"),   # the final MKV
    parts=Path("parts/frieren-5"),             # where the segments wait; kept between runs
    audio="jpn", quality="best", threads=8, speed_limit=0,
    on_update=lambda progress: print(progress.stage, f"{progress.percent:.0f} %"),
)
result = download.run()            # or start() and, from another thread, wait()
print(result.ok, result.cancelled, result.error)
```

Each episode runs in a process of its own (`python -I -X utf8 -m reanime_kit._runner`):

- `pause()` freezes it and the processes it started; `resume()` thaws them. A `pause()` before
  `start()` starts it frozen.
- `cancel()` kills the tree, even while frozen. The segments already saved stay in `parts`, so the
  next run asks only for the missing ones.
- `write_speed_limit(limits_file, bytes_per_second)` changes the speed of a running download:
  pass the same `limits_file` to `EpisodeDownload`, which reads it again every second.
- `pid` can be saved to stop, after a restart, a process the last run left behind
  (`reanime_kit.process.is_runner(pid)` and `stop_left_behind(pid)`).

The download keeps each segment on disk as it arrives, retries with backoff, adapts its concurrency
to the connection, renews links that expire, and muxes the MKV from the files (the work that
`reanime-runner` did, which this package replaces).
