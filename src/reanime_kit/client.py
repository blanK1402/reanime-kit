"""The client of reanime's API: search, a title and its episodes."""

import asyncio
import html
import importlib.util
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from .errors import ReanimeError, ReanimeUnavailable
from .models import Anime, Episode

logger = logging.getLogger(__name__)

#: How an ID of reanime looks. Anything else is refused before it reaches the site.
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MAX_ID_LENGTH = 120
#: Titles a search returns at most.
SEARCH_LIMIT = 40
#: The site is slow: an episode list took 45 s on 2026-11-23.
_TIMEOUT_TOTAL = 180
_TIMEOUT_CONNECT = 15
_TIMEOUT_READ = 90

T = TypeVar("T")


def check_id(anime_id: str) -> str:
    """The ID, or ``ReanimeError("id_invalid")`` when it cannot be one."""
    if not ID_PATTERN.match(anime_id or "") or len(anime_id) > MAX_ID_LENGTH:
        raise ReanimeError("id_invalid")
    return anime_id


class ReanimeClient:
    """Talks to reanime. ``base_url`` replaces the site's address (it redirects to the current
    domain by itself) and ``proxy`` sends the calls through one. Every method is synchronous: it
    runs its own event loop, so call it from a thread, not from a running loop."""

    def __init__(self, base_url: str | None = None, proxy: str | None = None) -> None:
        self.base_url = base_url or None
        self.proxy = proxy or None

    # ---------------------------------------------------------------- calls

    def search(self, query: str, limit: int = SEARCH_LIMIT) -> list[Anime]:
        """The titles reanime finds for ``query``."""
        query = query.strip()
        if not query:
            raise ReanimeError("query_empty")
        data = self._call(lambda api: api.search(query, limit=limit))
        results = data.get("results") if isinstance(data, dict) else None
        found = [_anime(item) for item in results or [] if isinstance(item, dict)]
        return [anime for anime in found if anime.title and ID_PATTERN.match(anime.anime_id)]

    def anime(self, anime_id: str) -> Anime:
        """One title, as its page describes it (its status included)."""
        slug = check_id(anime_id)
        data = self._call(lambda api: api.anime(slug))
        return _anime(data if isinstance(data, dict) else {"anime_id": slug})

    def episodes(self, anime_id: str) -> list[Episode]:
        """The episodes of a title that can be played, in order."""
        slug = check_id(anime_id)
        records = self._call(lambda api: api.episodes(slug))
        seen: set[int] = set()
        episodes: list[Episode] = []
        for record in records:
            number = record.get("episode_number")
            if not isinstance(number, int) or number < 1 or number in seen:
                continue
            if record.get("playable") is False:
                continue
            seen.add(number)
            episodes.append(
                Episode(
                    number=number,
                    title=str(record.get("title") or ""),
                    aired=str(record.get("aired") or "")[:10] or None,
                    filler=bool(record.get("is_filler")),
                    subbed=record.get("subbed") is not False,
                    dubbed=bool(record.get("dubbed")),
                )
            )
        return sorted(episodes, key=lambda episode: episode.number)

    # ---------------------------------------------------------------- internals

    def _call(self, action: Callable[[Any], Awaitable[T]]) -> T:
        """Runs ``action(api)`` with reanimdl's client. Its errors become ``ReanimeError``."""
        if importlib.util.find_spec("reanimdl") is None:
            raise ReanimeUnavailable("reanimdl_missing")
        import aiohttp
        from reanimdl.api import REANIME_BASE, ReAnimeClient
        from reanimdl.utils import DEFAULT_UA, AnimdlError

        async def run() -> T:
            timeout = aiohttp.ClientTimeout(
                total=_TIMEOUT_TOTAL, connect=_TIMEOUT_CONNECT, sock_read=_TIMEOUT_READ
            )
            async with aiohttp.ClientSession(
                headers={"User-Agent": DEFAULT_UA, "Accept": "application/json"},
                timeout=timeout,
                proxy=self.proxy,
            ) as session:
                return await action(ReAnimeClient(session, self.base_url or REANIME_BASE))

        try:
            return asyncio.run(run())
        except AnimdlError as exc:
            raise ReanimeError("failed", message=str(exc)[:300]) from exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.warning("reanime did not answer: %r", exc)
            raise ReanimeUnavailable("unreachable") from exc


# ---------------------------------------------------------------- what reanime sends


def _title(data: dict[str, Any]) -> str:
    titles = data.get("title") or {}
    if isinstance(titles, str):
        return titles
    if isinstance(titles, dict):
        for key in ("english", "user_preferred", "romaji", "native"):
            value = titles.get(key)
            if value:
                return str(value)
    return str(data.get("anime_id") or "")


def _native_title(data: dict[str, Any]) -> str | None:
    titles = data.get("title")
    if isinstance(titles, dict) and titles.get("native"):
        return str(titles["native"])[:300]
    return None


def _number(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _cover(data: dict[str, Any]) -> str | None:
    cover = data.get("cover_image")
    if not isinstance(cover, dict):
        return None
    # `large` is the medium-size picture; a card does not need the biggest one.
    for key in ("large", "medium", "extra_large"):
        value = cover.get(key)
        if isinstance(value, str) and value.startswith("https://"):
            return value
    return None


def _genres(data: dict[str, Any]) -> list[str]:
    genres = data.get("genres")
    if not isinstance(genres, list):
        return []
    return [str(genre)[:64] for genre in genres if isinstance(genre, str) and genre.strip()][:12]


def _description(data: dict[str, Any]) -> str | None:
    """The synopsis as plain text: reanime gives it with HTML line breaks and tags."""
    text = data.get("description")
    if not isinstance(text, str):
        return None
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:4000] or None


def _anime(data: dict[str, Any]) -> Anime:
    return Anime(
        anime_id=str(data.get("anime_id") or ""),
        title=_title(data),
        native_title=_native_title(data),
        year=_number(data.get("season_year")),
        format=data.get("format") or None,
        status=data.get("status") or None,
        episodes=_number(data.get("episodes")) or None,
        subbed=_number(data.get("subbed")),
        dubbed=_number(data.get("dubbed")),
        cover=_cover(data),
        genres=_genres(data),
        description=_description(data),
    )
