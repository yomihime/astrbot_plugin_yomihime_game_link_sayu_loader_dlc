"""The direct install exposes a single private capability, with no source grants."""

PLUGINS = {"sayu": ("PrivateFactory", {"direct": "owner"})}
WORKERS = {}
