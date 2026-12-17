from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_agent_overlay_keeps_credentials_and_game_data_outside_the_image():
    dockerfile = (ROOT / "services" / "agent" / "Dockerfile").read_text()
    overlay = (ROOT / "server" / "compose.agents.yaml").read_text()

    assert "USER 1000:1000" in dockerfile
    assert "COPY src ./src" in dockerfile
    assert ".env" not in dockerfile
    assert "WOWSWARM_AGENT_ENV_FILE:?" in overlay
    assert "WOWSWARM_AGENT_CONFIG:?" in overlay
    assert "WOWSWARM_CLIENT_DIR:?" in overlay
    assert ":/game-client:ro" in overlay
    assert ":/config/agents.json:ro" in overlay
    assert "read_only: true" in overlay
    assert "cap_drop: [ALL]" in overlay


def test_agent_container_uses_internal_game_hosts_and_a_swappable_inference_url():
    overlay = (ROOT / "server" / "compose.agents.yaml").read_text()

    assert "WOWSWARM_HOST: realmd" in overlay
    assert "WOWSWARM_WORLD_HOST: mangosd" in overlay
    assert "WOWSWARM_NAV_URL: http://navigation:8090" in overlay
    assert "WOWSWARM_DASHBOARD_URL: http://dashboard:8091" in overlay
    assert "WOWSWARM_INFERENCE_URL: ${WOWSWARM_AGENT_INFERENCE_URL:?" in overlay


def test_agent_overlay_supplies_read_only_map_data_and_the_image_flag():
    overlay = (ROOT / "server" / "compose.agents.yaml").read_text()

    assert "WOWSWARM_MODEL_MAP_IMAGE: ${WOWSWARM_MODEL_MAP_IMAGE:-0}" in overlay
    assert "WOWSWARM_DATA_DIR: /map-data" in overlay
    assert "/mangosd/extracted-data/maps:/map-data/mangosd/extracted-data/maps:ro" in overlay
    for dbc in ("AreaTable.dbc", "WorldMapArea.dbc"):
        assert (
            f"/5875/dbc/{dbc}:/map-data/mangosd/extracted-data/5875/dbc/{dbc}:ro" in overlay
        )
    assert "/dashboard/zone-art:/map-data/dashboard/zone-art:ro" in overlay


def test_local_inference_launcher_sets_a_configurable_context_length():
    script = (ROOT / "scripts" / "inference").read_text()

    assert 'context_length="${WOWSWARM_OLLAMA_CONTEXT_LENGTH:-32768}"' in script
    assert 'OLLAMA_CONTEXT_LENGTH="$context_length"' in script


def test_server_launcher_can_select_the_agent_compose_overlay():
    script = (ROOT / "scripts" / "server").read_text()
    assert 'agents)  compose -f "$repo/server/compose.agents.yaml" "$@" ;;' in script
