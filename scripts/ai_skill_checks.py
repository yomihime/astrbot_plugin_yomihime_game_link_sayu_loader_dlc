"""Check the native skill interface using local plugin assets only."""

from pathlib import Path
from types import SimpleNamespace


def fixture(parent, name, body):
    folder = parent / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: 'Known text'\n---\n{body}\n", encoding="utf8"
    )
    return folder


async def skill_checks(is_loader):
    from gsuid_core.ai_core import skills as api, buildin_tools as tools
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.skills import operations as ops, loader

    context = SimpleNamespace(deps=ToolContext())
    source = Path.cwd() / "source" / "fixture" / "manual"
    folder = fixture(source, "library", "Find a title.")
    (folder / "scripts").mkdir()
    (folder / "scripts" / "example.py").write_text("raise AssertionError('do not run')\n", encoding="utf8")
    (folder / "references").mkdir()
    (folder / "references" / "names.txt").write_text("Chapter one\nTitles", encoding="utf8")
    fixture(source, "summary", "Original")
    fixture(api.SKILLS_PATH, "summary", "Custom")
    book = loader.load_skill_from_dir(folder)
    assert book and book.name == "library" and book.resources[0].name == "references/names.txt"
    assert loader.parse_skill_markdown((folder / "SKILL.md").read_text(encoding="utf8"))[0]["name"] == book.name
    assert loader.load_skills_from_directories([source])["library"] == book
    same = api.skills
    for _ in range(2):
        result = api.register_plugin_skill_directory(source, "fixture")
        assert result["status"] == 0 and result["count"] == 1
    assert api.skills is same and len(api.plugin_skill_dirs) == 1
    assert api.skills["summary"].content.strip() == "Custom"
    assert api.get_skill_source("summary") == ("data", None)
    assert api.get_skill_source(book.name) == ("plugin", "fixture")
    assert api.is_plugin_skill(book.name) and api.get_skill_markdown_path(book.name) == folder / "SKILL.md"
    seen = [
        api.format_skills_index(api.get_enabled_skills()),
        ops.delete_skill(book.name),
        ops.update_skill_markdown(book.name, "update"),
        await tools.load_skill(context, book.name),
        await tools.list_skills(context),
        await tools.read_skill_resource(context, book.name, "names.txt"),
        await tools.read_skill_resource(context, book.name, "missing"),
        await tools.run_skill_script(context, book.name, "missing"),
    ]
    assert seen[1]["status"] == seen[2]["status"] == 1
    assert "Find a title." in seen[3] and "library" in seen[4] and "Chapter one" in seen[5]
    seen.append(api.set_skill_enabled(book.name, False))
    assert not api.is_skill_enabled(book.name) and book.name in api.load_disabled_skills()
    seen.append(await tools.load_skill(context, book.name))
    seen.append(api.set_skill_enabled(book.name, True))
    assert api.is_skill_enabled(book.name) and not api.load_disabled_skills()
    seen.append(ops.update_skill_markdown("summary", "Edited"))
    assert api.skills["summary"].content == "Edited"
    seen.append(ops.delete_skill("summary"))
    assert api.is_plugin_skill("summary") and api.skills["summary"].content.strip() == "Original"
    seen.append(api.install_skill("https://example.invalid/blocked", skill_name="../invalid"))
    seen.append(await tools.install_skill(context, "https://example.invalid/blocked", skill_name="../invalid"))
    assert seen[-2]["status"] == 1 and seen[-2]["msg"] in seen[-1]
    if is_loader:
        from port_errors import Unsupported

        try:
            await tools.install_skill(context, "https://example.invalid/blocked")
        except Unsupported:
            pass
        else:
            raise AssertionError("network installation requires a grant")

        for action in (
            lambda: api.register_plugin_skill_directory(source, "another"),
            lambda: api.register_plugin_skill_directory(Path.cwd(), "fixture"),
            lambda: api.install_skill("https://example.invalid/blocked"),
            lambda: api.set_skill_enabled(book.name, False, state_path=source / "denied.json"),
            lambda: loader.load_skill_from_dir(source.parent.parent),
        ):
            try:
                action()
            except Unsupported:
                continue
            raise AssertionError("unscoped skills operation")
        assert api.is_skill_enabled(book.name)
        try:
            await tools.run_skill_script(context, book.name, "example.py")
        except Unsupported:
            pass
        else:
            raise AssertionError("plugin script execution was not denied")
    return seen


def guide_exports():
    """Exercise dynamic name resolution for examples absent from the pinned declarations."""
    from gsuid_core.ai_core import buildin_tools

    missing = []
    for name in ("list_agents_tool", "create_persistent_agent_tool", "send_agent_task_tool", "stop_agent_tool"):
        try:
            getattr(buildin_tools, name)
        except AttributeError:
            missing.append(name)
    assert len(missing) == 4
    return missing
