"""Ephemeral, bounded summaries for the OBS browser source."""

import time


class ConsultationOverlay:
    def __init__(self):
        self.sessions = {}

    def read(self):
        now = time.monotonic()
        self.sessions = {k: v for k, v in self.sessions.items() if v[0] > now}
        return {k: row for k, (_, row) in self.sessions.items()}

    def put(self, row):
        def text(data, key, limit):
            value = data.get(key)
            if (
                not isinstance(value, str)
                or len(value) > limit
                or (not value.strip() and key != "advice")
            ):
                raise ValueError(f"invalid {key}")
            return value

        if not isinstance(row, dict) or type(row.get("replay")) is not bool:
            raise ValueError("invalid consultation")
        guid = text(row, "guid", 20)
        name = text(row, "name", 16)
        session = text(row, "session", 40)
        phase = text(row, "phase", 20)
        if not guid.isdecimal() or not name.isalpha() or not session.isalnum():
            raise ValueError("invalid consultation identity")
        key = "replay" if row["replay"] else guid
        old = self.read().get(key)
        if phase == "offline":
            if old and old["session"] == session:
                del self.sessions[key]
            return
        reads = row.get("reads")
        turn, seconds = row.get("turn"), row.get("seconds")
        if (
            phase not in ("investigating", "summarizing", "advice", "failed")
            or type(turn) is not int
            or not 1 <= turn <= 6
            or type(seconds) is not int
            or not 0 <= seconds <= 1_000_000_000
            or not isinstance(reads, list)
            or len(reads) > 5
            or not all(isinstance(r, dict) for r in reads)
        ):
            raise ValueError("invalid consultation update")
        if (
            old
            and old["session"] == session
            and (
                old["turn"] > turn
                or len(old["reads"]) > len(reads)
                or old["phase"] in ("failed", "advice")
            )
        ):
            return
        clean = dict(
            session=session,
            name=name,
            guid=guid,
            phase=phase,
            turn=turn,
            seconds=seconds,
            replay=row["replay"],
            model=text(row, "model", 96),
            subject=text(row, "subject", 180),
            reads=[
                dict(request=text(r, "request", 180), result=text(r, "result", 320)) for r in reads
            ],
            advice=text(row, "advice", 1000),
        )
        if len(self.sessions) >= 80 and not old:
            del self.sessions[next(iter(self.sessions))]
        self.sessions[key] = (
            time.monotonic() + (60 if phase in ("failed", "advice") else 190),
            clean,
        )
