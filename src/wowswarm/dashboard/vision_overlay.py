"""Short-lived, display-only telemetry from the directly captured game window."""

import time


class VisionOverlay:
    def __init__(self):
        self.state = None
        self.expires = 0

    def read(self):
        if time.monotonic() >= self.expires:
            self.state = None
        return self.state

    def put(self, row):
        if not isinstance(row, dict):
            raise ValueError("expected graphical player report")
        name = row.get("name")
        if not isinstance(name, str) or not name.isalpha() or len(name) > 16:
            raise ValueError("invalid player")
        previous = self.read()
        same = previous and previous["name"] == name
        phase = row.get("phase")
        if phase == "offline":
            if same:
                self.state = None
            return
        turn = row.get("turn")
        if type(turn) is not int or not 1 <= turn <= 1_000_000:
            raise ValueError("invalid turn")
        if phase not in ("reading", "sent", "wait"):
            raise ValueError("invalid input phase")
        if same and turn < previous["turn"]:
            return
        history = previous["history"] if same else []

        def label(field, limit):
            value = row.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError(f"invalid {field}")
            return value

        if phase != "reading":
            ms = row.get("ms")
            if type(ms) is not int or not 0 <= ms <= 180000:
                raise ValueError("invalid time")
            decision = dict(turn=turn, ms=ms, key=label("key", 8), action=label("action", 40))
            history = [decision] + [h for h in history if h["turn"] != turn][:5]
            observation, reason = label("observation", 400), label("reason", 400)
        else:
            observation = previous["observation"] if same else ""
            reason = previous["reason"] if same else ""
        self.state = dict(
            name=name,
            model=label("model", 80),
            phase=phase,
            turn=turn,
            observation=observation,
            reason=reason,
            history=history,
        )
        self.expires = time.monotonic() + 15
