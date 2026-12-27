"""Compare local command plans, rejections, receipt helpers and plugin diagnostics."""

import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from native_contract import offline  # noqa: E402


def probes(script="scripts/ai_command_contract.py"):
    return (
        ("ai_core.command_exec", script, "init_command_exec"),
        ("ai_core.command_exec.policy", script, (
            "SimpleCommand CommandPlan Decision analyze decide format_command_result"
        )),
        ("ai_core.command_exec.executor", script, "ExecResult clip get_sandbox_dir resolve_cwd run_argv run_resolved"),
        ("ai_core.command_exec.models", script, (
            "command_exec_config cfg_get cfg_bool cfg_int cfg_str cfg_str_list cfg_dict_str_list audit_log "
            "AICommandAudit AICommandAudit.add AICommandAudit.finish AICommandAudit.delete_expired cleanup_expired_audit"
        )),
        ("ai_core.command_exec.tools", script, "run_command check_command_available"),
        ("ai_core.buildin_tools.run_code", script, "run_code"),
        ("ai_core.monty_exec", script, "execute_script"),
        ("ai_core.buildin_tools.self_info", script, "get_core_runtime_info"),
        ("ai_core.command_aside.policy", script, (
            "aside_blocks_tools aside_extra_tools bind_tool_policy restore_tool_policy"
        )),
        ("ai_core.command_aside.runner", script, (
            "AsideSettings AsideSettings.probability comment_this_time load_aside_settings raw_receipt_text "
            "apply_aside command_with_aside"
        )),
        ("ai_core.command_aside.recall", script, (
            "skeleton_receipt lookup_advice save_advice migrate_legacy_items"
        )),
        ("ai_core.command_aside.plugin_read", script, (
            "path_excluded iter_plugin_text_files plugin_anchor make_plugin_source_tool resolve_plugin_file"
        )),
        ("ai_core.command_aside.source_lookup", script, "receipt_needles command_stems find_receipt_excerpts"),
    )


@contextmanager
def refused():
    from port_errors import Unsupported

    try:
        yield
    except Unsupported:
        return
    raise AssertionError("private operation unexpectedly succeeded")


@asynccontextmanager
async def native_database():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from gsuid_core.ai_core.command_exec.models import AICommandAudit
    from gsuid_core.utils.database import base_models as db

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with (db.core_db.override_for_test(engine), patch.object(db, "engine", engine),
              patch.object(db, "async_maker", maker)):
            async with engine.begin() as conn:
                await conn.run_sync(AICommandAudit.__table__.create, checkfirst=True)
            yield maker
    finally:
        await engine.dispose()


@dataclass
class Context:
    deps: object


def context(sdk, pm=0):
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event

    deps = ToolContext(ev=Event(user_type="direct", user_id="fixture", bot_id="example", user_pm=pm))
    if sdk:
        from pydantic_ai import RunContext
        from pydantic_ai.usage import RunUsage

        return RunContext(deps=deps, model=None, usage=RunUsage())
    return Context(deps)


async def diagnostic(ctx):
    from gsuid_core.ai_core.buildin_tools import get_core_runtime_info
    from gsuid_core.sv import Plugins, SL
    from gsuid_core.version import __version__

    Plugins("fixture", prefix=["fx"], alias=["fixture-alias"])
    info = await get_core_runtime_info(ctx)
    assert __version__ in info and platform.system() in info and platform.python_version() in info
    assert f"共 {len(SL.plugins)} 个" in info and "已运行时长" in info
    # Native core modules and interpreter versions differ. Compare the real
    # registered plugin and local features, not unrelated built-in plugin counts.
    filtered = await get_core_runtime_info(ctx, "plugins", "fixture-alias")
    assert "fixture" in filtered and "fx" in filtered
    systems = await get_core_runtime_info(ctx, "subsystems")
    assert systems in info and "暂无在线连接" in systems
    skills = await get_core_runtime_info(ctx, "skills")
    return dict(version=__version__, plugins=filtered, subsystems=systems, skills=skills)


