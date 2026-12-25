from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_viewer_overlay_is_optional_private_and_reuses_the_runtime_image():
    overlay = (ROOT / "server" / "compose.viewer.yaml").read_text()

    assert "dockerfile: services/runtime/Dockerfile" in overlay
    assert 'command: ["viewer", "run"]' in overlay
    assert "WOWSWARM_VIEWER_BRIDGE_ACCOUNT: ${WOWSWARM_VIEWER_BRIDGE_ACCOUNT:?" in overlay
    assert "WOWSWARM_VIEWER_BRIDGE_PASSWORD: ${WOWSWARM_VIEWER_BRIDGE_PASSWORD:?" in overlay
    assert "WOWSWARM_VIEWER_ENV_FILE" not in overlay
    assert "WOWSWARM_CLIENT_DIR:?" in overlay
    assert ":/game-client:ro" in overlay
    assert "WOWSWARM_VIEWER_URL: http://viewer-bridge:8092" in overlay
    assert "WOWSWARM_VIEWER_DASHBOARD_URL: http://dashboard:8091" in overlay
    assert 'WOWSWARM_DASHBOARD_URL: ""' in overlay
    assert "read_only: true" in overlay
    assert "cap_drop: [ALL]" in overlay
    assert "ports:" not in overlay


def test_scripts_server_can_select_the_viewer_overlay():
    script = (ROOT / "scripts" / "server").read_text()

    assert 'viewer)  compose -f "$repo/server/compose.viewer.yaml" "$@" ;;' in script
    assert 'all)     compose -f "$repo/server/compose.viewer.yaml" "$@" ;;' in script
    assert "scripts/server viewer ..." in script


def test_viewer_addon_is_checked_in_with_the_gm_camera_sequence():
    addon = ROOT / "client-addons" / "WowSwarmViewer"
    toc = (addon / "WowSwarmViewer.toc").read_text()
    lua = (addon / "WowSwarmViewer.lua").read_text()

    assert "## Interface: 11200" in toc
    assert "## SavedVariables: WowSwarmViewerDB" in toc
    assert "WowSwarmViewer.lua" in toc
    for expected in (
        "TargetByName(name, true)",
        'SendChatMessage(command, "SAY")',
        'SendChatMessage(MARKER .. payload, "CHANNEL", nil, id)',
        "GetChannelName(channel)",
        "JoinChannelByName(channel)",
        "CHAT_MSG_CHANNEL",
        'gm_command(".gm visible off")',
        "Reapply it after every loading screen",
        'gm_command(".goname " .. name)',
        'gm_command(".gm setview")',
        "local ATTACH_TIMEOUT = 30",
        "local GONAME_RETRY = 4",
        "local CAMERA_REFRESH = 5",
        'channel_send("HELLO")',
        "recover_target(now)",
        'string.find(body, "^VIEW:(%d+):([%a]+)$")',
        "ChatFrame_OnEvent",
    ):
        assert expected in lua


def test_viewer_keepalive_only_taps_the_dedicated_game_window():
    script = (ROOT / "scripts" / "keep-viewer-active.ps1").read_text()

    assert "GetForegroundWindow() != expectedWindow" in script
    assert "scanF15 = 0x66" in script
    assert "QueryFullProcessImageName(process" in script
    assert "String.Equals(path.ToString(), expectedPath" in script
    assert "SendInput" in script


def test_viewer_examples_keep_bridge_values_as_placeholders():
    env_example = (ROOT / ".env.example").read_text()

    assert "WOWSWARM_VIEWER_BRIDGE_ACCOUNT=VIEWERBRIDGE" in env_example
    assert "WOWSWARM_VIEWER_BRIDGE_PASSWORD=" in env_example
    assert "WOWSWARM_VIEWER_BRIDGE_CHARACTER=Viewerbridge" in env_example
    assert "WOWSWARM_VIEWER_TOKEN=" in env_example
    assert "WOWSWARM_VIEWER_ENV_FILE" not in env_example
