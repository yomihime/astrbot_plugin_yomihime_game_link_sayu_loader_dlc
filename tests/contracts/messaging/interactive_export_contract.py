"""Controlled adapter for the original XutheringWavesUID export handler, with no external reads."""

import asyncio
import base64
import json
from pathlib import Path
import sys

from contracts.mys.fixture_role_ids import PRIMARY_ROLE
from contracts.mys.mys_package_session_fixture import handler_trace


class Exchange:
    def __init__(self, actor, answer):
        self.actor = actor
        self.answer = answer
        self.ready = asyncio.Event()
        self.frames = []

    def capture(self, kind, recipient, parts):
        assert kind == "direct" and recipient == self.actor
        self.frames.append(parts)
        self.ready.set()

    async def followup(self, frame):
        await asyncio.wait_for(self.ready.wait(), 8)
        return json.dumps({
            **frame, "msg_id": frame["msg_id"] + "-reply",
            "content": [{"type": "text", "data": self.answer}],
        }).encode()

    async def run(self, worker, request):
        from plugin_interaction import Conversation
        from target_transport import BoundTarget

        event = request["event"]

        async def emit(parts):
            self.capture("direct", self.actor, parts)

        conversation = Conversation(
            BoundTarget("direct", self.actor, emit), adapter=event["adapter_id"],
            actor=self.actor, receiver=event["bot_self_id"], message_id=event["message_id"], files=True,
        )
        job = asyncio.create_task(worker.handle(request, conversation=conversation))
        try:
            if self.answer is not None:
                raw = await self.followup({
                    "bot_id": event["adapter_id"], "bot_self_id": event["bot_self_id"],
                    "user_id": self.actor, "user_type": "direct", "group_id": "", "user_pm": 6,
                    "msg_id": event["message_id"],
                })
                conversation.accept(raw)
            assert await job == {"handled_no_output": True}
            assert conversation.closed and not conversation.waiters.instances
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    def observed(self, role, records):
        result = []
        for frame in self.frames:
            (part,) = frame
            if part["type"] == "text":
                result.append(part["data"])
                continue
            assert part["type"] == "file"
            name, encoded = part["data"].split("|", 1)
            assert name == f"export_{role}.json"
            raw = base64.b64decode(encoded, validate=True)
            doc = json.loads(raw)
            assert raw == json.dumps(doc, ensure_ascii=False, indent=4).encode()
            info = doc["info"]
            assert info.pop("export_time") and isinstance(info.pop("export_timestamp"), int)
            assert info["uid"] == role and info["version"] == "v2.0"
            assert doc["list"] == records
            result.append(dict(name=name, payload=doc))
        return result


async def exercise(send, hits):
    from gsuid_core.sv import SV

    # A self-owned service exercises the same adapter path as the original
    # package. No pushes into the Bot's queues or substitutes for receive_resp.
    service = SV("contract-dialogue", area="DIRECT")
    observations = []

    @service.on_fullmatch("contract-dialogue", prefix=False, block=True)
    async def ask(bot, ev):
        answer = await bot.receive_resp("question", timeout=6)
        observations.append([answer.text, answer.user_id, answer.bot_id, answer.bot_self_id,
                             answer.user_pm, answer.msg_id, answer is bot.ev,
                             bot.receive_tag, bot.mutiply_tag])
        await bot.send("answer=" + answer.text)

    adapter = "onebot"
    role = "6" + PRIMARY_ROLE[1:]  # international region reads local history only
    await send("A", "ww绑定" + role, 0, adapter, bot_self_id="fixture")
    (module,) = [v for k, v in sys.modules.items() if k.endswith(".wutheringwaves_gachalog.get_gachalogs")]
    folder = module.PLAYER_PATH / role
    assert folder.resolve().is_relative_to(Path.cwd())
    results = {}
    records = [{"id": "42", "name": "测试"}, {"id": "43", "name": "fixture"}]
    for number, (name, actor, answer) in enumerate((
        ("empty", "A", None), ("export", "A", None), ("unbound", "B", None),
        ("question", "A", "chosen"),
    ), 1):
        if name == "export":
            (folder / "gacha_logs.json").write_text(json.dumps({"data": {"fixture": records}}), "utf8")
        exchange = Exchange(actor, answer)
        traced = []
        hits.clear()
        command = "contract-dialogue" if answer else "ww导出抽卡记录"
        with handler_trace(traced, extra=("send_export_gacha_info", "export_gachalogs", "ask")):
            await asyncio.wait_for(send(actor, command, number, adapter,
                                        bot_self_id="fixture", exchange=exchange), 20)
        parts = exchange.observed(role, records)
        assert not hits, name
        expected = ["ask"] if answer else ["send_export_gacha_info"]
        if name in ("empty", "export"):
            expected.append("export_gachalogs")
        assert [h.rsplit(".", 1)[1] for h in traced] == expected, name
        if name == "unbound":
            assert len(parts) == 1 and "绑定" in parts[0]
        elif name == "empty":
            assert len(parts) == 1 and "失败" in parts[0]
        elif name == "export":
            assert len(parts) == 2 and isinstance(parts[0], dict) and "成功" in parts[1]
        else:
            assert parts == ["question", "answer=chosen"]
            assert observations == [[answer, actor, adapter, "fixture", 6, "4-reply", True, False, False]]
        results[name] = dict(handlers=expected, parts=parts)
    return dict(cases=results, replies=observations)


def compare(native, loader, spec, reference):
    for receipt, final in ((native, "shutdown"), (loader, "PluginRuntime.stop")):
        assert receipt["reference"] == reference and receipt["commit"] == spec["commit"]
        assert receipt["snapshot"] == spec["snapshot_sha256"]
        life = receipt["lifecycle"]
        assert life["finished"][-1] == final and life["scheduler_started"] and life["scheduler_stopped"]
        assert not life.get("failed_modules")
        assert not life.get("failed_hook_phases")
        assert set(receipt["dialogues"]["cases"]) == {"empty", "export", "unbound", "question"}
    assert native["manifest_blobs"] == native["verified_blobs"] > 0
    # Preserve the unrelated optional calculator failure in the comparison.
    imports = native["lifecycle"].get("import_errors", [])
    assert all(e["type"] == "ModuleNotFoundError" and e["dependency"].endswith(
        ".utils.waves_build.wuwacalc"
    ) for e in imports)
    assert native["dialogues"] == loader["dialogues"]
    return dict(status="matched", worker_sha256=loader["worker_sha256"], reference=reference,
                snapshot=spec["snapshot_sha256"], native_imports=imports, cases=list(native["dialogues"]["cases"]))