async def policies(ctx):
    from gsuid_core.ai_core import command_exec as ce
    from gsuid_core.ai_core.command_exec import executor, models, policy, tools
    from gsuid_core.ai_core.resource import FILE_PATH
    from gsuid_core.ai_core.gate import is_ai_enabled

    assert not is_ai_enabled() and not ce.cfg_get("enable")
    assert not tools._cmd_visible_to_master(ctx)
    await ce.init_command_exec()
    disabled = tools._master_and_enabled(ctx.deps.ev)
    assert not disabled[0]
    assert models.cfg_str("approval_mode") == "smart"
    assert models.cfg_int("enable", 5) == 5 and models.cfg_int("default_timeout") == 60
    assert "echo" in models.cfg_str_list("auto_allow_commands")
    assert isinstance(models.cfg_dict_str_list("provision_mirror_urls"), dict)
    assert executor.get_sandbox_dir() == FILE_PATH
    assert executor.resolve_cwd(None) == (FILE_PATH, None)
    (FILE_PATH / "nested").mkdir()
    assert executor.resolve_cwd("nested") == (FILE_PATH / "nested", None)
    assert executor.resolve_cwd("missing")[0] is None
    results = []
    # These are parser inputs only. The ALLOW and APPROVAL plans never
    # reach the native command entry point.
    for text in ("", "\u202aecho\u202c fixture", "fixture 'alpha beta'", "echo x | example", "echo 'a|b'",
                 'echo "unclosed', "echo ../outside", "echo nested/file", "echo https://example.invalid",
                 "git", "pip install fixture", "shutdown", "python", "unknown_entry"):
        plan = ce.analyze(text)
        assert isinstance(plan, ce.CommandPlan)
        if plan.ok:
            assert isinstance(plan.commands[0], policy.SimpleCommand)
        results.append((asdict(plan), ce.decide(plan)))
    assert {row[1][0] for row in results} == {ce.Decision.DENY, ce.Decision.ALLOW, ce.Decision.APPROVAL}
    assert ce.command_exec_config.set_config("path_arg_policy", "deny")
    assert ce.decide(ce.analyze("echo ../outside"))[0] == ce.Decision.DENY
    assert ce.command_exec_config.set_config("allow_network", False)
    assert ce.decide(ce.analyze("git"))[0] == ce.Decision.DENY
    assert ce.command_exec_config.set_config("approval_mode", "all")
    assert ce.decide(ce.analyze("echo fixture"))[0] == ce.Decision.APPROVAL
    assert ce.command_exec_config.set_config("approval_mode", "smart")
    assert ce.command_exec_config.set_config("enable", True)
    assert tools._cmd_visible_to_master(ctx) and not tools._master_and_enabled(context(False, 6).deps.ev)[0]
    clipped = executor.clip("测试文字" * 10, head=9, tail=6)
    assert "省略" in clipped
    formatted = policy.format_command_result("fixture", ce.ExecResult(clipped, 1, truncated=True))
    return dict(disabled=disabled, enabled=tools._master_and_enabled(ctx.deps.ev), plans=results, formatted=formatted)


async def denial(ctx, maker):
    from sqlalchemy import select
    from gsuid_core.ai_core import command_exec as ce
    from gsuid_core.ai_core.buildin_tools import run_command, check_command_available, run_code
    from gsuid_core.ai_core.command_exec import models, tools
    from gsuid_core.ai_core.monty_exec import execute_script

    assert run_command is tools.run_command and check_command_available is tools.check_command_available
    assert list(inspect.signature(check_command_available).parameters) == ["ctx", "name"]
    assert tools._master_and_enabled(ctx.deps.ev)[0] and models.cfg_bool("audit_enabled")
    empty = await run_code(ctx, "  ")
    oversized = await execute_script(ctx, "x" * 12001)
    bad_origin = await run_code(ctx, "", source_seq=3)
    assert "空" in empty and "12000" in oversized and bad_origin != empty
    denied = []
    for command in ("", "fixture private_argument | other"):
        plan = ce.analyze(command)
        decision, reason = ce.decide(plan)
        assert not plan.ok and decision is ce.Decision.DENY
        answer = await run_command(ctx, command)
        assert reason in answer
        denied.append(answer)
    audit = models.AICommandAudit

    @asynccontextmanager
    async def records():
        if maker:
            async with maker() as db:
                yield db
        else:
            from plugin_ai.store import state_session

            async with state_session(audit, partition="ai-command") as db:
                yield db

    async with records() as db:
        rows = (await db.execute(select(audit).order_by(audit.id))).scalars().all()
        assert len(rows) == 2 and all(row.status == "denied" and row.returncode is None for row in rows)
        if not maker:
            assert all(not row.raw_command and row.argv_json == "[]" and not row.reason and not row.findings
                       and not row.operator_user_id and not row.session_id and not row.bot_id for row in rows)
        state = [(row.status, row.risk, row.decision, row.action) for row in rows]
        first = rows[0].id
    await audit.finish(first, "denied", None, "")
    await audit.add(operator_user_id="fixture", bot_id="example", decision="deny", status="denied", created_at=1)
    assert await models.cleanup_expired_audit() == 1
    assert await audit.delete_expired(0) == 0
    return dict(denials=denied, state=state, validation=[empty, oversized, bad_origin])


