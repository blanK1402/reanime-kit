"""A typed wrapper of reanimdl for reanime.to: search, a title's page, the top, the home page's
lists, the weekly schedule, episode lists and episode downloads."""

from .client import (
    HOME_LISTS,
    ID_PATTERN,
    PAGE_LIMIT,
    SEARCH_LIMIT,
    TOP_PERIODS,
    ReanimeClient,
    check_id,
)
from .download import AUDIO_MODES, DownloadResult, EpisodeDownload, Progress, write_speed_limit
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

__all__ = [
    "AUDIO_MODES",
    "HOME_LISTS",
    "ID_PATTERN",
    "PAGE_LIMIT",
    "SEARCH_LIMIT",
    "TOP_PERIODS",
    "AiredAnime",
    "Anime",
    "AnimeDetail",
    "DownloadResult",
    "Episode",
    "EpisodeDownload",
    "NextEpisode",
    "Page",
    "Progress",
    "RankedAnime",
    "Ranking",
    "ReanimeClient",
    "ReanimeError",
    "ReanimeUnavailable",
    "Relation",
    "Schedule",
    "ScheduleDay",
    "ScheduledEpisode",
    "check_id",
    "write_speed_limit",
]
