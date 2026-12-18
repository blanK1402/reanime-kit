"""The client of reanime's API: search, a title and its episodes, the top, the lists of the home
page and the weekly schedule."""

import asyncio
import html
import importlib.util
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ReanimeError, ReanimeUnavailable
from .models import (
    AiredAnime,
    Anime,
    AnimeDetail,
    Episode,
    NextEpisode,
    Page,
    RankedAnime,
    Ranking,
    Relation,
    Schedule,
    ScheduleDay,
    ScheduledEpisode,
)

logger = logging.getLogger(__name__)

#: How an ID of reanime looks. Anything else is refused before it reaches the site.
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MAX_ID_LENGTH = 120
#: Titles a search returns at most.
SEARCH_LIMIT = 40
#: The periods of the top (reanime always gives its 10 first).
TOP_PERIODS = ("today", "week", "month")
#: The lists of reanime's home page, by the name of their path.
HOME_LISTS = ("latest-aired", "new-on-site", "upcoming")
#: Titles one part of a home list has, by default and at most.
PAGE_LIMIT = 24
MAX_PAGE_LIMIT = 50
MAX_CURSOR_LENGTH = 200
#: Weeks before or after this one the schedule can show.
MAX_WEEK_OFFSET = 8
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

    def anime(self, anime_id: str) -> AnimeDetail:
        """One title, as its page describes it: its synopsis, status, studios, tags, relations...
        ``ReanimeError("not_found")`` when reanime does not have it."""
        slug = check_id(anime_id)
        # reanime answers 400 to an ID it cannot read as one of its titles.
        data = self._call(lambda api: api.anime(slug), missing_on=(400, 404))
        return _detail(data if isinstance(data, dict) else {"anime_id": slug})

    def top(self, period: str = "today") -> list[RankedAnime]:
        """The 10 titles most watched on reanime in the ``period`` (``today``, ``week``,
        ``month``), the first one first."""
        if period not in TOP_PERIODS:
            raise ReanimeError("period_invalid", period=period)
        data = self._call(lambda api: api._get_json("/api/v1/top/anime", {"period": period}))
        ranked = [
            RankedAnime(**_card(item), rank=_number(item.get("rank")) or position)
            for position, item in enumerate(_items(data, "data"), start=1)
        ]
        return sorted(_valid(ranked), key=lambda anime: anime.rank)

    def latest_aired(self, cursor: str | None = None, limit: int = PAGE_LIMIT) -> Page[AiredAnime]:
        """The titles with an episode just out on reanime, the newest first."""
        data = self._home("latest-aired", cursor, limit)
        found = []
        for item in _items(data, "data"):
            episode = item.get("episode") if isinstance(item.get("episode"), dict) else {}
            found.append(
                AiredAnime(
                    **_card(item),
                    episode=_number(episode.get("episode_number")) or None,
                    episode_title=_plain(episode.get("title")),
                    aired_at=_text(episode.get("aired")),
                )
            )
        return Page(_valid(found), _next_cursor(data))

    def new_on_site(self, cursor: str | None = None, limit: int = PAGE_LIMIT) -> Page[Anime]:
        """The titles reanime added last, the newest first."""
        data = self._home("new-on-site", cursor, limit)
        return Page(
            _valid(Anime(**_card(item)) for item in _items(data, "data")), _next_cursor(data)
        )

    def upcoming(self, cursor: str | None = None, limit: int = PAGE_LIMIT) -> Page[Anime]:
        """The titles that have not started airing, the soonest first."""
        data = self._home("upcoming", cursor, limit)
        return Page(
            _valid(Anime(**_card(item)) for item in _items(data, "data")), _next_cursor(data)
        )

    def schedule(self, week: int = 0, timezone: str = "UTC") -> Schedule:
        """The episodes that air in a week: ``week`` 0 is this one, -1 the last one, 1 the next.
        The dates are in ``timezone`` (an IANA name such as ``America/Havana``)."""
        if not -MAX_WEEK_OFFSET <= week <= MAX_WEEK_OFFSET:
            raise ReanimeError("week_invalid", lowest=-MAX_WEEK_OFFSET, highest=MAX_WEEK_OFFSET)
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ReanimeError("timezone_invalid", timezone=timezone) from exc
        data = self._call(
            lambda api: api._get_json("/api/v1/schedule", {"tz": timezone, "week": week})
        )
        days = []
        for day in _items(data, "schedule"):
            episodes = [
                ScheduledEpisode(
                    **_card(item),
                    episode=_number(item.get("episode_number")) or None,
                    airs_at=_text(item.get("episode_date")),
                    aired=item.get("airing_status") == "aired",
                )
                for item in day.get("episodes") or []
                if isinstance(item, dict)
            ]
            days.append(
                ScheduleDay(date=str(day.get("date") or "")[:10], episodes=_valid(episodes))
            )
        data = data if isinstance(data, dict) else {}
        return Schedule(
            week_start=str(data.get("week_start") or "")[:10],
            week_end=str(data.get("week_end") or "")[:10],
            # reanime echoes the zone garbled (`100esta/New_Yo`): the one asked for is the true one.
            timezone=timezone,
            days=days,
        )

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

    def _home(self, name: str, cursor: str | None, limit: int) -> Any:
        """A part of one of the home page's lists."""
        if not 1 <= limit <= MAX_PAGE_LIMIT:
            raise ReanimeError("limit_invalid", lowest=1, highest=MAX_PAGE_LIMIT)
        params: dict[str, Any] = {"limit": limit}
        if cursor:
            if len(cursor) > MAX_CURSOR_LENGTH:
                raise ReanimeError("cursor_invalid")
            params["cursor"] = cursor
        return self._call(lambda api: api._get_json(f"/api/v1/home/{name}", params))

    def _call(
        self, action: Callable[[Any], Awaitable[T]], missing_on: tuple[int, ...] = (404,)
    ) -> T:
        """Runs ``action(api)`` with reanimdl's client. Its errors become ``ReanimeError``: an
        answer whose status is in ``missing_on`` is ``not_found``."""
        if importlib.util.find_spec("reanimdl") is None:
            raise ReanimeUnavailable("reanimdl_missing")
        import aiohttp
        from reanimdl.api import REANIME_BASE, ApiError, ReAnimeClient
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
        except ApiError as exc:
            if exc.status in missing_on:
                raise ReanimeError("not_found") from exc
            raise ReanimeError("failed", message=str(exc)[:300]) from exc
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
    except TypeError, ValueError:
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


