"""A plugin-owned cache for two role columns, using the ordinary Sayu model API."""

from gsuid_core.utils.database.base_models import Cache, User
from sqlmodel import Field


class RoleCache(Cache, table=True):
    uid: str | None = Field(default=None)
    zzz_uid: str | None = Field(default=None)


class RoleUser(User, table=True):
    game_uid: str | None = Field(default=None)
    zzz_uid: str | None = Field(default=None)
    region: str | None = Field(default=None)


class GameCache(Cache, table=True):
    game_uid: str | None = Field(default=None)
