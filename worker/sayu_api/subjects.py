"""Evaluate declared service lists without giving a plugin raw chat identities."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import re
import sys

from port_errors import Unsupported
from reply_stream import read_reply, reply_lock
from target_transport import current_reply


_checks = ContextVar("command_subject_checks", default=None)


def _rule(values):
    if type(values) not in (tuple, list) or not all(type(value) is str for value in values):
        raise Unsupported("expected a list of platform identifiers")
    return tuple(dict.fromkeys(value for value in values if value))


def _rules(blocked, settings, services):
    yield _rule(blocked)
    owners = {}
    if settings is not None:
        owners[id(settings)] = settings
    for service in services:
        owners[id(service)] = service
        owner = getattr(service, "_declared_plugins", None)
        if owner is not None:
            owners[id(owner)] = owner
    for node in owners.values():
        for policy in (node._restrictions, vars(node)):
            yield _rule(policy["black_list"])
            yield _rule(policy["white_list"])


class _Checks:
    def __init__(self, nonce, write):
        self.route = current_reply()
        self.nonce = nonce
        self.write = write
        self.answers = {}

    def owns(self, event):
        return (
            self.route is not None and self.route.matches(event)
            and self.route.message == event.msg_id
        )

    async def prepare(self, event, blocked, settings, services):
        from subject_rules import MAX_ENTRIES, MAX_LISTS, member_tag

        if not self.owns(event) or self.write is None:
            raise Unsupported("membership comparison belongs to another command")
        write, self.write = self.write, None
        rules = dict.fromkeys(rule for rule in _rules(blocked, settings, services) if rule)
        if not rules:
            return
        if len(rules) > MAX_LISTS or sum(map(len, rules)) > MAX_ENTRIES:
            raise Unsupported("too many command membership entries")
        tags = [[member_tag(self.nonce, v) for v in rule] for rule in rules]
        async with reply_lock():
            write({"invocation": self.nonce, "subject_lists": tags})
            line = await read_reply(sys.stdin.buffer, 4097)
        if len(line) > 4096 or not line.endswith(b"\n"):
            raise Unsupported("invalid membership comparison")
        reply = json.loads(line)
        if (type(reply) is not dict or reply.keys() != {"invocation", "matches"}
                or reply["invocation"] != self.nonce or type(reply["matches"]) is not list
                or len(reply["matches"]) != len(rules)
                or not all(type(value) is bool for value in reply["matches"])
                or not self.owns(event)):
            raise Unsupported("invalid membership response")
        self.answers = dict(zip(rules, reply["matches"], strict=True))


@contextmanager
def subject_scope(nonce, write):
    if (_checks.get() is not None or type(nonce) is not str or not re.fullmatch("[a-f0-9]{32}", nonce)
            or not callable(write)):
        raise Unsupported("invalid command membership channel")
    checks = _Checks(nonce, write)
    token = _checks.set(checks)
    try:
        yield
    finally:
        checks.route = checks.write = None
        checks.answers.clear()
        _checks.reset(token)


async def prepare_subjects(event, blocked, settings, services):
    checks = _checks.get()
    if checks is not None:
        await checks.prepare(event, blocked, settings, services)


def listed(values, event, *, mapped, denied):
    if not values:
        return False
    if event.user_id in values or event.group_id in values:
        return True
    if mapped:
        return False
    # Missing proof or a rule changed after comparison cannot admit a sender.
    rule = _rule(values)
    if not rule:
        return False
    checks = _checks.get()
    if checks is None or not checks.owns(event):
        return denied
    return checks.answers.get(rule, denied)
