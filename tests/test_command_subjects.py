"""Membership decisions of one bound command, including stale and missing proofs."""

import asyncio
from importlib import import_module
import json
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from test_module_worker_recovery import MODULE, adapter

sys.path.insert(0, str(MODULE.parent))
sys.path.insert(0, str(MODULE.parents[3] / "worker"))
from port_errors import Unsupported
from sayu_api.delivery import delivery_scope
from sayu_api.subjects import listed, prepare_subjects

sys.path.remove(str(MODULE.parent))


class SubjectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        package = ModuleType("subjects_fixture")
        package.__path__ = [str(MODULE.parent.parent)]
        package._api_v2 = adapter(()).ygl
        with patch.dict(sys.modules, {package.__name__: package}):
            self.bridge = import_module("subjects_fixture.sayu.bridge")
        self.enterContext(patch.object(sys, "path", [str(MODULE.parent), *sys.path]))

    def bind(self, role="member", **overrides):
        facts = dict(
            adapter_id="transport", actor_id="transport:sender:one", conversation_id="room",
            origin="command", parent_id=None, grant_id=None, conversation_kind="group",
        )
        return self.bridge.CommandSubjects.bind(
            SimpleNamespace(**{**facts, **overrides}), SimpleNamespace(group_role=role)
        )

    async def test_verified_group_and_private_sender_are_distinct(self):
        for kind, role, expected in (("direct", None, False), ("group", "member", True)):
            port = self.bind(role, conversation_kind=kind)
            lists = [["none", "sender:one"], ["sender"], ["room"], ["transport:sender:one"]]
            frame = {
                "invocation": port.nonce,
                "subject_lists": [[self.bridge.member_tag(port.nonce, v) for v in row] for row in lists],
            }
            response = await port.reply(frame)
            self.assertEqual(response, {"invocation": port.nonce, "matches": [True, False, expected, False]})
            with self.assertRaises(ValueError):
                await port.reply(frame)
        for kw in (
            {"role": None}, {"role": "unknown"}, {"conversation_kind": "direct"},
            {"origin": "tool"}, {"parent_id": "child"}, {"grant_id": "other"},
            {"adapter_id": "transport:sender"}, {"actor_id": "elsewhere:sender:one"},
            {"actor_id": "transport:"}, {"conversation_id": ""},
        ):
            with self.subTest(options=kw):
                self.assertIsNone(self.bind(**kw))

    async def test_incorrect_or_oversize_lists_consume_the_comparison(self):
        for rules in ([], [[]], [["text"]], [[None]], [["f" * 64] * 2049], [["f" * 64]] * 257):
            port = self.bind()
            payload = {"invocation": port.nonce, "subject_lists": rules}
            with self.assertRaises(ValueError):
                await port.reply(payload)
            with self.assertRaises(ValueError):
                await port.reply(dict(payload, subject_lists=[["f" * 64]]))
        with self.assertRaises(ValueError):
            await self.bind().reply({"invocation": self.bind().nonce, "subject_lists": [["f" * 64]]})

    async def test_only_the_live_rule_and_originating_command_can_use_a_hit(self):
        port = self.bind()
        event = dict(
            actor_id="anonymous", group_id="conversation", message_id="invocation",
            conversation_kind="group", adapter_id="transport", bot_self_id="bot",
        )
        incoming = SimpleNamespace(
            user_id="anonymous", group_id="conversation", user_type="group",
            msg_id="invocation", bot_id="transport", bot_self_id="bot",
        )
        request = dict(event=event, private_image=False, public_command=True,
                       capability_id="query", ordered_reply=True, subject_invocation=port.nonce)
        loop = asyncio.get_running_loop()
        sent = []
        rule = ["sender:one"]
        policy = dict(black_list=["other"], white_list=rule)
        service = SimpleNamespace(_restrictions=policy, **policy)

        def receive(limit):
            packet, = sent
            reply = asyncio.run_coroutine_threadsafe(port.reply(packet), loop).result(5)
            return (json.dumps(reply).encode() + b"\n")[:limit]

        def allows():
            return listed(rule, incoming, mapped=False, denied=False)

        async def child():
            self.assertFalse(allows())

        reader = SimpleNamespace(buffer=SimpleNamespace(readline=receive))
        with patch.object(sys, "stdin", reader), delivery_scope(None, request, player_write=sent.append):
            await prepare_subjects(incoming, ["other"], None, [service])
            self.assertTrue(allows())
            self.assertFalse(listed(["other"], incoming, mapped=False, denied=True))
            self.assertNotIn("sender:one", json.dumps(sent))
            self.assertEqual(len(sent[0]["subject_lists"]), 2)
            await asyncio.create_task(child())
            incoming.msg_id = "other"
            self.assertFalse(allows())
            incoming.msg_id = "invocation"
            with self.assertRaises(Unsupported):
                await prepare_subjects(incoming, [], None, [service])
            rule.append("changed")
            self.assertFalse(allows())
            self.assertTrue(listed(rule, incoming, mapped=False, denied=True))
        rule.pop()
        self.assertFalse(allows())
        self.assertTrue(listed(rule, incoming, mapped=False, denied=True))
        with self.assertRaises(Unsupported), delivery_scope(
            None, dict(request, ordered_reply=False), player_write=sent.append
        ):
            self.fail("unbound membership channel")
