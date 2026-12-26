"""Exercise the update module on an isolated non-Git plugin and a supplied in-memory snapshot."""

from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from time import time
from unittest.mock import patch


async def inspect_plan_changes(plan, store, side):
    """Compare manifest planning on supplied values, without a checkout or transport."""
    from gsuid_core.plugin_registry import PluginDepSpec, PluginManifest
    from gsuid_core.utils.plugins_update import _plugins as updates, install_plan as plans

    raw = {
        "link": "https://fixture.invalid/example/Widget", "kind": "meta", "provides": "widget_api",
        "require_plugins": ["widget_api", {"id": "engine", "min_version": "1.0"}],
        "require_plugin": [{"id": "Engine", "min_version": "2.1"}, "Widget"],
        "recommend_plugins": ["ENGINE", "addon"],
        "recommend_plugin": [{"id": "Addon", "default_checked": False}, "widget_api"],
    }
    required, recommended = plans.parse_store_entry_deps(raw, self_names=frozenset({"widget", "widget_api"}))
    item = plans.build_store_map_from_raw({"Widget": raw})["widget"]
    assert required == item.require_plugins == (PluginDepSpec("engine", min_version="2.1"),)
    assert recommended == item.recommend_plugins == (PluginDepSpec("addon", default_checked=False),)
    assert plans.parse_store_entry_deps({"require_plugin": "x", "recommend_plugins": 3}) == ((), ())

    assert updates.has_post_clone_manifest_delta is plans.has_post_clone_manifest_delta
    planned = replace(plan, required=(replace(plan.required[0], min_version="2.1", provides="engine_api"),))

    def changed(spec, *, optional=False):
        manifest = PluginManifest(recommend_plugins=(spec,)) if optional else PluginManifest(require_plugins=(spec,))
        return plans.has_post_clone_manifest_delta(manifest, planned, store_map=store)

    delta = {
        "alias": changed(PluginDepSpec("ENGINE_API", min_version="2.1")),
        "target": changed(PluginDepSpec(plan.target.id)),
        "upgrade": changed(PluginDepSpec("engine", min_version="2.2")),
        "additional": changed(PluginDepSpec("helper")),
        "invalid": changed(PluginDepSpec("engine", version_error="invalid")),
        "required_again": changed(PluginDepSpec("engine"), optional=True),
        "recommendation": changed(PluginDepSpec("addon"), optional=True),
    }
    assert {key for key, value in delta.items() if value} == {"upgrade", "additional", "invalid", "recommendation"}

    urls = {}
    for host in ("github.com", "cnb.cool", "gitcode.com", "gitlab.invalid", "gitea.invalid", "forgejo.invalid"):
        link = f"https://{host}/example/Widget"
        candidates = [plans._build_raw_pyproject_urls(link, branch, in_store=True)
                      for branch in ("", " main ", " release ")]
        assert candidates[0] == candidates[1]
        assert candidates[2] and all("/release/" in entry for entry in candidates[2])
        order = list(dict.fromkeys(url.split("/")[-2] for url in candidates[0]))
        expected = ["main", "master"] if host.startswith(("gitea.", "forgejo.")) else ["HEAD", "main", "master"]
        assert order == expected
        urls[host] = [candidates[0], candidates[2]]

    # An unknown origin has no native candidate URL. Its store-only result is
    # cached under the same key for 'main' and the default branch.
    with patch.object(plans, "_manifest_cache", {}):
        result = []
        for branch, info in (("main", item), ("", None), ("release", None)):
            _, source, _ = await plans.fetch_remote_manifest(
                item.link, branch, plugin_name=item.id, in_store=True, store_info=info,
            )
            result.append(source)
        assert result == ["store_index", "store_index", "none"]
        if side == "loader":
            from port_errors import Unsupported

            with patch.object(plans.httpx2, "AsyncClient", side_effect=AssertionError("opened a client")):
                try:
                    await plans.fetch_remote_manifest(
                        "https://github.com/example/Widget", "", plugin_name=item.id, in_store=True, store_info=item,
                    )
                except Unsupported:
                    pass
                else:
                    raise AssertionError("a remote manifest requires host authority")
    return dict(required=asdict(required[0]), recommended=asdict(recommended[0]), delta=delta, urls=urls, cache=result)


