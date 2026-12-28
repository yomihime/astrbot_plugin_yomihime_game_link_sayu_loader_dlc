"""Compare the pinned AST checker and Loader views on synthetic private plugins."""

from pathlib import Path
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

PLUGIN = "RuntimeProbe"
SINGLE = "StandaloneProbe"


def _denied(func, *args, **kwargs):
    from port_errors import Unsupported

    try:
        func(*args, **kwargs)
    except Unsupported:
        return
    raise AssertionError(f"unexpected authority for {func.__name__}")


async def probe(plugin_name):
    from gsuid_core.data_store import get_res_path
    from gsuid_core.runtime_bridge import isolation_check as checker, state
    from gsuid_core.runtime_bridge.supervisor import PluginSupervisor, get_plugin_supervisor

    supervisor = get_plugin_supervisor()
    supervisor.set_force_in_process(True)
    assert supervisor.force_in_process and PluginSupervisor().force_in_process
    assert not supervisor.is_plugin_isolated(plugin_name) and not supervisor.should_boot_isolated(plugin_name)

    private = get_res_path(plugin_name)
    root, builtin = private / "samples", private / "builtin"
    (builtin / "local").mkdir(parents=True)
    cases = {
        "clean": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from gsuid_core.ai_core import hooks",
        "adapter": "from gsuid_core.bot import _Bot",
        "thread": "from threading import Thread\ndef f(): Thread(target=lambda: None)",
        "patch": "from gsuid_core import segment\nsegment.MessageSegment = None",
        "rm": "from gsuid_core.utils.resource_manager import RM\nRM.peek('item')",
        "cross": "from ..other import item",
        "other": "item = 1",
        "invalid": "invalid (",
        "broken": "",
        "consumer": "import alias",
        "meta1": "import meta2",
        "meta2": "",
    }
    for name, body in cases.items():
        (root / name).mkdir(parents=True)
        (root / name / "__init__.py").write_text(body, encoding="utf8")
    (root / "broken/pyproject.toml").write_text("[incomplete", encoding="utf8")
    (root / "meta1/pyproject.toml").write_text('[tool.gsuid]\nkind = "meta"\nprovides = "alias"', encoding="utf8")
    (root / "meta2/__meta_plugin__.py").touch()
    roots = dict(plugins_root=root, buildin_root=builtin)
    reports = checker.check_all_plugins_isolation(**roots)
    assert reports["clean"]["can_isolate"]
    assert reports["cross"]["verdict"] == "FORBIDDEN_CROSS_PLUGIN"
    assert reports["thread"]["verdict"] == "COMPATIBLE_WARN_HOT_MIGRATE"
    assert reports["broken"]["diagnostics"][0]["code"] == "B_INVALID_MANIFEST"
    dependencies = checker.get_required_stateless_meta_plugins("consumer", plugins_root=root)
    assert dependencies == ["meta1", "meta2"]
    initial = state.read_plugin_runtime_config(plugin_name)
    state.write_plugin_runtime_config(plugin_name, runtime_mode="in_process", max_memory_mb=-1,
                                      auto_restart=False, concurrency=0)
    assert state.read_plugin_runtime_config(plugin_name) == ("in_process", 0, False, 1)
    return {
        "in_process": supervisor.force_in_process,
        "reports": reports,
        "dependencies": dependencies,
        "initial": initial,
        "updated": state.read_plugin_runtime_config(plugin_name),
        "info": state.build_runtime_info_from_report(plugin_name, reports["cross"]),
        "key": state.normalize_plugin_key("插 件-A乙"),
        "boolean": [state.coerce_bool_value(v) for v in ("off", "on", "", 0, "null", True)],
        "time": [state.parse_time_pair(v) for v in (("7", "15"), [True, 1], None)],
    }


