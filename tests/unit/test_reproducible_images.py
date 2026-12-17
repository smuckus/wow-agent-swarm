import re
from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_server_images_are_pinned_to_immutable_upstream_digests():
    entries = {}
    for line in (ROOT / "server" / "images.env").read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        entries[key] = value

    assert set(entries) == {"WOWSWARM_SERVER_IMAGE", "WOWSWARM_DATABASE_IMAGE"}
    assert re.fullmatch(
        r"ghcr\.io/mserajnik/vmangos-server@sha256:[0-9a-f]{64}",
        entries["WOWSWARM_SERVER_IMAGE"],
    )
    assert re.fullmatch(
        r"ghcr\.io/mserajnik/vmangos-database@sha256:[0-9a-f]{64}",
        entries["WOWSWARM_DATABASE_IMAGE"],
    )


def test_compose_refuses_to_fall_back_to_moving_upstream_tags():
    compose = (ROOT / "server" / "compose.yaml").read_text()

    assert "WOWSWARM_SERVER_IMAGE:?" in compose
    assert "WOWSWARM_DATABASE_IMAGE:?" in compose
    assert "vmangos-server:5875" not in compose
    assert "vmangos-database:latest" not in compose


def test_server_launcher_loads_the_image_lock_and_can_refresh_it_explicitly():
    script = (ROOT / "scripts" / "server").read_text()

    assert '--env-file "$repo/server/images.env"' in script
    assert "update-images) update_images" in script
    assert 'docker pull "$source"' in script


def test_all_dockerfile_base_images_are_digest_pinned():
    dockerfiles = list((ROOT / "services").glob("*/Dockerfile"))
    assert dockerfiles
    for dockerfile in dockerfiles:
        for line in dockerfile.read_text().splitlines():
            if line.startswith("FROM "):
                assert "@sha256:" in line, f"{dockerfile}: {line}"
