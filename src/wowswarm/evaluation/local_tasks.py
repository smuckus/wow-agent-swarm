"""Starter agent policy for earning quest rewards using client observations alone."""

import math
import time
from collections import deque
from dataclasses import asdict

from wowswarm.client.factions import combat_target_blocker
from wowswarm.runtime.commitment import forecast
from wowswarm.runtime.consequences import context
from wowswarm.runtime.navigation_recovery import blocked_routes
from wowswarm.runtime.objective_outcomes import outstanding, predictions
from wowswarm.runtime.prediction import features, target_unit
from wowswarm.runtime.services import search_satisfied
from wowswarm.runtime.task_planner import Fact, Operator, alternatives

from . import peer_help, social_actions
from .local_actions import LocalActions
from .local_adventuring import Adventuring
from .local_bindings import bindings
from .local_navigation import reachable_bearings
from .quest_skills import EXPLORATION_HEADINGS, HEADINGS, SCOUT_OFF_MESH
from .starter_tactics import exploration_value, objective_value, value


def plan_subject(state, inputs):
    """Label a choice from the same observation that grounded it."""
    target = inputs.get("target")
    if target:
        for unit in state.get("nearby", ()):
            if unit.get("guid") == target and unit.get("name"):
                return unit["name"]
        if isinstance(target, str) and not target.startswith("0x"):
            return target
    quest = inputs.get("quest")
    if quest:
        return state.get("quests", {}).get(quest, {}).get("title", "")
    item = inputs.get("item")
    if item:
        for row in state.get("inventory", ()):
            if item in (row.get("guid"), row.get("entry")):
                return row.get("name", "")
    return ""