def standalone_config(name):
    """A disk entry supplies one AST report but two possible configuration keys."""
    from gsuid_core.config import PluginConfigStore, plugin_config_store
    from gsuid_core.runtime_bridge import isolation_check, state

    filename = name + ".py"
    report = isolation_check.check_all_plugins_isolation()[name]
    assert report["can_isolate"]
    plugin_config_store.set(filename, {"sv": {"keep": {"priority": 7}}})
    state.write_plugin_runtime_config(name, runtime_mode="in_process", concurrency=8)

    def priority(config):
        return config.get("sv", {}).get("keep", {}).get("priority")

    def stored():
        other = PluginConfigStore()
        return [priority(other.get(key)) for key in (name, filename)]

    before = stored()
    assert before == [None, None]
    assert priority(plugin_config_store.get(filename)) == 7
    assert state.read_plugin_runtime_config(name)[3] == 8
    assert state.read_plugin_runtime_config(filename)[3] == 16
    plugin_config_store.save_dirty()
    after = stored()
    assert after == [None, 7]
    state.write_plugin_runtime_config(filename, runtime_mode="in_process", concurrency=6)
    assert stored() == after
    assert state.read_plugin_runtime_config(name)[3] == 8
    assert state.read_plugin_runtime_config(filename)[3] == 6
    reopened = PluginConfigStore()
    persisted = [reopened.get(key)["worker_concurrency"] for key in (name, filename)]
    assert persisted == [8, 6]
    return {
        "persisted": persisted,
        "report": report,
        "before": before,
        "after": after,
        "runtime": [state.read_plugin_runtime_config(key) for key in (name, filename)],
    }


async def _loader(root, *, single):
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    name = SINGLE if single else PLUGIN
    source, data = root / "source", root / "data"
    entry = source / (name + ".py" if single else name + "/__init__.py")
    entry.parent.mkdir(parents=True)
    entry.write_text("from gsuid_core.sv import SV", encoding="utf8")
    sibling = source / "out_of_scope.py"
    sibling.write_text("invalid (", encoding="utf8")
    if not single:
        (source / (name + ".py")).write_text("invalid (", encoding="utf8")
    sayu_compat.install(name, "", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        runtime.install(source, name)
    from gsuid_core.runtime_bridge import isolation_check as checker, state
    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    try:
        supervisor = get_plugin_supervisor()
        reports = checker.check_all_plugins_isolation()
        assert list(reports) == [name] and reports[name]["can_isolate"]
        assert supervisor.get_isolation_report(name.lower()) == reports[name]
        assert state.is_force_in_process()
        assert supervisor.force_in_process
        _denied(supervisor.set_force_in_process, False)
        _denied(state.set_force_in_process, False)
        _denied(state.read_plugin_runtime_config, "out_of_scope")
        _denied(state.write_plugin_runtime_config, name, runtime_mode="in_process")
        with management_scope(writable=True):
            _denied(state.write_plugin_runtime_config, name, runtime_mode="isolated")
            result = standalone_config(name) if single else await probe(name)
        info = await state.aget_plugin_runtime_info_lazy(name)
        assert info == supervisor.get_plugin_runtime_info(name)
        assert not info["can_isolate"] and info["active_runtime_mode"] == "in_process"
        assert info["worker_status"] is None
        if single:
            assert await state.aget_plugin_runtime_info_lazy(entry.name) == info
            _denied(state.read_plugin_runtime_config, entry.name + ".py")
        else:
            _denied(state.read_plugin_runtime_config, name + ".py")
        for path in (root, source / name, data / "resources", data / "resources" / name / ".." / "other"):
            _denied(checker.check_all_plugins_isolation, plugins_root=path)
            _denied(checker.check_all_plugins_isolation, buildin_root=path)
            _denied(checker.get_required_stateless_meta_plugins, name, plugins_root=path)
        entry.write_text("from gsuid_core.bot import _Bot", encoding="utf8")
        supervisor.invalidate_isolation_cache()
        assert not supervisor.get_isolation_report(name)["can_isolate"]
        if not single:
            (entry.parent / "link.py").hardlink_to(sibling)
            _denied(checker.check_all_plugins_isolation)
    finally:
        await runtime.stop()
    _denied(state.read_plugin_runtime_config, name)
    _denied(checker.check_all_plugins_isolation)
    _denied(type(supervisor))
    _denied(getattr, supervisor, "force_in_process")
    return result


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.runtime_bridge.isolation_check import PLUGINS_PATH

        assert PLUGINS_PATH.resolve().is_relative_to(root)
        PLUGINS_PATH.mkdir(exist_ok=True, parents=True)
        (PLUGINS_PATH / (SINGLE + ".py")).write_text("from gsuid_core.sv import SV", encoding="utf8")
        result = await probe(PLUGIN)
        result["single"] = standalone_config(SINGLE)
        return result
    sys.path.insert(0, str(worker))
    result = await _loader(root / "directory", single=False)
    result["single"] = await _loader(root / "single", single=True)
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
