"""A typed wrapper of reanimdl for reanime.to: search, episode lists and episode downloads."""

from .client import ID_PATTERN, SEARCH_LIMIT, ReanimeClient, check_id
from .download import AUDIO_MODES, DownloadResult, EpisodeDownload, Progress, write_speed_limit
from .errors import ReanimeError, ReanimeUnavailable
from .models import Anime, Episode

__all__ = [
    "AUDIO_MODES",
    "DownloadResult",
    "EpisodeDownload",
    "Progress",
    "ID_PATTERN",
    "SEARCH_LIMIT",
    "Anime",
    "Episode",
    "ReanimeClient",
    "ReanimeError",
    "ReanimeUnavailable",
    "check_id",
    "write_speed_limit",
]