async def source_files(root, ctx, sdk):
    from gsuid_core.ai_core.command_aside import plugin_read as reader, source_lookup as source

    root.mkdir(parents=True)
    receipt = "请先完成数据登记"
    (root / "sample.py").write_text(f'# {receipt}\n', encoding="utf-8")
    (root / "manual.md").write_text("手册", encoding="utf-8")
    (root / "extra.bin").write_bytes(b"unused")
    (root / "data").mkdir()
    (root / "data" / "hidden.py").write_text("# hidden", encoding="utf-8")
    assert reader.plugin_anchor(source_files) is None
    assert reader.path_excluded(("data", "hidden.py"))
    assert reader.resolve_plugin_file(root, "sample.py") == root / "sample.py"
    for invalid in ("data/hidden.py", "extra.bin", "../far.py", ".hidden.py", ""):
        assert reader.resolve_plugin_file(root, invalid) is None
    found = sorted(reader.iter_plugin_text_files(root))
    assert [rel for rel, _ in found] == ["manual.md", "sample.py"]
    snippets = source.find_receipt_excerpts(root, receipt, "manual.md")
    assert {name for name, _ in snippets} == {"sample.py", "manual.md"}
    snippets = source.find_receipt_excerpts(root, receipt, "data/hidden.py")
    assert [name for name, _ in snippets] == ["sample.py"]
    nested = root / "feature"
    nested.mkdir()
    (nested / "handler.py").write_text("VALUE = 42", encoding="utf8")
    assert reader.resolve_plugin_file(nested, "handler.py") == nested / "handler.py"
    if sdk:
        tool = reader.make_plugin_source_tool(root)
        assert await tool.function(ctx, "manual.md") == "手册"
        assert "hidden" not in await tool.function(ctx, "")
        subpackage = reader.make_plugin_source_tool(nested)
        assert await subpackage.function(ctx, "handler.py") == "VALUE = 42"
    return dict(found=found, snippets=snippets, needles=source.receipt_needles(receipt),
                stems=source.command_stems("请发送[fx库存明细12]"))


def advice():
    from gsuid_core.ai_core.command_aside import recall

    receipt = "未找到记录 1234"
    recall.save_advice("fixture", receipt, "  先核对名称 ", persona_name="local", user_args="first", session_id="chat")
    assert recall.lookup_advice("fixture", receipt, persona_name="local", user_args="first",
                                session_id="chat") == "先核对名称"
    for persona, arg, session in (("other", "first", "chat"), ("local", "second", "chat"),
                                  ("local", "first", "elsewhere")):
        assert not recall.lookup_advice("fixture", receipt, persona_name=persona, user_args=arg, session_id=session)
    recall.save_advice("fixture", "检查说明", "建议")
    assert recall.migrate_legacy_items("local") == 1
    migrated = recall.lookup_advice("fixture", "检查说明", persona_name="local")
    assert migrated == "建议"
    return dict(migrated=migrated, skeleton=recall.skeleton_receipt(receipt))


