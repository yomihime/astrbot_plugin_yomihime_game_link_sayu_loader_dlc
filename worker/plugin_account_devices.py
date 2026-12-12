"""Initialize device metadata within the account model's guarded transaction."""

from sqlalchemy import and_, select, update

from plugin_orm import with_session
from port_errors import Unsupported


def device_snapshot(row):
    if row is None:
        return None
    # Compare every role and region, including secondary game columns.
    return tuple(getattr(row, column.key) for column in row.__table__.columns)


@with_session
async def finish_enrollment(users, session, uid, game_name, credential, source, role, metadata):
    """Recheck both selections under the private write lease after issuer I/O."""
    stored = await users.base_select_data(stoken=credential)
    row = await users.select_data_by_uid(uid, game_name)
    if device_snapshot(stored) != source or device_snapshot(row) != role:
        raise Unsupported("account changed during device enrollment")
    if row is not None:
        await users.update_data_by_xx(
            {users.get_gameid_name(game_name): uid, "mys_id": row.mys_id},
            fp=metadata[0], device_id=metadata[1],
        )


@with_session
async def finish_fingerprint(users, session, uid, game_name, original, fingerprint):
    row = await users.select_data_by_uid(uid, game_name)
    if row is None or row.fp is not None or device_snapshot(row) != original:
        raise Unsupported("stored device changed during initialization")
    await users.update_data_by_xx({"id": row.id}, fp=fingerprint)
    return fingerprint


@with_session
async def initialize_device(users, session, uid, game_name, device_id, expected=None):
    # Re-select by role in the write statement: another delivery can rebind
    # or replace a row after the public getter observed a missing device.
    column = users.get_gameid_name(game_name)
    roles = users.__table__.alias()
    expected = expected or {}
    eligible = and_(
        roles.c.device_id.is_(None),
        *(roles.c[name] == value for name, value in expected.items()),
    )
    first_eligible = select(eligible).where(roles.c[column] == uid).limit(1)
    statement = update(users.__table__).where(
        users.__table__.c[column] == uid, first_eligible.scalar_subquery()
    )
    await session.execute(statement.values(device_id=device_id))
    row = await users.select_data_by_uid(uid, game_name)
    if row is None or any(getattr(row, k) != v for k, v in expected.items()):
        return None
    return row.device_id
