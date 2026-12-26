"""Private audit storage checks and offline lexical matching."""

from plugin_ai.store import owner
from port_errors import Unsupported


def check_event(ev):
    from plugin_bindings import _current
    from target_transport import current_reply

    route = current_reply()
    if route is not None and not route.matches(ev):
        raise Unsupported("the event does not match this conversation")
    current = _current.get()
    if current is not None and (str(ev.user_id), str(ev.bot_id)) != (current.actor, current.adapter):
        raise Unsupported("the event belongs to another owner")


def event_database(ev, *, write=False, optional=False):
    """A history lease may support quote resolution without permitting SQL."""
    from gsuid_core.utils.database.base_models import async_maker
    from plugin_bindings import _current

    check_event(ev)
    current = _current.get()
    if optional and (not current or not current.active or not current.uid_read
                     or current.subscription_target is not None or async_maker is None):
        return False
    owner(write=write)
    if async_maker is None:
        raise Unsupported("the private audit database has not started")
    return True


def check_audit_owner(user_id):
    current = owner(write=True)
    if user_id and user_id != current.actor:
        raise Unsupported("outbound audit requires the current initiator")


def check_activity_adapter(bot_id):
    current = owner(write=True)
    if bot_id and bot_id != current.adapter:
        raise Unsupported("autonomy activity belongs to another adapter")


def _dictionary():
    # The default initializer also accesses a shared marshal cache in the
    # OS temp folder. Read only the package's own dictionary instead.
    try:
        from jieba import Tokenizer
    except ImportError as exc:
        raise Unsupported("Chinese lexical matching requires jieba in the plugin lock") from exc
    tokenizer = Tokenizer()
    with tokenizer.get_dict_file() as stream:
        tokenizer.FREQ, tokenizer.total = tokenizer.gen_pfdict(stream)
    tokenizer.initialized = True
    return tokenizer


class Segmenter:
    """Load a Chinese dictionary only when this generation actually uses it."""

    def __init__(self, check):
        self.check = check
        self.tokenizer = None

    def lcut(self, text):
        self.check()
        if self.tokenizer is None:
            self.tokenizer = _dictionary()
        return self.tokenizer.lcut(text)

    def clear(self):
        self.tokenizer = None
