"""Host plugin capabilities, service reads and per-command delivery authority."""

import asyncio
import base64
import json
import sys
import unittest
from importlib import import_module
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from contracts.support.runtime_fixture import MODULE, adapter

sys.path.insert(0, str(MODULE.parent))
sys.path.insert(0, str(MODULE.parents[3] / "worker"))
from player_http import has_player_lease
from player_sources import FORM_CAPABILITY
from plugin_account_intake import require_account_owner
from plugin_bindings import _current
from port_errors import Unsupported
from sayu_api.delivery import delivery_scope
from sayu_api.subjects import listed, prepare_subjects
from target_transport import current_reply

sys.path.remove(str(MODULE.parent))


def fixture_package(name, sdk):
    package = ModuleType(name)
    package.__path__ = [str(MODULE.parent.parent)]
    package._api_v2 = sdk
    return package


def load_plugins(definitions):
    package = fixture_package("plugin_fixture", adapter(()).ygl)
    runtime = ModuleType("plugin_fixture.sayu.runtime")
    if definitions is not None:
        runtime.PLUGINS = definitions
    runtime.WORKERS = dict.fromkeys(definitions or (), ())
    with patch.dict(sys.modules, {package.__name__: package, runtime.__name__: runtime}):
        return import_module("plugin_fixture.sayu.module")


class HostPluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_manifest_capabilities_are_exposed(self):
        host = load_plugins({
            "sample": ("Plugin0Factory", {"direct": "owner"}),
            "other": ("Plugin1Factory", {"query": "owner", "lookup": "public"}),
        })
        services = object()
        for factory, key, privacy in (
            (host.Plugin0Factory, "sample", {"direct": True}),
            (host.Plugin1Factory, "other", {"query": True, "lookup": False}),
        ):
            with self.subTest(plugin=key):
                module = await factory().create(services)
                self.assertIs(module.services, services)
                self.assertEqual(module.key, key)
                handlers = module.handlers().capabilities
                self.assertEqual({k: v.private for k, v in handlers.items()}, privacy)

    def test_private_account_handler_needs_observed_conversation_kind(self):
        host = adapter(())
        for profile in ("genshin", "starrail", "waves"):
            module = host.Module(profile, None)
            handlers = module.handlers().capabilities
            self.assertTrue(handlers["account"].private)
            self.assertEqual(handlers["account"].capability_id, "account")
            self.assertEqual(handlers["query"].private, profile == "waves")
            for kind, expected in ((None, ""), ("unknown", ""), ("direct", "direct"), ("group", "group")):
                with self.subTest(profile=profile, kind=kind):
                    event = module.event(SimpleNamespace(conversation_kind=kind, conversation_id="room"), True)
                    self.assertEqual(event["conversation_kind"], expected)
                    self.assertEqual(bool(event["group_id"]), kind == "group")

    def test_only_root_commands_project_the_receiving_bot(self):
        module = adapter(()).Module("waves", None)
        ctx = dict(origin="command", actor_id="sender", adapter_id="test:adapter")
        original = module.event(SimpleNamespace(**ctx))
        self.assertNotIn("bot_self_id", original)
        for receiver, change, projected in (
            ("first", {}, True), ("second", {}, True), ("second", {"parent_id": "previous"}, False),
            ("second", {"parent_id": None, "origin": "llm_tool"}, False), (None, {"parent_id": None}, False),
        ):
            with self.subTest(receiver=receiver, change=change):
                expected = {**original, "bot_self_id": receiver} if projected else original
                self.assertEqual(module.event(SimpleNamespace(**(ctx | change), bot_self_id=receiver)), expected)
        with self.assertRaises(ValueError):
            module.event(SimpleNamespace(**ctx, bot_self_id=object()))

    async def test_owner_image_descriptor_omits_raw_account_arguments(self):
        host = adapter(())
        sdk = host.ygl
        sdk.CacheVisibility = SimpleNamespace(USER="user")
        sdk.cards = SimpleNamespace(
            Asset=lambda *args: args, Image=lambda *args, **kw: args
        )
        sdk.ImageBlock = lambda *args: args
        sdk.DisplayDocument = lambda *args, **kw: (args, kw)
        ctx = object()
        stored = []

        async def store(mime, raw, *, visibility, ttl_seconds):
            stored.append((mime, visibility))
            return SimpleNamespace(asset_id="private-image")

        async def bind(view):
            return SimpleNamespace(
                invocation=view, resources=SimpleNamespace(store=store)
            )

        module = host.Module("probe", SimpleNamespace(scopes=SimpleNamespace(bind=bind)))
        # The output adapter validates the PNG signature. Use a complete 1x1 PNG.
        data = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9WlWW9sAAAAASUVORK5CYII="
        self.assertTrue(base64.b64decode(data).startswith(b"\x89PNG"))
        handler = module.handlers().capabilities["account"]
        doc = await handler.document(ctx, "private-input-marker", [{"image": data}], sdk.Privacy.PRIVATE)
        self.assertNotIn("private-input-marker", repr(doc))
        self.assertIn("账户操作结果", repr(doc))
        self.assertEqual(stored, [("image/png", "user")])

    def test_explicit_registry_never_uses_legacy_defaults(self):
        with self.assertRaisesRegex(AttributeError, "PLUGINS"):
            load_plugins(None)
        host = load_plugins({})
        self.assertFalse(hasattr(host, "StarRailFactory"))
        with self.assertRaises(KeyError):
            host.Module("starrail", None).handlers()

    def service_transport(self):
        package = fixture_package("read_fixture", SimpleNamespace(CapabilityReference=lambda *ref: ref))
        with patch.dict(sys.modules, {package.__name__: package}):
            return import_module("read_fixture.sayu.service_reads")

    async def test_service_completion_races_and_protocol_errors(self):
        transport = self.service_transport()
        for outcome in ("reply", "cancel", "late_cancel", "wrong_seq", "early_ack", "caller_stop"):
            with self.subTest(outcome=outcome):
                port = transport.ServiceReads(SimpleNamespace(revision=1), None)
                frame = {"invocation": port.nonce, "seq": 1}
                sent = []
                entered = asyncio.Event()
                stopped = asyncio.Event()
                marker = asyncio.get_running_loop().create_future()

                async def reply(request):
                    self.assertIs(request, frame)
                    entered.set()
                    try:
                        if outcome not in ("reply", "late_cancel"):
                            await asyncio.Event().wait()
                        return {"result": "value"}
                    finally:
                        stopped.set()

                async def receive():
                    return await marker

                async def send(answer):
                    sent.append(answer)
                    if outcome in ("reply", "late_cancel"):
                        marker.set_result(dict(frame, meta_cancelled=outcome == "late_cancel"))

                port.reply = reply
                work = asyncio.create_task(port.exchange(frame, receive, send))
                try:
                    async with asyncio.timeout(3):
                        await entered.wait()
                        if outcome == "caller_stop":
                            work.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await work
                            self.assertFalse(sent)
                        elif outcome in ("early_ack", "wrong_seq"):
                            marker.set_result(dict(frame, seq=2 if outcome == "wrong_seq" else 1,
                                                   meta_cancelled=outcome != "early_ack"))
                            with self.assertRaises(ExceptionGroup) as error:
                                await work
                            self.assertIsInstance(error.exception.exceptions[0], ValueError)
                            self.assertFalse(sent)
                        elif outcome == "cancel":
                            marker.set_result(dict(frame, meta_cancelled=True))
                            await work
                            self.assertEqual(sent, [dict(frame, error="cancelled")])
                        else:
                            await work
                            self.assertEqual(sent, [{"result": "value"}])
                        self.assertTrue(stopped.is_set())
                finally:
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)

    async def test_dependency_stop_does_not_swallow_caller_cancellation(self):
        transport = self.service_transport()

        for cancelled in ("provider", "caller", "generation"):
            with self.subTest(cancelled=cancelled):
                entered = asyncio.Event()
                provider = asyncio.get_running_loop().create_future()

                async def invoke(parent, ref, payload):
                    self.assertEqual(ref, ("sayu_loader/notebook", "lookup"))
                    entered.set()
                    return await provider

                module = SimpleNamespace(
                    revision=1, generation=object(), key="reader",
                    service_reads={("Notebook", "lookup"): ("notebook", "lookup")},
                )
                caller = SimpleNamespace(invocation_id="request", capability_id="direct",
                                         module_id="sayu_loader/reader")
                scope = SimpleNamespace(invocation=caller, dependencies=SimpleNamespace(invoke=invoke))
                channel = transport.ServiceReads(module, scope)
                frame = dict(meta_read=["Notebook", "lookup"], invocation=channel.nonce, seq=1, payload={})
                work = asyncio.create_task(channel.reply(frame))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    if cancelled == "caller":
                        work.cancel()
                    else:
                        if cancelled == "generation":
                            module.revision += 1
                        provider.cancel()
                    if cancelled == "provider":
                        self.assertEqual(await work, dict(invocation=channel.nonce, seq=1, error="disconnected"))
                    else:
                        with self.assertRaises(asyncio.CancelledError):
                            await work
                    self.assertFalse(transport._pending)
                finally:
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)

    async def test_start_uses_the_current_runtime_binding(self):
        host = load_plugins({"probe": ("Plugin0Factory", {"direct": "owner"})})
        module = await host.Plugin0Factory().create(None)
        host.runtime.WORKERS = {"probe": ("temporary",)}
        launch = AsyncMock(side_effect=RuntimeError("stop before spawn"))
        with patch.object(module, "_launch", launch), self.assertRaisesRegex(
            RuntimeError, "stop before spawn"
        ):
            await module.start()
        launch.assert_awaited_once_with(("temporary",))

    def test_invalid_audience_and_factory_collisions_rejected(self):
        for operation, audience in (
            ("query", "unknown"), ("direct", "public"),
            ("account", "public"), ("account_remote", "public"),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                load_plugins({"probe": ("Plugin0Factory", {operation: audience})})
        definition = ("Plugin0Factory", {"direct": "owner"})
        with self.assertRaises(ValueError):
            load_plugins({"one": definition, "two": definition})
        with self.assertRaises(ValueError):
            load_plugins({"probe": ("Factory", {"direct": "owner"})})


class SubjectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        package = fixture_package("subjects_fixture", adapter(()).ygl)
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


class PluginDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profile = SimpleNamespace(OWNER_WRITES=("direct",), MODULE_ROUTE="independent", OFFLINE=True)
        self.event = dict(
            actor_id="actor", adapter_id="adapter", message_id="message", conversation_kind="direct"
        )
        self.request = dict(
            event=self.event, owner_action=True, private_image=True, capability_id="direct",
            player_invocation="0" * 32,
        )

    async def test_direct_reply_has_no_player_or_account_authority(self):
        with delivery_scope(self.profile, self.request, player_write=self.fail):
            owner = _current.get()
            self.assertTrue(owner.preferences and owner.uid_read and owner.uid_write)
            self.assertIsNone(owner.subscription_event)
            self.assertIsNotNone(current_reply())
            self.assertFalse(has_player_lease())
            with self.assertRaises(Unsupported):
                require_account_owner("adapter", "actor")
        self.assertFalse(owner.active)
        self.assertIsNone(_current.get())
        self.assertIsNone(current_reply())

    async def test_private_image_and_player_nonce_cannot_promote_a_request(self):
        for changes in (
            dict(capability_id="account"), dict(capability_id=FORM_CAPABILITY),
            dict(owner_action=False), dict(private_image=False),
            dict(event=dict(self.event, group_id="group")),
            dict(event=dict(self.event, conversation_kind="group")),
            dict(event=dict(self.event, actor_id="")), dict(event=dict(self.event, adapter_id="")),
        ):
            with self.subTest(changes=changes), delivery_scope(
                self.profile, self.request | changes, player_write=self.fail
            ):
                owner = _current.get()
                self.assertFalse(owner.preferences or owner.uid_read or owner.uid_write or owner.account_records)
                self.assertIsNone(current_reply())
                self.assertFalse(has_player_lease())

    async def test_disabled_and_explicit_account_profiles(self):
        for disabled in (False, ()):
            self.profile.OWNER_WRITES = disabled
            with self.subTest(disabled=disabled), delivery_scope(self.profile, self.request):
                self.assertFalse(_current.get().uid_read)
                self.assertIsNone(current_reply())
        self.profile.OWNER_WRITES = ("account", FORM_CAPABILITY)
        with self.assertRaises(Unsupported), delivery_scope(
            self.profile, dict(self.request, capability_id=FORM_CAPABILITY)
        ):
            self.fail("unmapped account form admitted")
        request = dict(self.request, capability_id="account")
        with delivery_scope(self.profile, request, player_write=self.fail):
            require_account_owner("adapter", "actor")
            self.assertTrue(has_player_lease())
            with self.assertRaises(Unsupported):
                require_account_owner("adapter", "another")
        self.assertFalse(has_player_lease())
