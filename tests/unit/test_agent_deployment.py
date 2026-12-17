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


def test_server_launcher_can_select_the_agent_compose_overlay():
    script = (ROOT / "scripts" / "server").read_text()
    assert 'agents)  compose -f "$repo/server/compose.agents.yaml" "$@" ;;' in script
