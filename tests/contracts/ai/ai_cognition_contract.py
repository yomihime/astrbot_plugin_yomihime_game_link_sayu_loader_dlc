"""Exercise native and built private AI cognition reads in separate offline processes."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.paired_worker import compare  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


async def exercise(side, worker):
    sys.addaudithook(offline)
    from contracts.ai.ai_cognition_cases import Context, check_cognition, denied, event

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core.utils.database import base_models as base

        assert base._db_type == "sqlite" and Path(base.db_url).resolve().is_relative_to(Path.cwd())
        await base.init_database()
        try:
            return await check_cognition(None)
        finally:
            await base.engine.dispose()
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "CognitionProbe").mkdir(parents=True)
    (source / "CognitionProbe/__init__.py").touch()
    sayu_compat.install("CognitionProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "CognitionProbe")
    from service_settings import management_scope

    try:
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        report = await check_cognition(runtime)
        from gsuid_core.ai_core.buildin_tools import lookup_person_memory, search_cognition
        from gsuid_core.ai_core.models import ToolContext
        from plugin_bindings import binding_scope
        ctx = Context(ToolContext(ev=event()))
    finally:
        await runtime.stop()
    with binding_scope("123", "test", True):
        await denied(search_cognition(ctx, "mint", kinds="self_note"))
        await denied(lookup_person_memory(ctx, "me"))
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
