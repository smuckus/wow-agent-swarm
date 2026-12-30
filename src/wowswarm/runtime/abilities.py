"""Private, CPU-only ability choices. A decision lasts until the next opportunity."""

import asyncio
import json
import math
import random
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from wowswarm.client.factions import combat_target_blocker
from wowswarm.client.spells import SpellInfo
from wowswarm.runtime.prediction import (
    PRIVATE_LIMIT,
    Example,
    OutcomeModel,
    fraction,
    power,
    target_unit,
)
from wowswarm.runtime.scheduler import SkillResult


@dataclass(frozen=True)
class Option:
    spell: int
    target: int | None
    prior: float
    name: str
    item: int | None = None
    entry: int | None = None
    gcd_ms: int = 0


def options(
    snapshot: dict, unit: dict, book: Mapping[int, SpellInfo], items=()
) -> Iterator[Option]:
    """Mechanical bindings. Zero is the option to keep swinging or close to melee."""
    me = snapshot["character"]
    hp = max(1, me["max_health"])
    carried = Counter()
    for item in snapshot.get("inventory", ()):
        carried[item["entry"]] += item.get("count", 1)

    def available():
        for row in snapshot["spellbook"]:
            info = book.get(row["id"])
            if info and row["ready"] and not info.passive:
                yield info, row, None
        for item, info in items:
            yield info, item.get("activation", {}), item

    for info, row, item in available():
        sid = info.id
        if "inventory" in snapshot and any(carried[item] < count for item, count in info.reagents):
            continue
        # The headless client does not reconcile forced player splines yet.
        if 96 in info.effects:
            continue
        if info.out_of_combat_only and me.get("in_combat"):
            continue
        binding = info.combat_target
        if item and (info.caster_only or info.nearby_entry):
            binding = "caster"
        if binding == "enemy":
            if (
                not row.get("min_range_yards", 0)
                <= unit["distance"]
                <= (row.get("max_range_yards", row.get("range_yards")) or 0)
            ):
                continue
            target = int(unit["guid"], 16)
        elif binding == "area":
            target = None
        elif binding in ("caster", "friend"):
            target = int(me["guid"], 16) if binding == "friend" else None
        else:
            continue
        # A weak cold-start prior from the tooltip's underlying client data.
        # One tick is observable even when the eventual duration is unknown.
        seconds = max(1, info.cast_ms / 1000, info.global_recovery_ms / 1000)
        heal = (sum(info.base_heal) / 2 if info.base_heal else 0) + info.periodic_heal
        benefit = info.base_damage + info.periodic_damage + min(hp - me["health"], heal)
        resource = me.get("max_" + info.power_type) or 1
        cost = info.power_cost / resource + info.power_cost_percent / 100
        prior = (2 * benefit / hp - 0.15 * cost) / seconds
        yield Option(
            sid,
            target,
            prior,
            item["name"] if item else f"{info.name} {info.rank}".strip(),
            int(item["guid"], 16) if item else None,
            item["entry"] if item else None,
            info.global_recovery_ms,
        )
    yield Option(0, None, 0, "autoattack" if unit["distance"] <= 4 else "approach")


def context(snapshot: dict, unit: dict, previous: int | None, elapsed: float, spell: int) -> dict:
    me = snapshot["character"]
    aura = next((a for u in (me, unit) for a in u.get("auras", ()) if a["spell"] == spell), None)
    x = dict(
        health_fraction=fraction(me, "health") or 0,
        power_fraction=fraction(me, power(me)) or 0,
        health=me["health"],
        target_hp=fraction(unit, "health") or 0,
        target_delta=unit.get("level", 0) - me["level"],
        distance=unit["distance"],
        combat=int(bool(me.get("in_combat"))),
        attackers=sum(
            u.get("target") == me["guid"] and bool(u.get("alive")) for u in snapshot["nearby"]
        ),
        elapsed=min(30, elapsed),
        active_effect=int(aura is not None),
        repeated=int(previous == spell),
    )
    if aura and aura.get("remaining_ms") is not None:
        x["effect_left"] = min(30, aura["remaining_ms"] / 1000)
    return x


