"""The data reanime gives, as plain objects."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Anime:
    """A title, as the search or its page describes it."""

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