async def inspect_update_queries(source, name, side):
    from gsuid_core.plugin_registry import plugin_registry as registry
    from gsuid_core.plugin_registry import source as origins
    from gsuid_core.plugin_registry.models import PluginGitMeta
    from gsuid_core.utils.plugins_update import _plugins as updates, git_update as git, utils

    path = source / name
    assert path.is_dir() and not (path / ".git").exists()
    assert await git.get_current_commit(path) is None
    assert await git.get_git_status(path) is None
    assert await git.get_local_commits(path) == await git.get_remote_commits(path) == []
    assert await git.get_all_plugins_status(fresh=True) == []
    assert git._resolve_plugin_path(name.swapcase()) == path
    absent = name + ".py"
    assert not (source / absent).exists()
    assert await updates.check_status(absent) == await updates.async_check_plugins(absent) == 3
    commit = git._parse_commit_line(" 123456789abcdef | Local | 2025-01-01 | test | detail ")
    assert commit["short_hash"] == "1234567" and commit["message"] == "test | detail"
    assert git._parse_commit_line("malformed") is None
    current = registry.get(name)
    url = f"https://github.com/fixture/{name}"
    catalog = origins.build_store_catalog({name: url})
    classification = asdict(origins.classify_git_source(url, plugin_name=name, catalog=catalog))
    kind = classification.pop("source_kind")
    assert kind == "official"
    metadata = PluginGitMeta(
        commit_hash=commit["hash"], short_commit=commit["short_hash"], commit_author=commit["author"],
        commit_date=commit["date"], commit_message=commit["message"], branch="fixture", **classification,
    )
    snapshot = replace(current, source_kind=kind, is_git=True, has_remote=True, git=metadata)
    grant = nullcontext()
    if side == "loader":
        from service_settings import management_scope

        grant = management_scope(writable=True)
    with grant:
        try:
            registry.seed_sync([snapshot])
            status, = await git.get_all_plugins_status()
            assert Path(status.pop("path")) == path
            assert status["current_commit"] == commit
            assert updates.get_plugin_commit(name) == commit["short_hash"]
            mirror = await cached_mirror(registry, snapshot, side)
            if side == "loader":
                registry.seed_sync([replace(snapshot, git=replace(metadata, commit_hash=""))])
                await check_denials(name, path)
        finally:
            registry.seed_sync([current])

    locked = updates.InstallResult(1, "", "(os error 32)")
    commands = {}
    # Do not read the parent process tree, even in the reference process.
    with patch.object(utils, "get_command_chain", return_value=[]) if side == "native" else nullcontext():
        for tool in ("python", "poetry", "uv", "pdm", "custom"):
            with patch.object(utils, "start_venv", tool):
                commands[tool] = [utils.check_start_tool(flag) for flag in (False, True)]
        with patch.object(utils, "start_venv", "python"):
            results = [updates.handle_install_result(item) for item in (
                updates.InstallResult(0, "", ""), updates.InstallResult(200, "", ""),
                updates.InstallResult(7, "", "failed"), locked,
            )]
    key = updates._normalize_repo_approval_key(url + ".git/")
    assert updates._is_third_party_repo_approved(url, frozenset({key}))
    assert not updates._is_third_party_repo_approved(url + "-fork", frozenset({key}))
    errors = {}
    for message in ("repository not found", "timeout", "disk full", "conflict", "other"):
        errors[message] = [updates._is_mirror_not_synced_error(message), updates._parse_git_error(message, name)]
    return dict(status=status, mirror=mirror, commands=commands, results=results, errors=errors,
                flags=[updates.is_install_dep, updates.is_reload], approval=key)


