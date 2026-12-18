from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_runtime_image_keeps_credentials_and_game_data_outside_the_image():
    dockerfile = (ROOT / "services" / "runtime" / "Dockerfile").read_text()

    assert "USER 1000:1000" in dockerfile
    assert "COPY src ./src" in dockerfile
    assert ".env" not in dockerfile
    assert "game-client" not in dockerfile


def test_local_inference_launcher_matches_the_measured_four_slot_baseline():
    script = (ROOT / "scripts" / "inference").read_text()

    assert 'model="${WOWSWARM_MODEL:-qwen2.5:14b}"' in script
    assert 'parallel="${WOWSWARM_OLLAMA_NUM_PARALLEL:-4}"' in script
    assert 'context_length="${WOWSWARM_OLLAMA_CONTEXT_LENGTH:-8192}"' in script
    assert 'max_loaded_models="${WOWSWARM_OLLAMA_MAX_LOADED_MODELS:-1}"' in script
    assert 'OLLAMA_NUM_PARALLEL="$parallel"' in script
    assert 'OLLAMA_CONTEXT_LENGTH="$context_length"' in script
    assert 'OLLAMA_MAX_LOADED_MODELS="$max_loaded_models"' in script


def test_server_launcher_selects_only_the_viewer_overlay():
    script = (ROOT / "scripts" / "server").read_text()

    assert 'viewer)  compose -f "$repo/server/compose.viewer.yaml" "$@" ;;' in script
    assert 'all)     compose -f "$repo/server/compose.viewer.yaml" "$@" ;;' in script
    assert "compose.agents.yaml" not in script
    assert "\n  agents)" not in script


def test_legacy_agent_compose_overlay_is_removed():
    assert not (ROOT / "server" / "compose.agents.yaml").exists()
    assert not (ROOT / "services" / "agent").exists()


def test_legacy_agent_and_policy_packages_are_removed():
    assert not (ROOT / "src" / "wowswarm" / "agent").exists()
    assert not (ROOT / "src" / "wowswarm" / "policy").exists()
    assert not (ROOT / "tests" / "model").exists()
