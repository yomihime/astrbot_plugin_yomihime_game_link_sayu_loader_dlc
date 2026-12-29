"""MCP user bindings, isolated from the host login configuration and other owners."""

from contextvars import ContextVar
from functools import wraps
from inspect import signature

from plugin_ai.store import owner, state_session
from port_errors import Unsupported


_writer = ContextVar("mcp_credential_writer", default=None)
_active_session = ContextVar("mcp_credential_session", default=None)


def bind_cipher(core, provider):
    """provider(adapter, actor, *, write) returns an owner-specific Fernet or None.

    Each operation requests a fresh authorization. The worker must never
    fall back to a shared key or cache a cipher after revocation.
    """
    check = core.check_active

    def apply(data, *, write):
        check()
        current = owner(write=write)
        if not current.mcp_credentials or provider is None:
            raise Unsupported("no private MCP credential provider has been authorized")
        try:
            from cryptography.fernet import Fernet
        except ImportError as exc:
            raise Unsupported("MCP credentials require cryptography.fernet") from exc
        try:
            cipher = provider(current.adapter, current.actor, write=write)
        except Exception:
            raise Unsupported("MCP credential provider unavailable") from None
        check()
        if not isinstance(cipher, Fernet) or owner(write=write) is not current:
            raise Unsupported("no MCP credential grant for this owner")
        return cipher.encrypt(data) if write else cipher.decrypt(data)

    class Cipher:
        @staticmethod
        def retire():
            nonlocal provider
            if not core.retired:
                raise Unsupported("only a retired worker may release its MCP credential provider")
            provider = None

        @staticmethod
        def encrypt(data):
            return apply(data, write=True)

        @staticmethod
        def decrypt(data):
            return apply(data, write=False)

    return Cipher()


def require_identity(bot_id, user_id, *, write=False):
    current = owner(write=write)
    if bot_id != current.adapter or user_id != current.actor:
        raise Unsupported("MCP credentials belong to another adapter or user")
    return current


def require_mutation(current):
    # Bind also exposes general-purpose ORM helpers. Only the native credential
    # mutations may write this table, so a generic upsert cannot store plaintext.
    if _writer.get() is not current:
        raise Unsupported("use the MCP credential methods to change a binding")


def credential_session(check, *, write):
    read_only = not write

    def decorate(fn):
        spec = signature(fn)

        @wraps(fn)
        async def invoke(cls, *args, **kwargs):
            check()
            if getattr(getattr(cls, fn.__name__, None), "__func__", None) is not invoke:
                raise Unsupported("unregistered MCP credential method")
            fields = spec.bind(cls, None, *args, **kwargs).arguments
            current = owner(write=not read_only)
            if "bot_id" in fields:
                require_identity(fields["bot_id"], fields["user_id"], write=not read_only)
            token = _writer.set(None if read_only else current)
            try:
                async with state_session(cls, partition="ai-mcp", write=not read_only) as db:
                    lease = _active_session.set(db)
                    try:
                        result = await fn(cls, db, *args, **kwargs)
                        check()
                        if not read_only:
                            await db.commit()
                        check()
                        return result
                    finally:
                        _active_session.reset(lease)
            finally:
                _writer.reset(token)

        return invoke
    return decorate


def check_session(session):
    owner()
    if session is None or session is not _active_session.get():
        raise Unsupported("MCP credentials require the current private transaction")


async def ensure_table(cls, session):
    # state_session creates the schema for a late import. Never run DDL on
    # an arbitrary connection or on the global core database.
    if session is not None:
        check_session(session)
    elif _active_session.get() is None:
        from sqlmodel import select

        async with state_session(cls, partition="ai-mcp") as db:
            await db.execute(select(cls).limit(0))