async def aside(ctx):
    from gsuid_core.ai_core import persona
    from gsuid_core.ai_core.command_aside import command_with_aside, capture, policy, runner
    from gsuid_core.ai_core.persona.config_rules import ASIDE_MODE

    await persona.Persona.get("fixture").save_content("本地归档")
    config = persona.persona_config_manager.get_config("fixture")
    assert config.set_config("ai_mode", [ASIDE_MODE])
    configured = runner.load_aside_settings("fixture")
    assert configured is not None
    settings = runner.AsideSettings(0.0, 0.25, 1.0, False)
    assert settings.probability("text") == 0.25
    assert not runner.comment_this_time("text", settings, 0.5)
    assert runner.comment_this_time("text", settings, 0.5, is_failure=True)
    assert not runner.comment_this_time("image", settings, 0.0, is_failure=True)
    captured = []

    async def observe_reply():
        captured.append(capture.current_command_key())
        capture.note_outbound("   本地回执  ")

    async def failed_reply():
        raise ValueError("fixture")

    event = ctx.deps.ev
    trigger = SimpleNamespace(func=observe_reply, sv=SimpleNamespace(self_plugin_name="fixture"), aside=True)
    outer = capture.bind_command_key("outer")
    try:
        await command_with_aside(observe_reply(), None, event, trigger)
        assert captured == [capture.trigger_command_key(trigger)]
        try:
            await command_with_aside(failed_reply(), None, event, trigger)
        except ValueError as exc:
            assert str(exc) == "fixture"
        else:
            raise AssertionError("command callback error was swallowed")
        assert capture.current_command_key() == "outer"
    finally:
        capture.reset_command_key(outer)
    pieces = [capture.SentPiece("text", "  本地回执  ")]
    assert runner.raw_receipt_text(pieces) == "本地回执"
    assert not await runner.apply_aside(None, None, event, pieces, settings, None, "", 0.5, "fixture")
    token = policy.bind_tool_policy(False, ())
    try:
        assert policy.aside_blocks_tools() and not policy.aside_extra_tools()
        inner = policy.bind_tool_policy(True, ())
        try:
            assert not policy.aside_blocks_tools()
        finally:
            policy.restore_tool_policy(inner)
        assert policy.aside_blocks_tools()
    finally:
        policy.restore_tool_policy(token)
    assert not policy.aside_blocks_tools()
    return dict(probabilities=[configured.probability(key) for key in ("text", "image", "mixed")],
                cooldown=configured.cooldown_seconds, receipt=runner.raw_receipt_text(pieces))


async def boundaries(root, runtime, ctx, sdk):
    from sqlalchemy import select
    from plugin_ai.store import state_session
    from plugin_bindings import binding_scope
    from service_settings import management_scope
    from gsuid_core.ai_core import command_exec as ce
    from gsuid_core.ai_core.buildin_tools import run_command, check_command_available, run_code
    from gsuid_core.ai_core.command_aside import plugin_read, source_lookup, recall
    from gsuid_core.ai_core.command_exec import models, executor

    with refused():
        await run_command(ctx, "")
    with refused():
        await run_code(ctx, "<unavailable>")
    with refused():
        await ce.run_argv([], "", 1, 1)
    with refused():
        await ce.run_resolved(ctx.deps.ev, [], 1)
    with refused():
        executor.build_safe_env()
    with refused():
        executor.resolve_cwd("../outside")
    with management_scope(writable=True):
        assert ce.command_exec_config.set_config("sandbox_dir", "../outside")
        with refused():
            executor.get_sandbox_dir()
        assert ce.command_exec_config.set_config("sandbox_dir", "")
    assert plugin_read.resolve_plugin_file(root, "DATA/hidden.py") is None
    with refused():
        plugin_read.iter_plugin_text_files(root.parent)
    with refused():
        plugin_read.iter_plugin_text_files(root / "data")
    with refused():
        plugin_read.iter_plugin_text_files(root / "feature" / "..")
    with refused():
        plugin_read.iter_plugin_text_files(root, suffixes=frozenset({".bin"}))
    with refused():
        plugin_read.iter_plugin_text_files(root, max_bytes=None)
    with refused():
        source_lookup.find_receipt_excerpts(root.parent, "sample")
    if not sdk:
        with refused():
            plugin_read.make_plugin_source_tool(root)
    else:
        retained = plugin_read.make_plugin_source_tool(root)
        with refused():
            plugin_read.make_plugin_source_tool([root, root.parent])
    # Some Windows sandboxes disallow creating any hard link. Use the real
    # fixture's metadata with only its link count changed.
    stat = Path.stat

    def linked(path, *args, **kwargs):
        result = stat(path, *args, **kwargs)
        if path == root / "manual.md":
            return os.stat_result((*result[:3], 2, *result[4:]))
        return result

    with patch.object(Path, "stat", linked), refused():
        plugin_read.resolve_plugin_file(root, "manual.md")
    with binding_scope("other", "example", True, writable=True):
        with refused():
            await run_command(ctx, "")
        assert not recall.lookup_advice("fixture", "检查说明", persona_name="local")
        async with state_session(models.AICommandAudit, partition="ai-command") as db:
            assert not (await db.execute(select(models.AICommandAudit))).scalars().all()
    with binding_scope("fixture", "example", True):
        with refused():
            await run_command(ctx, "")
        with refused():
            recall.save_advice("fixture", "检查说明", "overwritten")
    with binding_scope("fixture", "example", True, writable=True):
        assert recall.lookup_advice("fixture", "检查说明", persona_name="local") == "建议"
        with refused():
            await run_command(context(sdk, 6), "")
        with refused():
            await run_command(ctx, "fixture")
        with refused():
            await run_command(ctx, "echo fixture")
        with refused():
            await check_command_available(ctx, "fixture")
        with refused():
            await models.AICommandAudit.finish(1, "executed", 0, "")
        with refused():
            await models.AICommandAudit.add(operator_user_id="other", bot_id="example",
                                            status="denied", decision="deny")
    await runtime.stop()
    if sdk:
        with patch("asyncio.to_thread", side_effect=AssertionError("stale source tool started")), refused():
            await retained.function(ctx, "manual.md")
    for operation in (lambda: ce.analyze("fixture"), lambda: models.cfg_get("enable"),
                      lambda: plugin_read.iter_plugin_text_files(root)):
        with refused():
            operation()


