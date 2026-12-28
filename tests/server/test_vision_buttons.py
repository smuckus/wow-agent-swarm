"""Opt-in graphical client trial. Server reads only bracket the vision loop."""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.server,
    pytest.mark.long_scenario,
    pytest.mark.skipif(
        not os.getenv("WOWSWARM_BUTTON_CLIENT"), reason="requires dedicated SoloCraft copy"
    ),
]


def windows(path):
    return subprocess.check_output(["wslpath", "-w", str(path)], text=True).strip()


def check_default_bindings(directory):
    """New disposable accounts inherit the stock keymap, with no account overrides."""
    import mpyq

    from wowswarm.evaluation.button_policy import CONTROLS

    for archive in ("patch-2.MPQ", "patch.MPQ", "misc.MPQ"):
        path = directory / "Data" / archive
        if not path.is_file():
            continue
        mpq = mpyq.MPQArchive(str(path), listfile=False)
        try:
            data = mpq.read_file(r"WTF\DefaultBindings.wtf")
        finally:
            mpq.file.close()
        if data:
            break
    else:
        raise ValueError("Missing client default bindings")

    bindings = {}
    for line in data.decode("ascii").splitlines():
        match line.split():
            case ["bind", key, command]:
                bindings[key] = command
    for key, command, _, _ in CONTROLS.values():
        assert bindings.get(key) == command, f"Unexpected default binding for {key}"
    assert bindings.get("BUTTON1") == "CAMERAORSELECTORMOVE"
    assert bindings.get("BUTTON2") == "TURNORACTION"


def test_vision_buttons(world, settings, query, eventually):
    from wowswarm.evaluation.vision_buttons import drive

    directory = Path(os.environ["WOWSWARM_BUTTON_CLIENT"])
    output = Path(os.environ["WOWSWARM_BUTTON_OUTPUT"])
    assert settings.host in ("127.0.0.1", "127.0.0.2")
    assert os.environ.get("WOWSWARM_PHASE2_AUDIT") == "1"
    assert (directory / "realmlist.wtf").read_text().strip() == f"set realmlist {settings.host}"
    config = (directory / "WTF" / "Config.wtf").read_text(errors="replace").splitlines()
    assert [line.lower() for line in config if line.lower().startswith("set realmlist ")] == [
        f'set realmlist "{settings.host}"'
    ]
    assert directory.resolve() != Path(settings.client_dir).resolve()
    check_default_bindings(directory)
    assert not (output / "character").exists()

    async def run(new_client):
        subject = await new_client(class_="mage")
        name, account, guid = subject.character.name, subject.account, subject.guid
        assert await subject.logout()
        # 1.12 stores Instant Quest Text per account, outside Config.wtf.
        # Seed only the newly allocated test account before its first graphical login.
        account_dir = directory / "WTF" / "Account" / account
        account_dir.mkdir(parents=True, exist_ok=False)
        saved = account_dir / "SavedVariables.lua"
        instant_text = 'QUEST_FADING_DISABLE = "1"'
        saved.write_text(instant_text + "\n", encoding="ascii")

        sql = "SELECT online,level,xp,health,position_x,position_y FROM characters WHERE guid=%s"
        before = await asyncio.to_thread(
            eventually,
            "characters",
            sql,
            guid,
            check=lambda rows: rows and not rows[0]["online"],
            timeout=40,
        )
        quest_sql = "SELECT quest, status, rewarded FROM character_queststatus WHERE guid=%s"
        assert not await asyncio.to_thread(query, "characters", quest_sql, guid)
        output.mkdir(parents=True, exist_ok=True)
        (output / "character").write_text(name)
        print(name, before, flush=True)
        process = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            windows(Path(__file__).with_name("parity-client.ps1")),
            "-Client",
            windows(directory),
            "-Account",
            account,
            "-Buttons",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.to_thread(
                eventually,
                "characters",
                sql,
                guid,
                check=lambda rows: rows and rows[0]["online"],
                timeout=42,
            )
            await asyncio.sleep(4)
            print("Graphical client online", flush=True)
            click_to_move = any(line.lower() == 'set autointeract "1"' for line in config)
            await drive(process, output, click_to_move)
        finally:
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 15)
        after = await asyncio.to_thread(
            eventually,
            "characters",
            sql,
            guid,
            check=lambda rows: rows and not rows[0]["online"],
            timeout=60,
        )
        print(name, after, flush=True)
        quests = await asyncio.to_thread(query, "characters", quest_sql, guid)
        print("Server quest status", quests, flush=True)
        (output / "outcome.json").write_text(
            json.dumps(dict(name=name, before=before, after=after, quests=quests), default=str)
        )
        assert process.returncode == 0
        assert instant_text in saved.read_text(errors="replace").splitlines()
        if os.getenv("WOWSWARM_BUTTON_REQUIRE_QUEST") == "1":
            assert any(q["status"] or q["rewarded"] for q in quests), "No quest acquired"

    world(run, timeout=1800)
