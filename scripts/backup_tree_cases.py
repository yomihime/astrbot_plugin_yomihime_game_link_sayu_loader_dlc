"""Offline paired backup tree and suggestion fixtures."""


async def tree_cases(root, loader):
    from gsuid_core.utils.backup import hints
    from gsuid_core.utils.plugins_config.gs_config import backup_config
    from gsuid_core.webconsole import backup_api as api

    folder = root / "selector"
    folder.mkdir()
    nested = folder / "nested"
    nested.mkdir()
    (nested / "a").write_bytes(b"123")
    (nested / "b").touch()
    (folder / ".hidden").write_bytes(b"hidden")
    for name, size in (("data", 1), ("cfg", 2), ("big", 9), ("other", 9)):
        (folder / name).write_bytes(b"x" * size)
    for name, kind in (("data", "user_data"), ("cfg", "config"), ("big", "regenerable"),
                       ("nested/a", "config"), ("missing", "user_data")):
        hints.register_backup_path("Example", folder / name, kind, name)
    path = "Example/selector"
    backup_config.set_config("backup_dir", [path + "/nested"])
    backup_config.set_config("backup_hint_applied", [hint.rel for hint in hints.get_backup_hints()])
    pages = [api.list_backup_dir(path, sort, offset, limit) for sort, offset, limit in (
        ("size", -1, 2), ("count", 0, 0), ("hint", 0, 201), ("other", 7, 5),
    )]
    assert pages[0]["omitted_count"] == 3 and pages[0]["size_bytes"] == 24
    assert pages[1]["children"][0]["file_count"] == 2
    assert [item["name"] for item in pages[2]["children"]] == ["data", "cfg", "nested", "other", "big"]
    assert pages[3]["children"] == [] and pages[3]["sort"] == "size"
    pages.append(api.list_backup_dir(".", root=nested))
    pages.append(await api.get_backup_file_tree("Example\\selector", "hint", 1, 2))
    pages.append(await api.get_backup_file_tree(path + "/missing"))
    result = await api.get_backup_hint_entries()
    entries = [e for e in result["data"] if e["path"].startswith(path + "/")]
    assert len(entries) == 5 and [e["desc"] for e in entries if e["selected"]] == ["nested/a"]
    if loader:
        assert result["data"] == entries
        (nested / "private.db").write_bytes(b"private")
        (folder / "disguised").write_bytes(b"SQLite format 3\x00")
        hints.register_backup_path("Example", nested / "private.db", "user_data", "excluded")
        hints.register_backup_path("Example", root.parent / "outside", "config", "excluded")
        from gsuid_core.utils.backup.dir_stats import clear_dir_stats_cache

        clear_dir_stats_cache()
        assert api.list_backup_dir(path, "hint", 0, 201) == pages[2]
        assert (await api.get_backup_hint_entries())["data"] == entries
        assert api.list_backup_dir("") == api.list_backup_dir("Example")
        assert not hasattr(api, "delete_backup") and not hasattr(api, "upload_init")
    hints.unregister_backup_paths("Example")
    return pages, entries