def learn_returns(steps: list[dict], terminal: float) -> None:
    """Time-discounted TD(lambda). Only the final transition receives the terminal reward."""
    future = 0
    for i in reversed(range(len(steps))):
        row = steps[i]
        y = row["observed"]
        seconds = y["seconds"]
        reward = (
            2 * y["damage"] / row["max_health"]
            + y["health_change"]
            + 0.15 * y["power_change"]
            - 0.025 * seconds
            - 0.25 * y["failed"]
        )
        y["immediate"] = reward
        future = terminal if i + 1 == len(steps) else 0.7 * future + 0.3 * steps[i + 1]["value"]
        discount = math.exp(-seconds / 5)
        future = reward + discount * future
        y["return"] = future


class AbilityPolicy:
    """Rank the next legal action and update the private model at the end of a bout.

    All movement and casting goes through the scheduler. The policy owns no
    target selection, encounter admission, or retreat decisions.
    """

    def __init__(
        self, player, path, *, seed=None, restore=None, model=None, record=None, on_choice=None
    ):
        self.player = player
        self.path = Path(path)
        self.model = model if model is not None else OutcomeModel()
        self.owner = player.snapshot()["character"]["guid"]
        self.rng = random.Random(seed)
        self.record = record
        self.on_choice = on_choice
        self.memory = []
        self.last = []
        source = Path(restore) if restore else self.path
        if source.exists():
            saved = json.loads(source.read_text())
            if saved["owner"] != self.owner or saved["version"] != 1:
                raise ValueError("Incompatible ability history")
            for sample in saved["examples"]:
                self.memory.append(sample)
                self._learn(Example.from_record(sample))

    @staticmethod
    def _state(x):
        return {k: v for k, v in x.items() if k not in {"active_effect", "effect_left", "repeated"}}

    def _learn(self, example: Example) -> None:
        self.model.learn(example)
        y = example.outcomes
        # Give unseen options the same typical continuation as tried actions
        # in this state. Otherwise future kill credit rewards familiarity alone.
        self.model.learn(
            Example(
                "ability:continuation",
                self._state(example.inputs),
                {"future": y["return"] - y["immediate"]},
            )
        )

    def choose(
        self, snapshot, unit, book, previous, elapsed, *, pending=None
    ) -> tuple[Option, dict]:
        began = time.process_time()
        ranked = []
        state = self._state(context(snapshot, unit, previous, elapsed, 0))
        future = self.model.predict("ability:continuation", state).mean.get("future", 0)
        items = self.player.combat_items(snapshot) if snapshot.get("inventory") else ()
        for opt in options(snapshot, unit, book, items):
            key = f"ability:{opt.spell}" if opt.spell else "ability:" + opt.name
            if opt.item is not None:
                key = f"ability:item:{opt.entry}"
            x = context(snapshot, unit, previous, elapsed, opt.spell)
            est = self.model.predict(key, x, pending=pending.get(key, ()) if pending else ())
            support = est.support.get("return", 0)
            score = est.adjusted("return", opt.prior + future)
            ranked.append((opt, key, x, score, support))
        # Prefer no extra input on an exact tie.
        best = max(ranked, key=lambda item: (item[3], not item[0].spell))
        # Occasional probes weighted toward choices with little nearby evidence.
        pick = best
        if len(ranked) > 1 and self.rng.random() < 0.18 / math.sqrt(1 + best[4]):
            pick = self.rng.choices(ranked, weights=[1 / (1 + r[4]) for r in ranked])[0]
        if self.on_choice:
            # Rank with the policy's exact tie-break, before rounding for display.
            ordered = sorted(ranked, key=lambda item: (item[3], not item[0].spell), reverse=True)
            self.on_choice(
                [
                    dict(action=r[0].name, score=round(r[3], 4), selected=r is pick, rank=i)
                    for i, r in enumerate(ordered, 1)
                    if i <= 3 or r is pick
                ]
            )
        opt, key, x, value, support = pick
        return opt, dict(
            action=key,
            spell=opt.spell,
            name=opt.name,
            **({"item": opt.entry} if opt.item is not None else {}),
            inputs=x,
            value=value,
            support=support,
            greedy=best[0].name,
            cold=max(ranked, key=lambda item: (item[0].prior, not item[0].spell))[0].name,
            explored=pick != best,
            alternatives=[(o.name, round(v, 4), round(s, 2)) for o, _, _, v, s in ranked],
            cpu_ms=(time.process_time() - began) * 1000,
        )

    def _damage(self, steps, events, target):
        # Rebuild from the journal so a late missile updates its launch once.
        for row in steps:
            row["observed"]["damage"] = 0
            row.pop("melee", None)
            row.pop("spell_damage", None)
        # A missile can land during the next cast of the same ability.
        # Bind by launch sequence, not button press or current action.
        launches = {}
        for event in events:
            seq = event["sequence"]
            if event["kind"] == "spell_launched" and event.get("caster") == self.owner:
                for step in reversed(steps):
                    if (
                        step["cursor"] < seq
                        and step["spell"] == event["spell"]
                        and step["result"] in ("launched", "started")
                    ):
                        launches[event["spell"]] = step
                        break
            if event.get("attacker") != self.owner or event.get("target") != target:
                continue
            if event["kind"] == "melee":
                step = next((s for s in reversed(steps) if s["cursor"] < seq), None)
            else:
                step = launches.get(event.get("spell"))
            if step:
                # The reward includes swings during this interval. Log their
                # contribution separately so a buff is never reported as a hit.
                kind = event["kind"]
                step[kind] = step.get(kind, 0) + event.get("damage", 0)
                step["observed"]["damage"] += event.get("damage", 0)

    def _pending(self, steps, events, target):
        """Provisional TD estimates, replaced on the next decision or settlement."""
        self._damage(steps, events, target)
        learn_returns(steps, steps[-1]["value"])
        samples = defaultdict(list)
        for row in steps:
            key = row["action"]
            samples[key].append(Example(key, row["inputs"], row["observed"]))
        return samples

    def finish(self, steps, events, target, terminal):
        self._damage(steps, events, target)
        # The previous missile killing the target may cancel the next cast.
        # Keep its receipt in the trace but don't train on that truncated attempt.
        training = steps
        if terminal is None:
            # No victory/death evidence. Bootstrap from the last decision,
            # excluding its potentially truncated result from durable memory.
            training = steps[:-1]
            steps[-1]["censored"] = True
        elif (
            terminal > 0
            and len(steps) > 1
            and steps[-1]["observed"]["failed"]
            and steps[-1]["reason"] in ("bad_targets", "interrupted", "not_visible")
        ):
            steps[-1]["censored"] = True
            training = steps[:-1]
        learn_returns(training, steps[-1]["value"] if terminal is None else terminal)
        for row in training:
            sample = Example(row["action"], row["inputs"], row["observed"])
            self._learn(sample)
            self.memory.append(asdict(sample))
        self.last = steps
        if self.record:
            self.record("ability_choices", target=target, terminal=terminal, steps=steps)
        # Preserve each ability's kernel window and chronological order so
        # continuation estimates also survive a restart.
        counts = Counter()
        kept = []
        for sample in reversed(self.memory):
            counts[sample["action"]] += 1
            if counts[sample["action"]] <= PRIVATE_LIMIT:
                kept.append(sample)
        self.memory = kept[::-1]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(version=1, owner=self.owner, examples=list(self.memory))))
        tmp.replace(self.path)

    async def fight(self, ctx, target: str, approach) -> SkillResult:
        guid = int(target, 16)
        book = self.player.combat_metadata()
        steps = []
        start = time.monotonic()
        initial = ctx.snapshot(radius=130)

        def events():
            return self.player.events(
                ("melee", "spell_launched", "spell_damage"), after=initial["event_sequence"]
            )

        melee = False
        terminal = None
        try:
            async with asyncio.timeout(45):
                while True:
                    snap = ctx.snapshot(radius=130)
                    me = snap["character"]
                    unit = target_unit(snap, target)
                    if not me or snap["journal_id"] != initial["journal_id"]:
                        return SkillResult("needs_replan", "combat observation interrupted")
                    if not me["alive"]:
                        terminal = -2
                        return SkillResult("needs_replan", "character died in combat")
                    if unit is None:
                        return SkillResult("needs_replan", "fight target left observation range")
                    if not unit["alive"]:
                        terminal = 1
                        return SkillResult("done", f"defeated {unit.get('name') or target}")
                    if blocker := combat_target_blocker(unit):
                        return SkillResult("needs_replan", blocker)
                    if unit["distance"] <= 4 and not melee:
                        await ctx.action("face", guid)
                        receipt = await ctx.action("attack", guid)
                        if receipt["result"] == "target_died":
                            terminal = 1
                            return SkillResult("done", f"defeated {unit.get('name') or target}")
                        if receipt["result"] != "started":
                            return SkillResult(
                                "needs_replan", receipt.get("reason") or receipt["result"]
                            )
                        melee = True
                        continue
                    if snap.get("active_cast") or snap.get("channel"):
                        await asyncio.sleep(0.1)
                        continue
                    then = time.monotonic()
                    opt, row = self.choose(
                        snap,
                        unit,
                        book,
                        steps[-1]["spell"] if steps else None,
                        then - start,
                        pending=self._pending(steps, events(), target) if steps else None,
                    )
                    if opt.spell:
                        await ctx.action("face", guid)
                        if opt.item is None:
                            receipt = await ctx.action("cast", opt.spell, opt.target)
                        else:
                            receipt = await ctx.action("use_item", opt.item, opt.target)
                        outcome = receipt["result"]
                        if outcome == "launched":
                            # A launch may precede impact and the global cooldown.
                            pause = opt.gcd_ms / 1000 - (time.monotonic() - then)
                            await asyncio.sleep(max(0.24, pause))
                        else:
                            await asyncio.sleep(0.15)
                    elif unit["distance"] > 4:
                        moved = await approach(ctx, unit, distance=3)
                        if moved.status != "done":
                            observed = target_unit(ctx.snapshot(radius=130), target)
                            if not observed or observed["alive"]:
                                return moved
                        outcome = "moved"
                    else:
                        await ctx.action("face", guid)
                        await asyncio.sleep(1)
                        outcome = "waited"
                    updated = ctx.snapshot(radius=130)
                    after = updated["character"]
                    if not after or updated["journal_id"] != initial["journal_id"]:
                        return SkillResult("needs_replan", "combat observation interrupted")
                    resource = power(me)
                    row.update(
                        cursor=snap["event_sequence"],
                        result=outcome,
                        reason=receipt.get("reason") if opt.spell else None,
                        max_health=me["max_health"],
                        observed=dict(
                            seconds=time.monotonic() - then,
                            failed=int(outcome == "failed"),
                            damage=0,
                            health_change=(after["health"] - me["health"]) / me["max_health"],
                            power_change=(after.get(resource, 0) - me.get(resource, 0))
                            / (me.get("max_" + resource) or 1),
                        ),
                    )
                    steps.append(row)
        except TimeoutError:
            if melee:
                await ctx.action("stop_attack")
            return SkillResult("needs_replan", "fight timed out")
        finally:
            if self.on_choice:
                self.on_choice([])
            self.last = steps
            if terminal is None and len(steps) == 1 and self.record:
                self.record("ability_choices", target=target, terminal=None, steps=steps)
            if steps and (terminal is not None or len(steps) > 1):
                self.finish(steps, events(), target, terminal)
