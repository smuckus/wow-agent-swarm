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
        "ShowNameplates()",
        "ShowFriendNameplates()",
        "HideNameplates()",
        "HideFriendNameplates()",
        'WowSwarmViewerDB.nameplates = option == "on"',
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


def test_owned_viewer_retries_a_failed_keepalive_and_missed_screen_poll(monkeypatch):
    import runpy
    import subprocess
    from types import SimpleNamespace

    monitor = runpy.run_path(ROOT / "scripts/solocraft-reconnect.py")["monitor"]
    calls = []
    clock = [100]
    screens = iter(["world", None, "world", "stopped"])

    def run(command, **kwargs):
        action = command[-1]
        calls.append((action, clock[0]))
        if action == "screen-status":
            state = next(screens)
            if state is None:
                raise subprocess.TimeoutExpired(command, 34)
            return SimpleNamespace(returncode=20 if state == "stopped" else 0, stdout=state)
        assert action == "keepalive"
        return SimpleNamespace(returncode=1 if clock[0] == 100 else 0)

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr("signal.signal", lambda *args: None)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: "ps")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setitem(monitor.__globals__, "viewer_connected", lambda: True)
    monkeypatch.setitem(
        monitor.__globals__,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], strftime=lambda f: "", sleep=sleep),
    )
    monitor(False)
    assert [t for action, t in calls if action == "keepalive"] == [100, 106]


def _run_viewer_screens(monkeypatch, screens, *, running=True):
    import runpy
    import subprocess
    from types import SimpleNamespace

    monitor = runpy.run_path(ROOT / "scripts/solocraft-reconnect.py")["monitor"]
    clock = [100]
    events = []
    polls = iter(screens)
    online = [False]

    def run(command, **kwargs):
        action = command[-1]
        if action == "screen-status":
            state, online[0] = next(polls, ("stop", False))
            return SimpleNamespace(returncode=20 if state == "stop" else 0, stdout=state)
        if action != "keepalive":
            events.append(action)
        return SimpleNamespace(returncode=1 if action == "recover" else 0)

    def relay(command, *args):
        nonlocal running
        if command == "inspect":
            return str(running).lower()
        events.append(command)
        running = command == "start"

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr("signal.signal", lambda *args: None)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: "ps")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setitem(monitor.__globals__, "viewer_connected", lambda: online[0])
    monkeypatch.setitem(monitor.__globals__, "read_viewer_password", lambda: "dummy")
    monkeypatch.setitem(monitor.__globals__, "relay", relay)
    monkeypatch.setitem(
        monitor.__globals__,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], strftime=lambda f: "", sleep=sleep),
    )
    monitor(False)
    return events


def test_viewer_live_heartbeat_prevents_false_login_recovery(monkeypatch):
    screens = [("world", True), ("login", True), ("login", True), ("world", True)]
    assert _run_viewer_screens(monkeypatch, screens) == []


def test_failed_recovery_can_resume_its_own_relay_after_confirmed_return(monkeypatch):
    screens = [("login", False)] * 2 + [("world", False)] * 14
    assert _run_viewer_screens(monkeypatch, screens) == ["stop", "recover"]
    screens += [("world", True)] * 2
    assert _run_viewer_screens(monkeypatch, screens) == ["stop", "recover", "start"]
    assert _run_viewer_screens(monkeypatch, screens, running=False) == ["recover"]
