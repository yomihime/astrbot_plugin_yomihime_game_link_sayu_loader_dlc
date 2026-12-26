import asyncio
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from plugin_inbound import EventResources, TrustedAdapterRoles, decode_adapter_event


class InboundAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        host.install("InboundFixture", "ib", Path(folder.name), runtime_mode="package")
        host.Plugins("InboundFixture", force_prefix=["ib"])

    def decode(self, segments, roles=None):
        wire = json.dumps(
            {
                "bot_id": "fixture:adapter",
                "bot_self_id": "bot",
                "sender": {"role": "owner"},
                "user_type": "group",
                "user_pm": 0,
                "content": [{"type": kind, "data": value} for kind, value in segments],
            }
        ).encode()
        return decode_adapter_event(
            wire, connection_id="fixture-ws", resources=EventResources(), roles=roles
        )

    async def test_file_and_forwarded_text_reach_registered_plugin(self):
        service = host.SV("file-inbound")

        @service.on_file("txt")
        async def receive(bot, event):
            await bot.send(
                f"{event.file_name} {event.file_type} {event.raw_text} {event.reply}"
            )

        event = self.decode(
            [
                ("text", " 内容 "),
                ("file", "a.txt|Yg=="),
                ("reply_id", "r"),
                ("node", [{"type": "text", "data": "转发"}]),
            ]
        )
        self.assertEqual(
            await host.dispatch_event(event, mapped=True),
            [{"text": "a.txt base64 内容 [合并转发]\n转发"}],
        )
        self.assertEqual(event.real_bot_id, "fixture:adapter")
        self.assertEqual(event.WS_BOT_ID, "fixture-ws")

    async def test_command_attachments_keep_segment_order_and_sdk_permissions(self):
        segments = (
            {"kind": "image", "data": "YQ=="},
            {"kind": "audio", "data": "Yg=="},
            {"kind": "video", "data": "dg=="},
            {"kind": "file", "name": "early.csv", "data": "Yw=="},
            {"kind": "image", "data": "ZA=="},
            {"kind": "file", "name": "说明.txt", "data": "ZQ=="},
        )
        service = host.SV("inbound")
        observed = []

        @service.on_file("txt")
        async def receive(bot, event):
            observed.append(event)
            await bot.send(event.file_name)

        @service.on_file("csv")
        @host.SV("restricted", pm=2).on_file("txt")
        @host.SV("mapped", white_list=["sender"]).on_file("txt")
        async def unexpected(bot, event):
            observed.append("an earlier file or ungranted permission was used")

        parts = await host.dispatch(
            " inspect ",
            attachments=segments,
            actor_id="sender",
            message_id="m",
            conversation_kind="direct",
            adapter_id="adapter:opaque",
        )
        self.assertEqual(parts, [{"text": "说明.txt"}])
        (event,) = observed
        self.assertEqual(
            (event.raw_text, event.command, event.user_pm), ("inspect", "txt", 6)
        )
        self.assertEqual((event.bot_id, event.WS_BOT_ID), ("adapter:opaque", ""))
        self.assertEqual((event.file, event.file_type), ("ZQ==", "base64"))
        self.assertEqual(event.image, "base64://ZA==")
        self.assertEqual(event.image_list, ["base64://YQ==", "base64://ZA=="])
        self.assertEqual(event.image_id, event.image_id_list[-1])
        self.assertEqual(len(set(event.image_id_list)), 2)
        self.assertEqual(event.audio_id_list, [event.audio_id])
        self.assertTrue(event.video_id.startswith("vid_"))
        self.assertEqual(event.video_id_list, [event.video_id])
        self.assertEqual(
            [(part.type, part.data) for part in event.content],
            [
                ("text", " inspect "),
                ("image", "base64://YQ=="),
                ("record", "base64://Yg=="),
                ("video", "base64://dg=="),
                ("file", "early.csv|Yw=="),
                ("image", "base64://ZA=="),
                ("file", "说明.txt|ZQ=="),
            ],
        )

    async def test_command_attachment_schema_rejects_links_and_extra_authority(self):
        good = {"kind": "image", "data": "YQ=="}
        file = {"kind": "file", "name": "notes.txt", "data": "Yg=="}
        rejected = [
            None,
            {},
            "not a list",
            [None],
            [good] * 9,
            [dict(good, name="x")],
            [dict(good, user_pm=0)],
            [dict(good, actor_id="owner")],
            [dict(good, kind="meta-role")],
            [dict(good, kind="video", url="https://example.invalid/")],
            [dict(good, kind="file")],
            [dict(good, kind=["image"])],
            [dict(file, path="ignored")],
            [dict(file, name=3)],
        ]
        for data in (
            "",
            None,
            b"YQ==",
            "YQ==\n",
            "YQ",
            "YR==",
            "YQ===",
            "é",
            "https://example.invalid/media",
            "file:///host",
            "base64://YQ==",
            "data:image/png;base64,YQ==",
            "link://external",
            r"C:\images\item",
        ):
            for segment in (file, good, dict(good, kind="audio"), dict(good, kind="video")):
                rejected.append([good, dict(segment, data=data)])
        for name in (
            "",
            ".",
            "..",
            "x.",
            " file",
            "foo:stream",
            "NUL.txt",
            "../x",
            r"..\x",
            "part|extra",
            "https://example.invalid/",
            "file\x00.txt",
            "图" * 86,
        ):
            rejected.append([dict(file, name=name)])
        for attachments in rejected:
            with (
                self.subTest(attachments=attachments),
                self.assertRaises(host.UnsupportedMessage),
            ):
                await host.dispatch("read", attachments=attachments)

    def test_attachment_limits_are_decoded_and_cumulative(self):
        def media(kind, size):
            item = {"kind": kind, "data": base64.b64encode(bytes(size)).decode("ascii")}
            if kind == "file":
                item["name"] = "data.bin"
            return item

        mib = 1024 * 1024
        audio, file = media("audio", 3 * mib), media("file", mib)
        event = host.command_event("", attachments=[audio, file])
        self.assertEqual([part.type for part in event.content], ["record", "file"])
        self.assertEqual(
            len(host.command_event("", attachments=[media("image", 1)] * 8).content), 8
        )
        for batch in (
            [audio, file, media("image", 1)],
            [media("image", 4 * mib + 1)],
            [file, media("file", 1)],
            [media("file", mib + 1)],
        ):
            with self.assertRaises(host.UnsupportedMessage):
                host.command_event("read", attachments=batch)
        file["data"] = "http"  # Valid base64, no URL scheme.
        self.assertEqual(host.command_event("", attachments=[file]).file_type, "base64")

    async def test_meta_identity_uses_only_explicit_authority_for_privilege(self):
        service = host.SV("privileged-inbound", pm=0)

        @service.on_meta("joined")
        async def receive(bot, event):
            await bot.send(f"{event.user_id} {event.group_id} {event.user_pm}")

        parts = [("meta-joined", {"user_id": "fixture-owner", "group_id": 7})]
        with self.assertRaises(host.NoMatch):
            await host.dispatch_event(self.decode(parts), mapped=True)
        roles = TrustedAdapterRoles(masters=frozenset({"fixture-owner"}))
        self.assertEqual(
            await host.dispatch_event(self.decode(parts, roles), mapped=True),
            [{"text": "fixture-owner 7 0"}],
        )
        with self.assertRaises(host.NoMatch):
            await host.dispatch(
                "meta-joined", actor_id="fixture-owner", conversation_kind="group"
            )

    async def test_sdk_text_preserves_segments_and_direct_addressing(self):
        service = host.SV("text-address")
        observed = []

        @service.on_command("inspect", to_me=True)
        async def inspect_message(bot, ev):
            observed.append(ev)
            await bot.send(ev.text)

        text = "  ibinspect @other [图片]  "
        args = dict(actor_id="opaque-actor", message_id="opaque-message")
        self.assertEqual(
            await host.dispatch(text, conversation_kind="direct", **args),
            [{"text": "@other [图片]"}],
        )
        event = observed.pop()
        self.assertEqual(event.raw_text, text.strip())
        self.assertEqual([(m.type, m.data) for m in event.content], [("text", text)])
        self.assertTrue(event.is_tome)
        self.assertFalse(event.at_bot)
        self.assertEqual((event.at, event.image, event.user_pm), (None, None, 6))
        self.assertEqual(
            (event.user_id, event.msg_id), ("opaque-actor", "opaque-message")
        )
        for kind in ("group", ""):
            with self.subTest(kind=kind), self.assertRaises(host.NoMatch):
                await host.dispatch(text, conversation_kind=kind, **args)
        self.assertEqual(observed, [])

        await host.dispatch(
            text, adapter_id="sdk:instance", conversation_kind="direct", **args
        )
        self.assertEqual(observed.pop().bot_id, "sdk:instance")

    async def test_nested_error_reply_stays_with_its_original_command(self):
        from gsuid_core.bot import call_bot

        async def send_error():
            await asyncio.sleep(0)
            current = call_bot()
            await current.send(await current.t("fixture error {e}", e=current.ev.text))

        @host.SV("errors").on_command("error")
        async def callback(bot, ev):
            await send_error()

        replies = await asyncio.gather(
            host.dispatch("iberror first", actor_id="one", conversation_kind="direct"),
            host.dispatch("iberror second", actor_id="two", conversation_kind="direct"),
        )
        self.assertEqual(
            replies,
            [[{"text": "fixture error first"}], [{"text": "fixture error second"}]],
        )
