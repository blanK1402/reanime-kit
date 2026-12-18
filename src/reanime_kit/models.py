"""The data reanime gives, as plain objects."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class NextEpisode:
    """The next episode of a title that is airing."""

    number: int
    #: When it airs, ISO 8601 (``2027-01-03T14:16:00Z``).
    airing_at: str


@dataclass(frozen=True)
class Anime:
    """A title, as the search, a list of the home page or its page describes it."""

    #: reanime's ID of the title: a slug such as ``sousou-no-frieren-season-2-5pwd4d``.
    anime_id: str
    title: str
    native_title: str | None = None
    year: int | None = None
    #: ``TV``, ``MOVIE``, ``OVA``...
    format: str | None = None
    #: ``Releasing``, ``Finished``, ``Not yet released``...
    status: str | None = None
    #: How many episodes the title has, when reanime says.
    episodes: int | None = None
    subbed: int | None = None
    dubbed: int | None = None
    cover: str | None = None
    genres: list[str] = field(default_factory=list)
    description: str | None = None
    #: The wide picture of the title, when it has one.
    banner: str | None = None
    #: AniList's average score, 1-100 (``None`` when it has none yet).
    score: int | None = None
    #: How many AniList users have the title in a list.
    popularity: int | None = None
    next_episode: NextEpisode | None = None


@dataclass(frozen=True)
class RankedAnime(Anime):
    """A title of the top: ``rank`` 1 is the most watched of the period."""

    rank: int = 0


@dataclass(frozen=True)
class AiredAnime(Anime):
    """A title of the latest aired: the episode that came out."""

    episode: int | None = None
    episode_title: str = ""
    #: When it came out on reanime, ISO 8601.
    aired_at: str | None = None


@dataclass(frozen=True)
class Page[T]:
    """A part of a long list. ``next_cursor`` asks for the next part; ``None`` when it is the last."""

    items: list[T]
    next_cursor: str | None = None


@dataclass(frozen=True)
class ScheduledEpisode(Anime):
    """An episode of the weekly schedule."""

    episode: int | None = None
    #: When it airs, ISO 8601 in the time zone asked for.
    airs_at: str | None = None
    #: It has already aired.
    aired: bool = False


@dataclass(frozen=True)
class ScheduleDay:
    #: ``YYYY-MM-DD``.
    date: str
    episodes: list[ScheduledEpisode] = field(default_factory=list)


@dataclass(frozen=True)
class Schedule:
    """The episodes that air in a week, day by day (Monday first)."""

    week_start: str
    week_end: str
    #: The IANA time zone of the dates (``UTC``, ``America/Havana``).
    timezone: str
    days: list[ScheduleDay] = field(default_factory=list)


@dataclass(frozen=True)
class Ranking:
    """A place of the title in AniList's rankings: ``#24 highest rated all time``."""

    rank: int
    context: str
    year: int | None = None
    season: str | None = None


@dataclass(frozen=True)
class Relation(Anime):
    """Another title related to one: ``relation`` is ``SEQUEL``, ``PREQUEL``, ``SIDE_STORY``..."""

    relation: str | None = None


@dataclass(frozen=True)
class AnimeDetail(Anime):
    """A title as its page describes it: what a card has, and the rest of its page."""

    #: Other names of the title (in other languages too).
    synonyms: list[str] = field(default_factory=list)
    #: ``WINTER``, ``SPRING``, ``SUMMER``, ``FALL``.
    season: str | None = None
    #: ``YYYY-MM-DD``, or ``YYYY-MM`` / ``YYYY`` when the day is not known.
    start_date: str | None = None
    end_date: str | None = None
    #: Minutes of an episode.
    duration: int | None = None
    #: ``MANGA``, ``ORIGINAL``, ``LIGHT_NOVEL``...
    source: str | None = None
    #: ``JP``, ``CN``, ``KR``...
    country: str | None = None
    #: ``PG-13 - Teens 13 or older``...
    rating: str | None = None
    #: The studios that made it, the main ones first.
    studios: list[str] = field(default_factory=list)
    #: AniList's tags that are not spoilers, the most relevant first.
    tags: list[str] = field(default_factory=list)
    #: How many AniList users have it as a favourite.
    favourites: int | None = None
    #: The last episode out on reanime.
    last_episode: int | None = None
    #: The address of its trailer (YouTube or Dailymotion).
    trailer: str | None = None
    relations: list[Relation] = field(default_factory=list)
    rankings: list[Ranking] = field(default_factory=list)


@dataclass(frozen=True)
class Episode:
    """An episode of a title that can be played."""

    number: int
    title: str = ""
    #: Air date, ``YYYY-MM-DD``.
    aired: str | None = None
    filler: bool = False
    subbed: bool = True
    dubbed: bool = False
