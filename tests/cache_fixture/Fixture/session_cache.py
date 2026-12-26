"""A plugin-owned cache for two role columns, using the ordinary Sayu model API."""

from gsuid_core.utils.database.base_models import Cache, User
from sqlalchemy.exc import IntegrityError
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


cache_calls = []
cache_reads = []
cache_policy = "store"


class PolicyCache(Cache, table=True):
    game_uid: str | None = Field(default=None, unique=True)

    @classmethod
    async def select_cache_cookie(cls, uid, game_name):
        cache_calls.append(("read", uid, game_name))
        result = await super().select_cache_cookie(uid, game_name)
        cache_reads.append(result is not None)
        return result

    @classmethod
    async def insert_cache_data(cls, cookie, **roles):
        cache_calls.append(("write", *roles.items()))
        if cache_policy == "defer":
            return False
        if cache_policy == "undecided":
            raise ValueError("fixture cache undecided")
        saved = await super().insert_cache_data(cookie, **roles)
        if cache_policy == "after-store":
            raise LookupError("fixture write completed")
        try:
            await super().insert_cache_data(cookie, **roles)
        except IntegrityError:
            cache_calls.append(("duplicate",))
        else:
            raise AssertionError("expected the declared role constraint")
        assert await super().select_cache_cookie(roles["game_uid"], "game") == cookie
        return saved


cleanup_calls = []
selection_calls = []


class ReviewCache(Cache, table=True):
    game_uid: str | None = Field(default=None)


class ReviewUser(User, table=True):
    game_uid: str | None = Field(default=None)

    @classmethod
    async def user_exists(cls, uid, game_name=None):
        selection_calls.append(("exists", uid, game_name))
        return await super().user_exists(uid, game_name)

    @classmethod
    async def cookie_validate(cls, uid, game_name=None):
        selection_calls.append(("valid", uid, game_name))
        return await super().cookie_validate(uid, game_name)

    @classmethod
    async def get_user_cookie_by_uid(cls, uid, game_name=None):
        selection_calls.append(("bound", uid, game_name))
        return await super().get_user_cookie_by_uid(uid, game_name)

    @classmethod
    async def get_all_user(cls, without_error=True):
        cleanup_calls.append(("rows", cls.__name__, without_error))
        return list(reversed(await super().get_all_user(without_error)))

    @classmethod
    async def get_all_error_cookie(cls):
        cleanup_calls.append(("errors", cls.__name__))
        rows = await cls.get_all_user(without_error=False)
        if any(row.status == "undecided" for row in rows):
            raise ValueError("fixture policy undecided")
        return [row.cookie for row in rows if row.status == "discard"]