async def cached_mirror(registry, snapshot, side):
    from gsuid_core.plugin_registry import source as origins
    from gsuid_core.plugin_registry.models import MirrorProbeResult, meta_to_disk_view, probe_to_dict, probe_ttl
    from gsuid_core.plugin_registry.registry import is_probe_fresh, save_cached_store_links

    prefix = "https://cnb.cool/gscore-mirror/"
    target = origins.resolve_safe_mirror_target(snapshot, prefix)
    assert target.status == "ok" and target.channel == "cnb"
    assert origins.build_safe_mirror_url(snapshot, prefix)[0] == target.target_url
    cached = MirrorProbeResult("cnb", target.target_url, "not_synced", time(), "fixture")
    registry.record_probe_result(snapshot.name, cached)
    ttl = probe_ttl(cached.state)
    assert probe_to_dict(cached)["expires_at"] == cached.checked_at + ttl
    assert is_probe_fresh(cached, cached.checked_at) and not is_probe_fresh(cached, cached.checked_at + ttl + 1)
    assert registry.get(snapshot.name).git.mirror_probes == (cached,)
    assert await registry.probe_target(snapshot, target.target_url, channel="cnb", mirror_type="mirror") == cached
    assert await registry.probe_mirrors(snapshot.name, channels=("cnb",)) == {snapshot.name: (cached,)}
    if side == "loader":
        from port_errors import Unsupported
        from service_settings import management_scope

        for key, scope in (("Other", None), (snapshot.key, "core")):
            try:
                registry.record_probe_result(key, cached, scope=scope)
            except Unsupported:
                continue
            raise AssertionError("foreign mirror record accepted")
        with management_scope():
            for action in (lambda: registry.record_probe_result(snapshot.name, cached),
                           lambda: registry.reclassify_with_store({"blocked": target.target_url}),
                           lambda: save_cached_store_links({})):
                try:
                    action()
                except Unsupported:
                    continue
                raise AssertionError("read-only registry was writable")
    cache = await store_snapshot(snapshot, side)
    return dict(disk=meta_to_disk_view(snapshot), target=asdict(target), ttl=ttl, cache=cache)


async def store_snapshot(snapshot, side):
    from gsuid_core.plugin_registry.registry import LocalPluginRegistry, load_cached_store_links

    links = {snapshot.name: snapshot.git.upstream_url}
    local = LocalPluginRegistry(allow_remote_store_fetch=False)
    if side == "loader":
        from port_errors import Unsupported

        pending = LocalPluginRegistry()
        unresolved = replace(snapshot.git, active_mirror="cnb", upstream_url="")
        pending.seed_sync([replace(snapshot, git=unresolved)])
        assert pending.has_unresolved_builtin_mirror()
        try:
            pending.schedule_store_catalog_bootstrap()
        except Unsupported:
            pass
        else:
            raise AssertionError("worker scheduled a remote catalog fetch")
    local.reclassify_with_store(links)
    # Native may use its background save. The worker completes this small
    # snapshot under the caller's revocable management grant.
    task = local._get_loop_state().store_save_task
    if task is not None:
        await task
    assert load_cached_store_links() == links
    offline = LocalPluginRegistry(allow_remote_store_fetch=False)
    assert await offline.ensure_store_catalog_loaded() and offline.has_store_catalog
    if side == "loader":
        pending.schedule_store_catalog_bootstrap()
        assert pending.has_store_catalog
    return sorted(offline.catalog.by_repo)


async def check_denials(name, path):
    from gsuid_core.utils.plugins_update import _plugins as updates, git_update as git, reload_plugin, utils
    from port_errors import Unsupported

    # A management grant permits changing this private registry, never the
    # repository, active code, installer queue or process environment.
    with patch.object(utils, "start_venv", "auto"):
        for action in (utils.get_command_chain, utils.check_start_tool,
                       lambda: updates.run_install(path), lambda: reload_plugin.reload_plugin(name)):
            try:
                action()
            except Unsupported:
                continue
            raise AssertionError("host operation was not rejected")
    with patch.object(utils, "start_venv", "uv"):
        try:
            updates.handle_install_result(updates.InstallResult(1, "", "(os error 32)"))
        except Unsupported:
            pass
        else:
            raise AssertionError("worker claimed it scheduled host dependency installation")
    for action, args in (
        (git.get_all_plugins_status, ()), (git.get_current_branch, (path,)),
        (git.get_git_status, (path.parent,)), (git.get_local_commits, (path.parent / "Other",)),
        (updates.check_status, (name,)), (updates.async_check_plugins, ("Other",)),
        (updates.check_can_update, (path,)), (updates.uninstall_plugin, (path,)),
        (updates.update_plugins, (name,)), (updates.install_plugin, (name,)),
        (updates.install_plugin_bundle, ()), (updates.clone_plugin_only, ("https://fixture.invalid/example/demo",)),
        (updates.load_installed_plugin, (name,)), (updates.install_plugin_from_zip, (path,)),
        (git.checkout_commit, (path, "1234567")), (git.force_update, (path,)), (git.update, (path,)),
        (reload_plugin.reload_plugin_async, (name,)),
    ):
        try:
            await action(*args)
        except Unsupported:
            continue
        raise AssertionError(f"missing host boundary for {action.__name__}")
