import asyncio

from wowswarm.client import dbc


def test_batch_lookups_are_scoped_to_client_path_and_event_loop_turn(tmp_path, monkeypatch):
    a = tmp_path / "a" / "5875/dbc/Spell.dbc"
    b = tmp_path / "b" / "5875/dbc/Spell.dbc"
    for path in a, b:
        path.parent.mkdir(parents=True)
        path.touch()
    monkeypatch.delenv("WOWSWARM_SPELL_DBC", raising=False)
    monkeypatch.setenv("WOWSWARM_DATA_DIR", str(tmp_path / "a"))
    lookups = []
    version = dbc._version

    def call(*args):
        lookups.append(args)
        return version(*args)

    monkeypatch.setattr(dbc, "_version", call)

    async def scenario():
        for _ in range(50):
            assert dbc.dbc_version("Spell.dbc", None)[0] == a
        assert len(lookups) == 1
        assert dbc.dbc_version("Spell.dbc", str(tmp_path / "b"))[0] == b
        monkeypatch.setenv("WOWSWARM_SPELL_DBC", str(b))
        assert dbc.dbc_version("Spell.dbc", None)[0] == b
        await asyncio.sleep(0)
        b.unlink()
        assert dbc.dbc_version("Spell.dbc", None) is None
        b.touch()
        await asyncio.sleep(0)
        assert dbc.dbc_version("Spell.dbc", None)[0] == b

    asyncio.run(scenario())
    b.unlink()
    assert dbc.dbc_version("Spell.dbc", None) is None
