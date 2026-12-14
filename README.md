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

## Soon

Downloading one episode (`EpisodeDownload`, with progress hooks and `pause()` / `resume()` /
`cancel()`), replacing `reanime-runner`.
