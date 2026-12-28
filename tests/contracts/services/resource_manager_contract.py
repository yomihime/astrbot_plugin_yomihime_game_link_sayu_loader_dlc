"""Compare offline async media registration and scoped resource retrieval."""

import asyncio
from hashlib import sha256
from pathlib import Path
import sys
from threading import get_ident
from unittest import TestCase
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/services/resource_manager_contract.py"):
    return (("utils.resource_manager.ResourceManager", script,
             "aregister aregister_audio aregister_video aregister_file ahas apeek"),)


async def check_manager():
    from PIL import Image
    from gsuid_core.utils.image import image_io
    from gsuid_core.utils.resource_manager import ResourceManager, ResourceNotFoundError

    cache = ResourceManager()
    cache._max_total_bytes = 6
    key = await cache.aregister(b"1234")
    audio = await cache.aregister_audio(b"12")
    cache._put(key, "图")
    assert cache._total_bytes == 5 and await cache.apeek(key) == "图"
    video = await cache.aregister_video(b"345")
    assert cache._total_bytes == 6 and not await cache.ahas(audio)
    assert cache.get_raw(key) == "图" and await cache.apeek(video) == b"345"
    assert await cache.aregister_file("empty|") is None
    file = await cache.aregister_file("fixture|base64://YQ==")
    assert cache.resource_count == 1 and cache.peek(file) == "fixture|base64://YQ=="
    try:
        await cache.apeek(key)
    except ResourceNotFoundError:
        pass
    else:
        raise AssertionError("evicted media remained visible")
    cache.unregister(file)
    assert cache._total_bytes == 0

    main = get_ident()
    threads = []
    encode, put = image_io.encode_pil_image, cache._put

    def encoding(*args):
        threads.append(("encoding", get_ident() == main))
        return encode(*args)

    def writing(*args):
        threads.append(("writing", get_ident() == main))
        return put(*args)

    with Image.new("RGBA", (4, 4), (0, 10, 20, 30)) as image:
        with patch.object(image_io, "encode_pil_image", encoding), patch.object(cache, "_put", writing):
            rid = await cache.aregister(image)
        assert threads == [("encoding", False), ("writing", True)]
        data = await cache.get(rid)
        assert cache.peek(rid) == data == encode(image)[0]
    assert await cache.pin_group_image(rid, "room", data)
    cache.unregister(rid)
    is_file = Path.is_file

    def probe(path):
        if path.name == rid + ".webp":
            threads.append(("probe", get_ident() == main))
        return is_file(path)

    with patch.object(Path, "is_file", probe):
        assert not await cache.ahas(rid) and await cache.ahas(rid, group_id="room")
    assert threads[2:] and all(not on_loop for _, on_loop in threads[2:])
    pinned = await cache.get(rid, group_id="room")
    return dict(prefixes=[k[:4] for k in (key, audio, video, file)], threads=threads[:3],
                image=sha256(data).hexdigest(), pinned=sha256(pinned).hexdigest())


async def isolation(runtime, event):
    from PIL import Image
    from gsuid_core import _media_scope
    from gsuid_core.utils.resource_manager import RM, ResourceNotFoundError
    from port_errors import Unsupported

    raises = TestCase().assertRaises
    history = runtime.orm.history
    with history.delivery(event):
        key = await RM.aregister(b"actor")
        with raises(Unsupported):
            await asyncio.create_task(RM.aregister_audio(b"child"))
        with raises(Unsupported):
            await RM.ahas("img_0000000000000000", group_id="other")
    for field, changed in (("user_id", "other"), ("group_id", "other"), ("user_pm", 6)):
        with patch.object(event, field, changed), history.delivery(event):
            assert not await RM.ahas(key) and not RM.resource_count
            with raises(ResourceNotFoundError):
                await RM.apeek(key)
            with raises(Unsupported):
                RM._put(key, b"replacement")
            RM.unregister(key)
    with history.delivery(event):
        assert await RM.apeek(key) == b"actor" and RM._total_bytes == 5
        to_thread = asyncio.to_thread

        async def replace_after_io(*args, **kwargs):
            result = await to_thread(*args, **kwargs)
            sys.modules[_media_scope.__name__] = object()
            return result

        for operation in (RM.aregister(Image.new("RGB", (2, 2))),
                          RM.ahas("img_0000000000000000", group_id="room")):
            with patch.dict(sys.modules), patch.object(asyncio, "to_thread", replace_after_io), raises(Unsupported):
                await operation
        assert RM.resource_count == 1 and RM._total_bytes == 5


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check_manager()
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install

    data = Path.cwd() / "data"
    install("fixture", "", data)
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        from gsuid_core.models import Event
        from gsuid_core.utils.resource_manager import RM

        event = Event(bot_id="test", bot_self_id="receiver", user_type="group",
                      user_id="actor", group_id="room", user_pm=2)
        with runtime.orm.history.delivery(event):
            result = await check_manager()
        await isolation(runtime, event)
    finally:
        await runtime.stop()
    from port_errors import Unsupported

    try:
        await RM.aregister(b"retired")
    except Unsupported:
        return result
    raise AssertionError("retired RM accepted a write")


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
