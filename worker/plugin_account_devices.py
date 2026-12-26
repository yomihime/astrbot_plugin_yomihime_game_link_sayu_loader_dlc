"""Initialize device metadata within the account model's guarded transaction."""

from sqlalchemy import and_, select, update

from plugin_orm import with_session
from port_errors import Unsupported


def device_snapshot(row):
    if row is None:
        return None
    # Compare every role and region, including secondary game columns.
    return tuple(getattr(row, column.key) for column in row.__table__.columns)


async def enrollment_rows(users, uid, game_name, credential, mys_id):
    """Re-evaluate the native lookup order, retaining all rows for conflict checks."""
    account = await users.base_select_data(mys_id=mys_id) if mys_id else None
    session = await users.base_select_data(stoken=credential) if credential else None
    role = await users.select_data_by_uid(uid, game_name) if uid and uid != "0" else None
    return account, session, role


@with_session
async def finish_enrollment(users, session, uid, game_name, credential, mys_id, original, metadata):
    """Recheck the account, session and role under the private write lease."""
    rows = await enrollment_rows(users, uid, game_name, credential, mys_id)
    if tuple(map(device_snapshot, rows)) != original:
        raise Unsupported("account changed during device enrollment")
    role = rows[-1]
    if role is not None:
        await users.update_data_by_xx({"id": role.id}, fp=metadata[0], device_id=metadata[1])


@with_session
async def finish_role_fingerprint(users, session, uid, game_name, original, metadata):
    fingerprint, device_id = metadata[:2]
    # No row is the native zero-row UPDATE. Never attach a result to a new
    # binding, or select between conflicting rows created during the request.
    rows = await users.select_rows(**{users.get_gameid_name(game_name): uid})
    if original is None and not rows:
        return fingerprint
    if not rows or len(rows) != 1 or device_snapshot(rows[0]) != original:
        raise Unsupported("role changed during device initialization")
    # Native get_user_fp initializes the device as well as the fingerprint.
    # Both fields belong to one authorized response and one unchanged row.
    await users.update_data_by_xx({"id": rows[0].id}, fp=fingerprint, device_id=device_id)
    return fingerprint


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
