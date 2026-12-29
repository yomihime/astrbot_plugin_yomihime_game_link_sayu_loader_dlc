"""Public-data cache decorator and protocol headers for the active generation."""

from typing import TypeVar

from gsuid_core.data_store import data_cache_path as data_cache_path
from gsuid_core.version import __version__
from plugin_public_api import cache_data as cache_data

T = TypeVar("T")
_HEADER = {"User-Agent": f"gsuid-utils/{__version__}"}
