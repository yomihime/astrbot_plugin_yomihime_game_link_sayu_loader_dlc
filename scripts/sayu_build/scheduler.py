"""Bind verified public APS helpers to the generation's private scheduler."""

import ast
from textwrap import indent

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

PATH = "gsuid_core/aps.py"
DIGEST = "7a39c1b4e9db3dc26ba87f22756cb4e778e54ed0984ff82fb0636af6b59f6cd7"
FUNCTIONS = (
    "start_scheduler",
    "shutdown_scheduler",
    "remove_repeat_job",
    "get_all_aps_job",
    "_get_trigger_description",
    "add_scheduled_job",
)
PRELUDE = """# Genshin-bots/gsuid_core c6d31c1b, gsuid_core/aps.py.
# GPL-3.0, see licenses/gsuid_core-COPYING.txt.
import inspect
from typing import Any, List, Literal, Callable, Optional, Annotated
from msgspec import Meta
from apscheduler.job import Job

def bind(scheduler):
    from gsuid_core.i18n import t
    from gsuid_core.logger import logger
"""


def verified_scheduler(reference=REFERENCE):
    src = verified_source(reference, PATH, DIGEST, commit=COMMIT).decode("utf8")
    helpers = {
        n.name: ast.get_source_segment(src, n)
        for n in ast.parse(src).body
        if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))
    }
    # The original global singleton is replaced with a local closure. Job objects
    # and helper function bodies retain the installed APScheduler behavior.
    body = "\n\n".join(helpers[n] for n in FUNCTIONS)
    bindings = ", ".join(f"{name!r}: {name}" for name in FUNCTIONS)
    code = PRELUDE + indent(body + "\nreturn {" + bindings + "}", "    ") + "\n"
    return {"plugin_scheduler_helpers.py": code.encode("utf8")}
