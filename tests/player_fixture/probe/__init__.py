"""A plain plugin for the DLC's private HTTP subprotocol test."""

import asyncio
from hashlib import sha256

from gsuid_core.sv import Plugins, SV
from player_http import has_player_lease, read_account


Plugins(name="probe", force_prefix=["pr"], allow_empty_prefix=False)
service = SV("private-read-probe")


@service.on_command("read")
async def read(bot, ev):
    game, command = ev.text.strip().split(" ", 1)
    if command == "thread":
        await bot.send(str(await asyncio.to_thread(has_player_lease)))
        return
    territory = "os" if command.endswith("-os") else "cn"
    host = (
        "bbs-api-os.hoyolab.com"
        if territory == "os"
        else "api-takumi-record.mihoyo.com"
    )
    base = "/game_record/" if territory == "os" else "/game_record/app/"
    sr = game == "hkrpg"
    region = (
        ("prod_official_asia" if sr else "os_asia")
        if territory == "os"
        else ("prod_gf_cn" if sr else "cn_gf01")
    )
    other_game = command == "other-game"
    note = "hkrpg/api/note" if sr != other_game else "genshin/api/dailyNote"
    path = base + note
    query = {"role_id": "1000123", "server": region}
    if command.startswith("card") or command == "other-account":
        path = "/game_record/card/wapi/getGameRecordCard"
        query = {"uid": "42" if command != "other-account" else "43"}
    if command == "extra-query":
        query["extra"] = "unapproved"
    if command == "other-host":
        host = "example.invalid"
    if command == "wrong-region":
        query["server"] = "unapproved"
    application = None
    if territory == "cn" and "role_id" in query and command != "missing-application":
        application = sha256(b"synthetic-application").hexdigest()
    request = read_account(
        "https://" + host + path, query, "42", "fixture-only-cookie",
        application_sha256=application,
    )
    if command == "child-task":
        raw = await asyncio.create_task(request)
    else:
        raw = await request
    await bot.send(raw.decode() if raw else "empty complete body")
