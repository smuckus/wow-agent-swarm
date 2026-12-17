from wowswarm.config import ServerSettings, find_env_file, parse_env_file


def test_parse_env_file():
    text = "# comment\n\nA=1\nexport B=\"two words\"\nC='x'\nnot a line\nD = 4 \n"
    assert parse_env_file(text) == {"A": "1", "B": "two words", "C": "x", "D": "4"}


def test_find_env_file_walks_up(tmp_path):
    (tmp_path / ".env").write_text("A=1\n")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert find_env_file(nested) == tmp_path / ".env"


def test_settings_from_env():
    s = ServerSettings.from_env(
        {
            "WOWSWARM_SOAP_PORT": "17878",
            "WOWSWARM_ADMIN_ACCOUNT": "admin",
            "WOWSWARM_ADMIN_PASSWORD": "pw",
            "WOWSWARM_BIND_ADDRESS": "0.0.0.0",
        }
    )
    assert (s.host, s.soap_port, s.admin_account) == ("127.0.0.1", 17878, "ADMIN")


def test_world_host_override_keeps_public_realm_advertisement_independent():
    settings = ServerSettings.from_env(
        {
            "WOWSWARM_HOST": "realmd",
            "WOWSWARM_WORLD_HOST": "mangosd",
        }
    )

    assert settings.host == "realmd"
    assert settings.world_host_for("play.example.com") == "mangosd"
    assert settings.world_host_for("127.0.0.1") == "mangosd"

    local = ServerSettings.from_env({})
    assert local.world_host_for("127.0.0.1") == "127.0.0.1"
    assert local.world_host_for("play.example.com") == "play.example.com"
