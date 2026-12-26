"""Plugin-local approvals. They never confer YGL access or an administrator role."""

from dataclasses import dataclass, field

from plugin_ai.store import owner
from port_errors import Unsupported


@dataclass(slots=True)
class _State:
    pending: set = field(default_factory=set)
    sessions: set = field(default_factory=set)
    full_access: set = field(default_factory=set)
    tools: dict = field(default_factory=dict)
    bodies: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)


class ApprovalScope:
    def __init__(self, check):
        self._check = check
        self._states = {}

    def clear(self):
        self._states.clear()

    def current(self):
        self._check()
        identity = owner()
        key = identity.adapter, identity.actor
        if key not in self._states:
            self._states[key] = _State()
        return self._states[key]

    def operator(self, user_id="", event=None, *, adapter="", write=False):
        self._check()
        current = owner(write=write)
        if (user_id and str(user_id) != current.actor or adapter and adapter != current.adapter
                or event is not None and (
                    str(event.user_id) != current.actor or event.bot_id != current.adapter
                    or event.user_type != "direct"
                )):
            raise Unsupported("approval belongs to another private conversation")
        return current

    def resolver(self, user_id):
        if not user_id or user_id == "webconsole":
            raise Unsupported("a plugin cannot act as the host console")
        self.operator(user_id)

    @staticmethod
    def register():
        from service_settings import _active_profile

        if _active_profile is None:
            raise Unsupported("approval registration requires a private profile")
        _active_profile._authorize()

    def submission(self, event, user_id, pm, bot, session, category, payload):
        identity = self.operator(user_id, event, adapter=bot, write=True)
        if (not event and (not user_id or bot != identity.adapter)
                or pm is not None and pm != (event.user_pm if event else 6)):
            raise Unsupported("approval lacks an authenticated operator")
        if category == "kanban_subtask" or session.startswith("capagent_") or (
            payload and any(payload.get(key) for key in ("task_id", "root_task_id"))
        ):
            raise Unsupported("agent task continuation requires the host AI executor")

    async def verify_row(self, model, row, *, approved=False):
        self.operator(row.operator_user_id, adapter=row.bot_id, write=True)
        if type(row) is not model or row.id is None or not row.request_id:
            raise Unsupported("expected a stored approval request")
        source = await model.get_by_request_id(row.request_id)
        self._check()
        if source is None or source.model_dump() != row.model_dump():
            raise Unsupported("modified or obsolete approval request")
        if approved and row.confirm_code_hash:
            raise Unsupported("resuming a coded approval requires an authorized background executor")
        from gsuid_core.ai_core.approval.delivery import _linked_task_id
        if _linked_task_id(row) or (row.origin_session_id or "").strip().startswith("capagent_"):
            raise Unsupported("linked tasks require the host AI executor")
