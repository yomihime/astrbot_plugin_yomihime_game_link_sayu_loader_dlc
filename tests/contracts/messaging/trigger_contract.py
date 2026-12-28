"""Compare standalone and registered trigger grammar with the pinned implementation."""

import argparse
import asyncio
from itertools import product
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

async def compare():
    from contracts.support.native_contract import ROOT, offline

    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core import trigger as native
    from gsuid_core.models import Event

    sys.path.insert(0, str(ROOT / "worker"))
    import plugin_trigger as loader
    from plugin_messages import Event as WorkerEvent

    stats = {}
    assert native.gap_chars() == loader.gap_chars()
    for module, event in ((native, Event), (loader, WorkerEvent)):
        invalid = module.Trigger("regex", "[", None, "qx")
        assert not invalid.check_command(event(raw_text="ignored"))
        try:
            invalid.check_command(event(raw_text="qx test"))
        except re.error:
            pass
        else:
            raise AssertionError("invalid regex must fail when evaluated")
    for mode in (
        "command",
        "fullmatch",
        "prefix",
        "suffix",
        "keyword",
        "regex",
        "file",
        "message",
        "meta",
    ):
        tested = 0
        for prefix, keyword, to_me in product(
            ("", "qx", " "),
            ("图A", "abc", "車C", "two words", "")
            if mode != "regex"
            else ("^(?P<id>[a-z]+)([0-9]+)?$",),
            (False, True),
        ):
            service = SimpleNamespace(aside=None, pm=6)
            args = (mode, keyword, None, prefix, True, to_me, None, service)
            nt, lt = native.Trigger(*args), loader.Trigger(*args)
            for module, trig in ((native, nt), (loader, lt)):
                assert module.dispatch_sort_key(trig, 2) == native.dispatch_sort_key(
                    nt, 2
                )
                assert (
                    trig.gap_positions(),
                    trig.head,
                    trig.trie_head(),
                    trig.aside,
                ) == (nt.gap_positions(), nt.head, nt.trie_head(), nt.aside)
            for head, word, tail in product(
                (prefix, " " + prefix + " ", prefix + "\t", "?"),
                (keyword, keyword[:1] + " " + keyword[1:], "abc3", ""),
                ("", " ", "  body"),
            ):
                test = dict(
                    raw_text=head + word + tail,
                    is_tome=bool(head),
                    file="fixture",
                    file_name="fixture." + word,
                    meta_event_type=word,
                )
                ne, le = Event(**test), WorkerEvent(**test)
                assert nt._after_prefix(ne.raw_text) == lt._after_prefix(le.raw_text)
                observed = nt.check_command(ne)
                assert observed == lt.check_command(le), (mode, keyword, test, observed)
                if observed:
                    await nt.get_command(ne)
                    await lt.get_command(le)
                    for name in ("text", "command", "regex_group", "regex_dict"):
                        assert getattr(ne, name) == getattr(le, name), (
                            mode,
                            test,
                            name,
                        )
                tested += 1
        stats[mode] = tested
    # Compare candidate ordering before callback priority and block are applied.
    from gsuid_core import trigger_index

    entries = (
        ("suffix", "图A"),
        ("prefix", "图A"),
        ("regex", "[A-Z]"),
        ("keyword", "图"),
        ("command", "图 A"),
        ("fullmatch", "图A"),
        ("prefix", " 图"),
        ("message", "observer"),
    )

    def routes(module):
        return [
            module.Trigger(kind, keyword, None, prefix, to_me=directed)
            for kind, keyword in entries
            for prefix in ("", "qx")
            for directed in (True, False)
        ]

    native_routes, local_routes = routes(native), routes(loader)
    service = SimpleNamespace(TL={"test": dict(enumerate(native_routes))})
    with patch.object(trigger_index, "SL", SimpleNamespace(lst={"test": service})):
        reference = trigger_index.TriggerIndex()
    index = loader.TriggerIndex(local_routes)
    count = 0
    for head, gap, tail, directed in product(
        ("", " ", "qx", "qx\u3000"), ("", " ", "\t", "\u00a0"), ("", " body", "图A"), (True, False)
    ):
        e = Event(raw_text=head + "图" + gap + "A" + tail, is_tome=directed)

        def ordered(candidates):
            return [(t.type, t.prefix, t.keyword, t.to_me, t.check_command(e)) for t in candidates]

        expected, actual = (
            ordered(reference.candidates(e)),
            ordered(index.candidates(e)),
        )
        assert expected == actual, (e.raw_text, expected, actual)
        count += 1
    stats["ordered_candidate_sets"] = count
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    from contracts.support.reference import copy_reference, COMMIT, MANIFEST_BLOBS

    if args.child:
        counts = asyncio.run(compare())
        args.output.write_text(
            json.dumps(
                {"reference": COMMIT, "matched_observations": counts},
                indent=2,
            ),
            encoding="utf8",
        )
        return
    with tempfile.TemporaryDirectory(prefix="sayu-triggers-") as tmp:
        sources = copy_reference(args.reference.resolve(), Path(tmp))
        assert sources["verified_blobs"] == sources["manifest_blobs"] == MANIFEST_BLOBS
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                str(Path(__file__).resolve()),
                "--reference",
                tmp,
                "--output",
                str(args.output.resolve()),
                "--child",
            ],
            cwd=tmp,
            check=True,
        )


if __name__ == "__main__":
    main()
