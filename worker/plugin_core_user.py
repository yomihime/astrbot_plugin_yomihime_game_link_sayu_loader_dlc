"""CoreUser language and profile rows, scoped to the private owner's SQLite file.

SQLModel fields follow gsuid_core/utils/database/models.py at
96cd7353be3100ff982bccc33e554961837c778e, GPL-3.0 (see licenses/gsuid_core-COPYING.txt).
"""

from sqlalchemy import Index, UniqueConstraint
from sqlmodel import Field, col, select

from plugin_orm import with_read_session, with_session
from plugin_orm_models import BaseBotIDModel
from plugin_user_language import require_owner


class CoreUser(BaseBotIDModel, table=True):
    __table_args__ = (
        UniqueConstraint("user_id", "group_id", "user_name", name="record_coreuser"),
        Index("idx_user_id", "user_id"),
        Index("idx_coreuser_group_id", "group_id"),
        {"extend_existing": True},
    )

    user_id: str = Field(default=None, title="账号")
    group_id: str | None = Field(default=None, title="群号")
    user_name: str | None = Field(default="1", title="用户名")
    user_icon: str | None = Field(default="1", title="用户头像")
    language: str | None = Field(default=None, title="用户语言")

    @classmethod
    async def get_group_ids_for_user(cls, user_id, bot_id="", cap=50):
        if not user_id or cap <= 0:
            return []
        owner = require_owner(user_id, bot_id or None)
        return await cls._read_groups(user_id, owner.adapter, cap)

    @classmethod
    @with_read_session
    async def _read_groups(cls, session, user_id, bot_id, cap):
        require_owner(user_id, bot_id)
        query = select(col(cls.group_id)).where(cls.user_id == user_id, cls.bot_id == bot_id)
        rows = (await session.execute(query.distinct().limit(cap))).all()
        return [gid.strip() for (gid,) in rows if isinstance(gid, str) and gid.strip()]

    @classmethod
    async def get_names_by_ids(cls, user_ids, bot_id=None):
        user_ids = tuple(user_ids or ())
        if not user_ids:
            return {}
        # The native batch may query multiple users. This delivery only owns one.
        owner = require_owner(user_ids[0], bot_id or None)
        for user_id in user_ids[1:]:
            require_owner(user_id, bot_id or None)
        return await cls._read_name(owner.actor, owner.adapter)

    @classmethod
    @with_read_session
    async def _read_name(cls, session, user_id, bot_id):
        require_owner(user_id, bot_id)
        query = select(col(cls.user_name)).where(cls.user_id == user_id, cls.bot_id == bot_id)
        for (name,) in (await session.execute(query)).all():
            text = str(name or "").strip()
            if text and text != "1":
                return {str(user_id): text}
        return {}

    @classmethod
    async def get_user_lang(cls, user_id, bot_id=None):
        from gsuid_core.i18n import get_lang, is_supported

        owner = require_owner(user_id, bot_id)
        row = await cls.base_select_data(user_id=user_id, bot_id=owner.adapter)
        return (
            row.language
            if row is not None and is_supported(row.language)
            else get_lang()
        )

    @classmethod
    async def set_user_lang(cls, user_id, bot_id, language):
        require_owner(user_id, bot_id, writable=True)
        # Native updates all existing user/group rows; it does not provision a
        # missing actor. Its successful SQL UPDATE returns 0 even for zero rows.
        return await cls.update_data_by_xx(
            {"user_id": user_id, "bot_id": bot_id}, language=language
        )

    @classmethod
    async def insert_user(cls, bot_id, user_id, group_id, user_name, user_icon):
        require_owner(user_id, bot_id)
        key = dict(bot_id=bot_id, user_id=user_id, group_id=group_id)
        row = await cls.base_select_data(
            **key, user_name=user_name, user_icon=user_icon
        )
        if row is not None:
            return 1
        return await cls._insert_user_if_changed(bot_id, user_id, group_id, user_name, user_icon)

    @classmethod
    @with_session
    async def _insert_user_if_changed(cls, session, bot_id, user_id, group_id, user_name, user_icon):
        require_owner(user_id, bot_id, writable=True)
        key = dict(bot_id=bot_id, user_id=user_id, group_id=group_id)
        # Another delivery can finish updating this profile after the first read.
        if await cls.base_select_data(**key, user_name=user_name, user_icon=user_icon) is not None:
            return 1
        row = await cls.base_select_data(**key)
        fields = dict(
            user_name=user_name if user_name is not None else "1",
            user_icon=user_icon if user_icon is not None else "1",
        )
        if row is None:
            await cls.full_insert_data(**key, **fields)
        else:
            await cls.update_data_by_xx(key, **fields)
        return 1
