"""Build the host registry for contract tests that supply their own workers."""

import json
from sayu_build.plugin_profiles import ROOT, registry, sample_locks


def sample_plugins():
    manifest = json.loads(
        (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
    )
    return registry(sample_locks(), manifest)