def _https(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def _text(value: Any, length: int = 64) -> str | None:
    """A short value of reanime's (a date, a code) as text, or ``None`` when it is empty."""
    return str(value)[:length] if isinstance(value, (str, int)) and str(value).strip() else None


def _plain(value: Any, length: int = 300) -> str:
    """A short text of reanime's without its HTML."""
    if not isinstance(value, str):
        return ""
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()[:length]


def _next_episode(data: dict[str, Any]) -> NextEpisode | None:
    upcoming = data.get("next_airing_episode")
    if not isinstance(upcoming, dict):
        return None
    number = _number(upcoming.get("episode"))
    airing_at = _text(upcoming.get("airing_at"))
    return NextEpisode(number=number, airing_at=airing_at) if number and airing_at else None


def _card(data: dict[str, Any]) -> dict[str, Any]:
    """What every list of reanime says of a title, as the fields of ``Anime``."""
    # The lists give the episode count as `episodes`, a title's page as `episodes_total`.
    episodes = data.get("episodes", data.get("episodes_total"))
    return {
        "anime_id": str(data.get("anime_id") or ""),
        "title": _title(data),
        "native_title": _native_title(data),
        "year": _number(data.get("season_year")) or None,
        "format": data.get("format") or None,
        "status": data.get("status") or None,
        "episodes": _number(episodes) or None,
        "subbed": _number(data.get("subbed")),
        "dubbed": _number(data.get("dubbed")),
        "cover": _cover(data),
        "genres": _genres(data),
        "description": _description(data),
        "banner": _https(data.get("banner_image")),
        "score": _number(data.get("average_score")) or None,
        "popularity": _number(data.get("popularity")),
        "next_episode": _next_episode(data),
    }


def _anime(data: dict[str, Any]) -> Anime:
    return Anime(**_card(data))


def _items(data: Any, key: str) -> list[dict[str, Any]]:
    """The objects of the list ``key`` of an answer."""
    items = data.get(key) if isinstance(data, dict) else None
    return [item for item in items or [] if isinstance(item, dict)]


def _valid[A: Anime](found: Any) -> list[A]:
    """The titles that have a name and an ID this package accepts."""
    return [anime for anime in found if anime.title and ID_PATTERN.match(anime.anime_id)]


def _next_cursor(data: Any) -> str | None:
    if not isinstance(data, dict) or not data.get("has_more"):
        return None
    cursor = data.get("next_cursor")
    return cursor if isinstance(cursor, str) and 0 < len(cursor) <= MAX_CURSOR_LENGTH else None


def _date(value: Any) -> str | None:
    """``{"year": 2023, "month": 9, "day": 29}`` as ``2023-09-29`` (``2023-09``, ``2023``
    when the day or the month is not known)."""
    if not isinstance(value, dict):
        return None
    year, month, day = (_number(value.get(key)) or 0 for key in ("year", "month", "day"))
    if not year:
        return None
    if not month:
        return f"{year:04d}"
    return f"{year:04d}-{month:02d}" if not day else f"{year:04d}-{month:02d}-{day:02d}"


def _minutes(value: Any) -> int | None:
    """An episode's length: reanime gives ``24`` on a title's page and ``"24m"`` (or
    ``"1h 30m"``) in the lists."""
    if isinstance(value, int):
        return value or None
    if not isinstance(value, str):
        return None
    hours = re.search(r"(\d+)\s*h", value)
    minutes = re.search(r"(\d+)\s*m", value)
    total = (int(hours.group(1)) * 60 if hours else 0) + (int(minutes.group(1)) if minutes else 0)
    return total or None


_TRAILER_SITES = {
    "youtube": "https://www.youtube.com/watch?v={}",
    "dailymotion": "https://www.dailymotion.com/video/{}",
}


def _trailer(data: dict[str, Any]) -> str | None:
    trailer = data.get("trailer")
    if not isinstance(trailer, dict):
        return None
    address = _TRAILER_SITES.get(str(trailer.get("site") or "").lower())
    video = str(trailer.get("id") or "")
    return (
        address.format(video) if address and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", video) else None
    )


def _studios(data: dict[str, Any]) -> list[str]:
    studios = [studio for studio in data.get("studios") or [] if isinstance(studio, dict)]
    studios.sort(key=lambda studio: not studio.get("is_main"))
    names = [str(studio.get("name") or "").strip()[:100] for studio in studios]
    return [name for name in names if name][:12]


def _tags(data: dict[str, Any]) -> list[str]:
    tags = [
        tag
        for tag in data.get("tags") or []
        if isinstance(tag, dict)
        and tag.get("name")
        and not tag.get("is_media_spoiler")
        and not tag.get("is_general_spoiler")
        and not tag.get("is_adult")
    ]
    tags.sort(key=lambda tag: -(_number(tag.get("rank")) or 0))
    return [str(tag["name"])[:64] for tag in tags][:20]


def _relations(data: dict[str, Any]) -> list[Relation]:
    own = data.get("anime_id")
    relations = [
        Relation(**_card(item), relation=_text(item.get("relation_type")))
        for item in data.get("relations") or []
        # reanime lists a title as related to itself now and then.
        if isinstance(item, dict) and item.get("anime_id") != own
    ]
    return _valid(relations)[:30]


def _rankings(data: dict[str, Any]) -> list[Ranking]:
    rankings = []
    for item in data.get("rankings") or []:
        if not isinstance(item, dict) or not _number(item.get("rank")) or not item.get("context"):
            continue
        rankings.append(
            Ranking(
                rank=_number(item["rank"]),
                context=str(item["context"])[:100],
                year=None if item.get("all_time") else _number(item.get("year")) or None,
                season=None if item.get("all_time") else _text(item.get("season")),
            )
        )
    return rankings[:10]


def _detail(data: dict[str, Any]) -> AnimeDetail:
    synonyms = [
        str(name)[:200]
        for name in data.get("synonyms") or []
        if isinstance(name, str) and name.strip()
    ]
    return AnimeDetail(
        **_card(data),
        synonyms=synonyms[:20],
        season=_text(data.get("season")),
        start_date=_date(data.get("start_date")),
        end_date=_date(data.get("end_date")),
        duration=_minutes(data.get("duration")),
        source=_text(data.get("source")),
        country=_text(data.get("country_of_origin")),
        rating=_text(data.get("rating"), 100),
        studios=_studios(data),
        tags=_tags(data),
        favourites=_number(data.get("favourites")),
        last_episode=_number(data.get("last_episode")) or None,
        trailer=_trailer(data),
        relations=_relations(data),
        rankings=_rankings(data),
    )