class LocalQuestPlanner:
    """Build short plans, execute one skill and ground the next plan afresh."""

    def __init__(self, *, sustained=False, focus_quest=None):
        self.focus_quest = focus_quest
        self.adventure = Adventuring() if sustained else None
        self.scores = {}
        self.matches = {}
        self.fights = {}
        self.threshold = None
        self.recent_uses = deque(maxlen=32)
        self.visits = deque(maxlen=256)
        self.recovery_due = {}
        self.probe_request = None
        self.probe_cache = None
        self.pull_assessments = {}

    async def preview_moves(self, player):
        key, self.probe_request = self.probe_request, None
        self.probe_cache = (key, await reachable_bearings(player, key[1]), time.monotonic())

    async def prepare(self, state, sightings, score, threshold, entries=()):
        """Score unseen text off the network loop. Reobserve before using the results."""
        import asyncio

        self.threshold = threshold
        self.matches, self.fights, missing = bindings(state, sightings, self.scores, entries)
        if not missing:
            return True
        for start in range(0, len(missing), 16):
            batch = missing[start : start + 16]
            values = await asyncio.to_thread(score, batch)
            self.scores.update(zip(batch, values, strict=True))
        return False

    def recovery_options(self, state, recent, now):
        char = state["character"]
        if (
            not char.get("position")
            or char.get("in_combat")
            or state.get("transport")
            or not (blocked := blocked_routes(char["position"], recent))
        ):
            return
        # A failed search for a viewpoint can mean all viewpoints have
        # already been visited. Require actual movement failures too.
        if not any(
            row["result"] in ("no route", "partial") or "off mesh" in (row["result"] or "").lower()
            for row in blocked
        ):
            return
        last = recent[-1]
        walk_failed = (
            last["action"] == "walk_out_of_obstacle" and last["result"] == "No walkable exit found."
        )
        relocation_failed = (
            last["action"] == "request_unstuck" and last.get("status") == "needs_replan"
        )
        if walk_failed or relocation_failed:
            if walk_failed and now >= self.recovery_due.get("request_unstuck", 0):
                yield "request_unstuck", {}, Fact("moved")
            home = (state.get("home_travel") or {}).get("call")
            if home and now >= self.recovery_due.get("use", 0):
                args = {k: v for k, v in home.items() if k != "action"}
                yield "use", args, Fact("used", args["item"])
        elif now >= self.recovery_due.get("walk_out_of_obstacle", 0):
            yield "walk_out_of_obstacle", {}, Fact("moved")

    def choose(
        self,
        state,
        entries,
        selectors,
        effects,
        model=None,
        *,
        sightings=None,
        recent=(),
        specs=None,
        blocked=(),
        assess_pull=None,
        require_routes=False,
    ):
        self.pull_assessments.clear()
        if state.get("channel") or state.get("active_cast"):
            return None, []
        space = LocalActions(state, specs, selectors, entries, blocked) if specs else None
        adventure = self.adventure
        blocked_approaches = set()
        if adventure:
            now = time.monotonic()
            needs = adventure.observe(state, now, focus_quest=self.focus_quest)
            blocked_approaches = adventure.unavailable_approaches(state, now)
        blocked_rewards = adventure.blocked_rewards if adventure else {}
        blocked_recipients = {recipient for _, recipient in blocked_rewards.values()}
        log = state["quest_log"]
        if self.focus_quest is not None:
            log = {q: row for q, row in log.items() if q == self.focus_quest}
        visible = [u for u in state["nearby"] if u.get("alive") and u.get("name")]
        char = state["character"]
        pos = char.get("position") or {}
        here = None
        if char.get("alive") and all(pos.get(k) is not None for k in ("x", "y", "z")):
            here = (pos["x"], pos["y"], pos["z"])
            last = self.visits[-1] if self.visits else None
            if not last or last[0] != char["map_id"] or math.dist(here, last[1]) >= 5:
                self.visits.append((char["map_id"], here))
        goals, known, actions = {}, set(), []
        dialog = state.get("dialog") or {}
        if dialog.get("guid") is not None:
            for unit in visible:
                if (
                    str(unit.get("guid", "")).startswith("0x")
                    and int(unit["guid"], 16) == dialog["guid"]
                    and unit.get("distance", math.inf) <= 6
                ):
                    known.add(Fact("dialog", unit["guid"]))
        contracts = {}
        use_keys = {}
        objectives = list(outstanding(state))
        attempts = {}
        evidence = {}
        pursuing = bool(log or entries)

        def want(kind, subject):
            goals[Fact(kind, subject)] = 1

        pulls = self.pull_assessments

        def operator(skill, args, *, needs=()):
            if skill not in contracts:
                contracts[skill] = effects(skill)
            if skill == "explore_for" and search_satisfied(
                state, args["target"], args.get("target_kind", "any")
            ):
                return None
            if assess_pull and skill in ("fight", "engage"):
                key = skill, args["target"]
                if key not in pulls:
                    pulls[key] = assess_pull(state, *key)
                if pulls[key] != "proceed":
                    return None
            if skill in {
                "walk_out_of_obstacle",
                "leave_water",
            } and time.monotonic() < self.recovery_due.get(skill, 0):
                return None
            if (
                skill in {"talk", "approach_known_target", "explore_for", "open_trainer"}
                and str(args.get("target", "")).casefold() in blocked_approaches
            ):
                return None
            produces = frozenset(
                Fact(effect.kind, args.get(effect.input))
                for effect in contracts[skill]
                if effect.input is None or effect.input in args or effect.kind == "repaired"
            )
            if produces:
                return Operator(skill, args, frozenset(needs), produces)

        def propose(skill, args, **kwargs):
            if action := operator(skill, args, **kwargs):
                actions.append(action)

        def offer(skill, args, kind, *, quest=None):
            if quest is not None:
                attempts.setdefault(args["target"], set()).add(quest)
            propose(skill, args)
            for effect in contracts[skill]:
                if effect.kind == kind:
                    want(kind, args.get(effect.input))

        if not char["alive"]:
            want("revived", None)
            propose("recover_corpse", {})
        else:
            dots = state.get("minimap_turn_ins", ()) if log else ()
            for quest in log:
                if quest in blocked_rewards:
                    continue
                known.add(Fact("accepted", quest))
                want("rewarded", quest)
                info = state.get("quests", {}).get(quest, {})
                if not info.get("objective_text"):
                    want("read", quest)
                    propose("read", {"quest": quest})
                if log[quest].get("failed"):
                    continue
                bound_item_target = None
                match = self.matches.get(quest)
                if match and match[0] > self.threshold:
                    _, candidate, unit, item = match
                    name = candidate["target"]
                    if candidate["skill"] == "turn_in":
                        offers = [
                            c for c in entries if c["action"] == "turn_in" and c["quest"] == quest
                        ]
                        if offers:
                            continue
                        if unit.get("guid") and name in selectors.get("talk", ("", ()))[1]:
                            offer("talk", {"target": unit["guid"]}, "dialog")
                        elif name in selectors.get("approach_known_target", ("", ()))[1]:
                            offer("approach_known_target", {"target": name}, "approached")
                    elif candidate["skill"] == "fight":
                        for score, mob in sorted(
                            self.fights[quest].values(), key=lambda pair: -pair[0]
                        ):
                            if score > self.threshold:
                                offer("fight", {"target": mob["guid"]}, "defeated", quest=quest)
                    else:
                        bound_item_target = name
                        guid = unit["guid"]
                        key = (quest, item["entry"], guid)
                        if any(k == key and time.monotonic() - t < 30 for k, t in self.recent_uses):
                            continue
                        args = {"item": item["entry"]}
                        if guid != "self" and not candidate["implicit"]:
                            args["target"] = guid
                        if unit["distance"] > (item["activation"].get("range_yards") or 4):
                            propose("approach_known_target", {"target": guid})
                            propose("use", args, needs=[Fact("approached", guid)])
                        else:
                            propose("use", args)
                            use_keys[tuple(sorted(args.items()))] = key
                        want("used", item["entry"])
                if log[quest].get("complete"):
                    continue
                for row in info.get("objectives") or ():
                    if (row.get("kill_count") or 0) <= (row.get("server_count") or 0):
                        continue
                    name = row.get("target_name")
                    # A creature counter can also track item activations. Respect a
                    # current MiniLM binding, including a dead or friendly target.
                    if name and name != bound_item_target:
                        offer(
                            "explore_for",
                            {"target": name, "quest": quest, "target_kind": "attackable"},
                            "sighted",
                        )

            for call in entries:
                skill = call["action"]
                if skill not in ("accept", "turn_in"):
                    continue
                args = {k: v for k, v in call.items() if k != "action"}
                quest = args["quest"]
                if skill == "accept" and quest not in log and self.focus_quest is None:
                    want("accepted", quest)
                    propose(skill, args)
                elif skill == "turn_in" and quest in log and quest not in blocked_rewards:
                    propose(skill, args, needs=[Fact("accepted", quest)])

            # An icon is evidence for inspecting a dialog, never a binding
            # between a particular quest and its recipient.
            for unit in visible:
                marker = unit.get("quest_marker")
                available = self.focus_quest is None and unit.get("quest_status") == "available"
                reward = marker in ("yellow_question_mark", "blue_question_mark")
                if reward and (
                    unit["name"].casefold() in blocked_recipients
                    or unit["guid"].casefold() in blocked_recipients
                ):
                    continue
                if not ((reward and log) or available):
                    continue
                if unit["name"] not in selectors["talk"][1]:
                    continue
                target = unit["guid"]
                want("dialog", target)
                propose("talk", {"target": target})

            for dot in dots:
                target = dot.get("name")
                if (
                    not target
                    or target.casefold() in blocked_recipients
                    or any(u["name"] == target for u in visible)
                ):
                    continue
                # Tentative chain. The second action is never dispatched
                # unless the NPC actually becomes visible and actionable.
                want("dialog", target)
                propose("talk", {"target": target}, needs=[Fact("approached", target)])
                if target in selectors["approach_known_target"][1]:
                    propose("approach_known_target", {"target": target})
                else:
                    offer("explore_for", {"target": target, "target_kind": "living"}, "sighted")

            if adventure:
                adventure.candidates(state, needs, selectors, sightings or {}, offer)

        # A named exploration objective competes with all other local work.
        # Each invocation plans a new route from the latest terrain and coverage.
        coach = adventure.consultant if adventure else None
        exploration = None
        if coach and hasattr(coach, "objective") and space and (step := coach.objective(state)):
            try:
                skill, args = space.ground(step)
            except ValueError as exc:
                coach.unavailable(str(exc))
            else:
                exploration = operator(skill, args)
                if exploration:
                    actions.append(exploration)
                    want("sighted", args["target"])

        def estimate(action):
            if model is None:
                return 0
            key = "skill:" + action.skill
            target = action.inputs.get("target")
            inputs = features(state, target=target) | context(state, key, action.inputs)
            fight = action.skill == "fight"
            est = (
                forecast(model, state, target, inputs, key) if fight else model.predict(key, inputs)
            )
            progress = None
            if fight and pursuing:
                relevant = [o for o in objectives if o[0] in attempts.get(target, ())]
                unit = target_unit(state, target)
                rows = list(predictions(model, relevant, unit)) if unit else []
                for row in rows:
                    row["exploration"] = exploration_value(row)
                evidence[target] = rows
                progress = objective_value(rows)
            return value(est, reserve=fight, pursuing=pursuing, progress_value=progress)

        if "rest" in pulls.values():
            offer("rest", {}, "healed")
        ranked = alternatives(known, goals, actions, estimate=estimate, limit=len(actions))
        recovery = []
        if adventure and char["alive"]:
            recovery = list(self.recovery_options(state, recent, now))
            if recovery:
                adventure.blockers.append(dict(reason="blocked_routes"))
                # Score each recovery option separately. Raising the value
                # of all movement would reward the same failed scout.
                for skill, args, goal in recovery:
                    if op := operator(skill, args):
                        ranked.extend(alternatives(known, {goal: 1}, [op], estimate=estimate))
                ranked.sort(key=lambda c: c.score, reverse=True)
        if char["alive"] and not ranked:
            # Compare unguided exploration and nearby encounters using private outcomes.
            def coverage(args):
                heading = args["heading"]
                if not here:
                    return 0
                angle = math.radians(EXPLORATION_HEADINGS[heading])
                end = (
                    here[0] + args["yards"] * math.cos(angle),
                    here[1] + args["yards"] * math.sin(angle),
                    here[2],
                )
                return min(
                    (math.dist(end, p) for m, p in self.visits if m == char["map_id"]), default=0
                )

            pursuing = self.focus_quest is not None
            goals, actions = {}, []
            if adventure and self.focus_quest is None:
                for u in visible:
                    if (
                        u.get("type") == "creature"
                        and u.get("claim") != "other"
                        and not combat_target_blocker(u)
                    ):
                        offer("fight", {"target": u["guid"]}, "defeated")
            if "rest" in pulls.values():
                offer("rest", {}, "healed")
            want("discovered", None)
            probes = (
                space.calls("move_by_bearing", yards=30)
                if space
                else (dict(heading=heading, yards=30) for heading in HEADINGS)
            )
            if require_routes and here:
                key = char["map_id"], here
                cache = self.probe_cache
                if cache and cache[0] == key and time.monotonic() - cache[2] < 15:
                    probes = cache[1]
                else:
                    self.probe_request = key
                    probes = ()
            # A failed projection rules out this endpoint from this position.
            # Other distances and bearings remain candidates.
            off_mesh = [
                r["args"]
                for r in recent[-18:]
                if here
                and r["action"] == "move_by_bearing"
                and r.get("position")
                and math.dist(here[:2], r["position"]) <= 1
                and r.get("result") == SCOUT_OFF_MESH
            ]
            for args in sorted(probes, key=coverage, reverse=True):
                if args not in off_mesh:
                    propose("move_by_bearing", args)
            ranked = alternatives(known, goals, actions, estimate=estimate)
        if adventure and char["alive"]:
            supported = []
            # Keep optional exits out of baseline scoring. A peer can suggest a
            # supported movement method, never a destination behind an obstacle.
            peer_actions = list(actions)
            if adventure.advice:
                if here and not char.get("in_combat") and not state.get("transport"):
                    for name in ("walk_out_of_obstacle", "leave_water"):
                        if name == "leave_water" and not state.get("breath"):
                            continue
                        if now >= self.recovery_due.get(name, 0) and (
                            exit_op := operator(name, {})
                        ):
                            peer_actions.append(exit_op)
                adventure.advice.options = peer_help.options(peer_actions, state)
            for advice in (adventure.consultant, adventure.advice):
                if advice is None:
                    continue
                control = max(ranked, key=lambda c: c.score).steps[0] if ranked else None
                advice.chosen = None
                for thread, tip, step in advice.suggestions(state):
                    if tip.get("help") and not peer_help.active(
                        tip["help"],
                        advice.ledger,
                        state,
                        dict(adventure.context, blockers=adventure.blockers),
                    ):
                        continue
                    allowed = peer_actions if tip.get("help") else actions
                    direct = space is not None and advice is adventure.consultant
                    if direct:
                        try:
                            call = space.ground(step)
                        except ValueError as exc:
                            tip["last_rejection"] = dict(step=step, reason=str(exc))
                            advice.audit(
                                "consultation_unavailable",
                                episode=thread,
                                step=step,
                                reason=str(exc),
                            )
                            continue
                    else:
                        call = social_actions.ground(step, state, selectors, allowed, tip["quest"])
                    if not call:
                        continue
                    skill, args = call
                    op = (
                        None
                        if direct
                        else next(
                            (a for a in allowed if a.skill == skill and a.inputs == args), None
                        )
                    )
                    if not op and (direct or skill in social_actions.EXPLORE):
                        op = operator(skill, args)
                    if direct and not op and not contracts[skill]:
                        # No observable effect contract (e.g. wait). Dispatch is
                        # possible, but this does not count as a verified effect.
                        op = Operator(skill, args, frozenset(), frozenset({Fact("attempt", skill)}))
                    if not op:
                        continue
                    objective = min(op.produces, key=lambda f: f.kind)
                    candidate = alternatives(known, {objective: 1}, [op], estimate=estimate)
                    if not candidate:
                        continue
                    supported.append((op, thread, advice, control))
                    if any(c.steps[0] == op and c.score > candidate[0].score for c in ranked):
                        continue
                    ranked = [c for c in ranked if c.steps[0] != op]
                    ranked.insert(0, candidate[0])
            ranked = sorted(ranked, key=lambda c: c.score, reverse=True)[:8]
            for op, thread, advice, control in supported:
                if op == ranked[0].steps[0]:
                    advice.selected(
                        thread,
                        op,
                        dict(skill=control.skill, args=control.inputs) if control else None,
                    )
                    break
        ranked = ranked[:8]
        if ranked:
            self.probe_request = None
        if exploration and ranked and ranked[0].steps[0] == exploration and not coach.chosen:
            coach.selected(coach.scope["episode"], exploration, None)
        if adventure and not self.probe_request:
            adventure.selected(ranked[0].steps[0] if ranked else None, state)
        if not ranked:
            return None, []
        selected = ranked[0].steps[0]
        inputs = tuple(sorted(selected.inputs.items()))
        if (
            adventure
            and char["alive"]
            and (
                selected.skill in {"walk_out_of_obstacle", "leave_water"}
                or any(
                    selected.skill == skill and selected.inputs == args
                    for skill, args, _ in recovery
                )
            )
        ):
            self.recovery_due[selected.skill] = time.monotonic() + (
                300 if selected.skill == "request_unstuck" else 30
            )
        if selected.skill == "use" and inputs in use_keys:
            self.recent_uses.append((use_keys[inputs], time.monotonic()))
        return selected, [
            dict(
                goal=asdict(plan.goal),
                subject=plan_subject(state, plan.steps[0].inputs),
                score=round(plan.score, 4),
                **(
                    {"objectives": evidence[plan.steps[0].inputs["target"]]}
                    if plan.steps[0].skill == "fight"
                    and plan.steps[0].inputs.get("target") in evidence
                    else {}
                ),
                steps=[{"action": a.skill, **a.inputs} for a in plan.steps],
            )
            for plan in ranked
        ]