async def reopen(data):
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from plugin_bindings import binding_scope
    from plugin_ai.store import state_session
    from sqlalchemy import select

    install("fixture", "", data)
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        from gsuid_core.ai_core.command_exec.models import AICommandAudit
        from gsuid_core.ai_core.command_aside.recall import lookup_advice
        with binding_scope("fixture", "example", True, writable=True):
            assert lookup_advice("fixture", "检查说明", persona_name="local") == "建议"
            async with state_session(AICommandAudit, partition="ai-command") as db:
                records = (await db.execute(select(AICommandAudit))).scalars().all()
                assert len(records) == 2 and all(row.status == "denied" for row in records)
    finally:
        await runtime.stop()


async def paired(root, ctx, sdk, maker):
    return dict(runtime=await diagnostic(ctx), policies=await policies(ctx), denial=await denial(ctx, maker),
                files=await source_files(root, ctx, sdk), advice=advice(), aside=await aside(ctx))


async def observe(kind, archive, sdk):
    sys.addaudithook(offline)
    sys.path.insert(0, str(archive if kind == "loader" else Path.cwd()))
    root = Path.cwd() / "source" / "fixture"
    if kind == "native":
        async with native_database() as maker:
            return await paired(root, context(sdk), sdk, maker)

    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from plugin_bindings import binding_scope
    from service_settings import management_scope

    data = Path.cwd() / "data"
    install("fixture", "", data)
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        ctx = context(sdk)
        from gsuid_core.ai_core.buildin_tools import run_command
        with refused():
            await run_command(ctx, "")
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
            with binding_scope("fixture", "example", True, writable=True):
                result = await paired(root, ctx, sdk, None)
        if not sdk:
            assert "pydantic_ai" not in sys.modules
        await boundaries(root, runtime, ctx, sdk)
        await reopen(data)
        return result
    finally:
        await runtime.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--child", choices=("native", "loader"))
    parser.add_argument("--sdk-tools", action="store_true")
    args = parser.parse_args()
    archive = args.archive.resolve()
    digest = sha256(archive.read_bytes()).hexdigest()
    if digest != args.archive_sha256:
        parser.error("archive hash mismatch")
    if args.child:
        report = asyncio.run(observe(args.child, archive, args.sdk_tools))
    else:
        report = {"reference": COMMIT, "worker_sha256": digest}
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            for kind, exe in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                output = root / (kind + ".json")
                subprocess.run(
                    [str(exe), "-IB", "-X", "utf8", __file__, "--child", kind, "--archive", str(archive),
                     "--archive-sha256", digest, "--output", str(output), *(["--sdk-tools"] if args.sdk_tools else [])],
                    cwd=root / kind, check=True, timeout=120,
                )
                report[kind] = json.loads(output.read_bytes())
        for section, value in report["native"].items():
            assert value == report["loader"][section], section
    args.output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()
