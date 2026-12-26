"""An ordinary plugin declaring its own table, UID list and credential model."""

from gsuid_core.utils.database.base_models import Bind, User, SQLModel, col, select
from gsuid_core.utils.database.models import (
    AsyncSession, BaseModel, Field, UniqueConstraint, with_read_session, with_session,
)


class Bookmark(BaseModel, table=True):
    __table_args__ = (UniqueConstraint("bot_id", "user_id", "topic"),)
    topic: str = Field(index=True)
    score: int = 0

    @classmethod
    @with_read_session
    async def scores(cls, session: AsyncSession):
        query = select(cls).order_by(col(cls.topic))
        return [(row.topic, row.score) for row in (await session.execute(query)).scalars()]

    @classmethod
    @with_session
    async def award(cls, session: AsyncSession, user_id, bot_id):
        await cls.update_data_by_xx(dict(user_id=user_id, bot_id=bot_id, topic="a"), score=7)
        return await cls.scores()


class Roster(Bind, table=True):
    uid: str | None = None
    side_uid: str | None = None


class Profile(User, table=True):
    uid: str = Field(index=True)


async def exercise():
    keys = {"user_id": "owner", "bot_id": "adapter"}
    assert issubclass(Bookmark, SQLModel)
    await Bookmark.batch_insert_data([Bookmark(**keys, topic="a", score=2)])
    await Bookmark.batch_insert_data_with_update(
        [Bookmark(**keys, topic=topic, score=3) for topic in ("a", "b")],
        ["score"], ["bot_id", "user_id", "topic"],
    )
    before = await Bookmark.scores()
    after = await Bookmark.award(**keys)
    await Bookmark.update_data_by_data({**keys, "topic": "b"}, {"score": 5})
    results = [await Roster.insert_uid(**keys, uid=uid) for uid in ("bad", "101", "101", "202")]
    results.append(await Roster.insert_uid(**keys, uid="303", game_name="side"))
    results.append(await Roster.switch_uid_by_game(**keys))
    await Profile.insert_data(**keys, uid="202", cookie="fictional")
    assert await Profile.get_user_cookie_by_uid("202") == "fictional"
    return (
        before, after, await Bookmark.scores(), results,
        await Roster.get_uid_list_by_game(**keys), await Roster.get_uid_by_game(**keys, game_name="side"),
        [row.uid for row in await Profile.get_all_user()],
    )
