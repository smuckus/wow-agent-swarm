"""Starter agent policy for earning quest rewards using client observations alone."""

import math
import time
from collections import deque
from dataclasses import asdict

from wowswarm.client.quests import ready_for_turn_in
from wowswarm.runtime.commitment import forecast
from wowswarm.runtime.consequences import bearing_context, context
from wowswarm.runtime.navigation_recovery import blocked_routes
from wowswarm.runtime.objective_outcomes import outstanding, predictions, quest_forecast
from wowswarm.runtime.prediction import binding_key, features, target_unit
from wowswarm.runtime.services import search_satisfied
from wowswarm.runtime.task_planner import Fact, Operator, alternatives

from . import peer_help, social_actions
from .local_actions import LocalActions
from .local_adventuring import Adventuring
from .local_bindings import bindings
from .local_navigation import CandidatePaths, reachable_bearings
from .local_proposals import Proposals
from .quest_skills import EXPLORATION_HEADINGS, HEADINGS, SCOUT_OFF_MESH
from .starter_tactics import (
    MAX_EXPLORATION,
    attributable,
    exploration_value,
    objective_value,
    value,
    xp_value,
)


def plan_subject(state, inputs):
    """Label a choice from the same observation that grounded it."""
    target = inputs.get("target")
    if target:
        for unit in state.get("nearby", ()):
            if unit.get("guid") == target and unit.get("name"):
                return unit["name"]
        if isinstance(target, str) and not target.startswith("0x"):
            return target
    if inputs.get("destination"):
        return inputs["destination"]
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
        self.paths = CandidatePaths()
        self.proposals = Proposals()
        self.pull_assessments = {}

    async def preview_moves(self, player):
        if self.paths.pending:
            await self.paths.preview(player)
            return
        key, self.probe_request = self.probe_request, None
        paths = {}
        moves = await reachable_bearings(player, key[1], paths=paths)
        self.probe_cache = (key, moves, time.monotonic(), paths)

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
        assess_route=None,
        require_routes=False,
    ):
        self.pull_assessments.clear()
        if state.get("channel") or state.get("active_cast"):
            return None, []
        registered = specs is not None
        if specs is None:
            from .quest_baseline import SCENARIO_SKILLS, SKILL_SPECS

            specs = {
                **SKILL_SPECS,
                **{s: SCENARIO_SKILLS[s] for s in selectors if s in SCENARIO_SKILLS},
            }
        space = LocalActions(state, specs, selectors, entries, blocked)
        adventure = self.adventure
        blocked_approaches = set()
        if adventure:
            now = time.monotonic()
            needs = adventure.observe(state, now, focus_quest=self.focus_quest)
            blocked_approaches = adventure.unavailable_approaches(state, now)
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
        intents = {}
        forecasts = {}
        evidence = {}
        pursuing = bool(log or entries)

        def want(kind, subject):
            goals[Fact(kind, subject)] = 1

        pulls = self.pull_assessments

        def contract(skill):
            if skill not in contracts:
                contracts[skill] = () if skill in blocked else (effects(skill) or ())
            return contracts[skill]

        def operator(skill, args, *, needs=()):
            if not contract(skill):
                return None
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
                if (effect.input is None or effect.input in args or effect.kind == "repaired")
                and isinstance(args.get(effect.input), (str, int, type(None)))
            )
            if produces:
                return Operator(skill, args, frozenset(needs), produces)

        def nominate(action, kind=None):
            # Use the first unmet declared effect unless a caller needs a
            # particular outcome (e.g. defeated instead of merely damaged).
            for effect in contracts[action.skill]:
                if kind is None or effect.kind == kind:
                    fact = Fact(effect.kind, action.inputs.get(effect.input))
                    if (
                        isinstance(fact.subject, (str, int, type(None)))
                        and fact in action.produces
                        and fact not in known
                    ):
                        goals[fact] = 1
                        break

        def propose(skill, args, *, for_quest=None, **kwargs):
            if action := operator(skill, args, **kwargs):
                actions.append(action)
                q = args.get("quest", for_quest)
                if q in log:
                    intents.setdefault((skill, binding_key(args)), set()).add(q)
                return action

        def offer(skill, args, kind=None, *, quest=None):
            if action := propose(skill, args, for_quest=quest):
                nominate(action, kind)

        sources = {}
        if not char["alive"]:
            want("revived", None)
            propose("recover_corpse", {})
        else:
            dots = state.get("minimap_turn_ins", ()) if log else ()
            for quest in log:
                known.add(Fact("accepted", quest))
                want("rewarded", quest)
                info = state.get("quests", {}).get(quest, {})
                if not info.get("objective_text"):
                    offer("read", {"quest": quest})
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
                            offer("talk", {"target": unit["guid"]}, quest=quest)
                        elif name in selectors.get("approach_known_target", ("", ()))[1]:
                            offer("approach_known_target", {"target": name}, quest=quest)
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
                            propose("approach_known_target", {"target": guid}, for_quest=quest)
                            propose("use", args, needs=[Fact("approached", guid)], for_quest=quest)
                        else:
                            propose("use", args, for_quest=quest)
                            use_keys[tuple(sorted(args.items()))] = key
                        want("used", item["entry"])
                if ready_for_turn_in(state, quest):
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
                        )

            for call in entries:
                skill = call["action"]
                if skill not in ("accept", "turn_in"):
                    continue
                args = {k: v for k, v in call.items() if k != "action"}
                quest = args["quest"]
                if skill == "accept" and quest not in log and self.focus_quest is None:
                    offer(skill, args)
                elif skill == "turn_in" and quest in log:
                    propose(skill, args, needs=[Fact("accepted", quest)])

            # An icon is evidence for inspecting a dialog, never a binding
            # between a particular quest and its recipient.
            for unit in visible:
                marker = unit.get("quest_marker")
                available = self.focus_quest is None and unit.get("quest_status") == "available"
                reward = marker in ("yellow_question_mark", "blue_question_mark")
                if not ((reward and log) or available):
                    continue
                if unit["name"] not in selectors["talk"][1]:
                    continue
                offer("talk", {"target": unit["guid"]})

            for dot in dots:
                target = dot.get("name")
                if not target or any(u["name"] == target for u in visible):
                    continue
                # Tentative chain. The second action is never dispatched
                # unless the NPC actually becomes visible and actionable.
                want("dialog", target)
                propose("talk", {"target": target}, needs=[Fact("approached", target)])
                if target in selectors["approach_known_target"][1]:
                    propose("approach_known_target", {"target": target})
                else:
                    offer("explore_for", {"target": target, "target_kind": "living"})

            if adventure:
                sources = adventure.candidates(
                    state, needs, selectors, sightings or {}, offer, model
                )

        # A named exploration objective competes with all other local work.
        # Each invocation plans a new route from the latest terrain and coverage.
        coach = adventure.consultant if adventure else None
        exploration = None
        if (
            registered
            and coach
            and hasattr(coach, "objective")
            and (step := coach.objective(state))
        ):
            try:
                skill, args = space.ground(step)
            except ValueError as exc:
                coach.unavailable(str(exc))
            else:
                exploration = operator(skill, args)
                if exploration:
                    actions.append(exploration)
                    want("sighted", args["target"])

        movement = {}

        def estimate(action):
            if model is None:
                return 0
            if adventure and action.skill in (
                "discard",
                "sell",
                "approach_known_target",
                "explore_for",
            ):
                key = (action.skill, action.inputs.get("target"), action.inputs.get("item"))
                if key in adventure.inventory.gains:
                    return adventure.inventory.gains[key]
            if adventure and action.skill == "equip" and "slot" in action.inputs:
                gain = adventure.equip_gains.get((action.inputs["item"], action.inputs["slot"]))
                if gain is not None:
                    return gain
            key = "skill:" + action.skill
            target = action.inputs.get("target")
            inputs = features(state, target=target) | context(state, key, action.inputs)
            if action.skill == "move_by_bearing":
                bearing, loc = bearing_context(state, action.inputs, model)
                est = model.predict(key, inputs | bearing, location=loc)
                novelty = bearing.get("novel_yards", 0)
                bonus = (
                    MAX_EXPLORATION
                    * min(1, novelty / 30)
                    * est.adjusted("effect:moved", 1)
                    / math.sqrt(1 + est.support.get("effect:discovered", 0))
                )
                movement[id(action)] = dict(
                    novel_yards=round(novelty, 2),
                    exploration=round(bonus, 4),
                    discovered=est.mean.get("effect:discovered"),
                )
                return value(est, pursuing=pursuing) + bonus
            fight = action.skill == "fight"
            est = (
                forecast(model, state, target, inputs, key)
                if fight
                else model.predict(
                    key, inputs, binding=binding_key(action.inputs), project=attributable
                )
            )
            progress = None
            related = intents.get((action.skill, binding_key(action.inputs)))
            if fight and related:
                relevant = [o for o in objectives if o[0] in related]
                unit = target_unit(state, target)
                rows = list(predictions(model, relevant, unit)) if unit else []
                for row in rows:
                    row["exploration"] = exploration_value(row)
                evidence[target] = rows
                progress = objective_value(rows)
            score = value(
                est,
                reserve=fight,
                pursuing=bool(related) or self.focus_quest is not None,
                progress_value=progress,
            )
            if related and pursuing:
                rows = [quest_forecast(model, state, q, action.skill) for q in sorted(related)]
                forecasts[id(action)] = rows
                score += xp_value(max(r["expected_xp"] for r in rows))
            return score

        # Generate from the catalog on every ordinary decision, even while
        # pursuing an active objective. A verified effect supplies its own goal.
        sampled = set()
        if adventure and char["alive"] and self.focus_quest is None:
            streams = space.streams(self.proposals.cursor)
            for skill, args in self.proposals.sample(state, model, streams, contract):
                if not (op := operator(skill, args)) or op in actions:
                    continue
                matched = None
                if skill == "fight" and sources and (unit := target_unit(state, args["target"])):
                    matched = sources.get(unit["name"].casefold())
                    if matched:
                        intents[skill, binding_key(args)] = matched
                if op.produces <= known:
                    continue
                actions.append(op)
                if not matched:
                    sampled.add(id(op))
                nominate(op)
            adventure.context["proposals"] = self.proposals.trace
        if "rest" in pulls.values():
            offer("rest", {}, "healed")
        ranked = alternatives(known, goals, actions, estimate=estimate, limit=len(actions))
        ranked.sort(key=lambda p: (-p.score, id(p.steps[0]) in sampled))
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
        bearing_paths = {}

        def bearings():
            if "move_by_bearing" not in specs or "move_by_bearing" in blocked:
                return []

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

            probes = (
                a for a in space.calls("move_by_bearing", yards=30) if a["heading"] in HEADINGS
            )
            if require_routes and here:
                key = char["map_id"], here
                cache = self.probe_cache
                if cache and cache[0] == key and time.monotonic() - cache[2] < 15:
                    probes = cache[1]
                    bearing_paths.update(cache[3])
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
            return [
                args for args in sorted(probes, key=coverage, reverse=True) if args not in off_mesh
            ]

        fallback = char["alive"] and not ranked
        if fallback or (
            sampled
            and (require_routes or not assess_route)
            and all(id(p.steps[0]) in sampled for p in ranked)
        ):
            pursuing = self.focus_quest is not None
            moves = [op for args in bearings() if (op := operator("move_by_bearing", args))]
            if self.probe_request:
                return None, []
            actions.extend(moves)
            ranked.extend(
                alternatives(
                    known, {Fact("discovered"): 1}, moves, estimate=estimate, limit=len(moves)
                )
            )
            ranked.sort(key=lambda p: -p.score)
        supported = []
        if adventure and char["alive"]:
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
                    if tip.get("help") and not advice._active(
                        tip,
                        state,
                        dict(adventure.context, blockers=adventure.blockers),
                    ):
                        continue
                    allowed = peer_actions if tip.get("help") else actions
                    direct = registered and advice is adventure.consultant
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
                    utility = 1.0
                    if advice is adventure.advice and skill == "explore_for":
                        # Information value for checking an unverified lead.
                        # Unsuccessful probes spend the existing exploration budget.
                        point = advice.directions.get(thread, {})
                        if point.get("point"):
                            utility += MAX_EXPLORATION / math.sqrt(1 + point["probes"])
                    candidate = alternatives(known, {objective: utility}, [op], estimate=estimate)
                    if not candidate:
                        continue
                    supported.append((op, thread, advice, control))
                    if any(c.steps[0] == op and c.score > candidate[0].score for c in ranked):
                        continue
                    ranked = [c for c in ranked if c.steps[0] != op]
                    ranked.insert(0, candidate[0])
            ranked.sort(key=lambda c: c.score, reverse=True)
        # Price only executable first legs. Include adviser proposals before
        # comparing paths, and never mark advice selected during a preview.
        offered = len(ranked)
        ranked, exposure = self.paths.compare(
            state, ranked, sightings or {}, here, assess_route, bearing_paths, recent
        )
        if self.paths.pending:
            return None, []
        # Let ordinary exploration compete when the routes are unreachable
        # or have negative expected value. Exposure never disqualifies a plan.
        discretionary = (
            adventure
            and char["alive"]
            and not char.get("in_combat")
            and not state.get("transport")
            and not recovery
        )
        if (
            require_routes
            and not fallback
            and (not ranked or ranked[0].score < 0)
            and (
                discretionary
                or len(ranked) < offered
                or any(row["cost"] for row in exposure.values())
            )
        ):
            if self.probe_request:
                return None, []
            moves = [
                op
                for args in bearings()
                if (op := operator("move_by_bearing", args)) and op not in actions
            ]
            if self.probe_request:
                return None, []
            other = alternatives(
                known, {Fact("discovered"): 1}, moves, estimate=estimate, limit=len(moves)
            )
            other, details = self.paths.compare(state, other, {}, here, assess_route, bearing_paths)
            exposure.update(details)
            ranked.extend(other)
            ranked.sort(key=lambda c: c.score, reverse=True)
        if discretionary and model is not None and ranked and ranked[0].score < 0:
            # Abstain after broadening. Keep the best rejected action in the
            # stall evidence, never present it as dispatched to advice or UI.
            best = ranked[0]
            adventure.context["declined_plan"] = dict(
                skill=best.steps[0].skill, args=best.steps[0].inputs, score=round(best.score, 4)
            )
            ranked = []
        # A completed but empty preview is itself evidence. Waiting for a
        # failed dispatch here would make recovery impossible on isolated mesh.
        if (
            discretionary
            and not ranked
            and require_routes
            and here
            and not self.probe_request
            and self.probe_cache
            and self.probe_cache[0] == (char["map_id"], here)
            and not self.probe_cache[1]
        ):
            home = (state.get("home_travel") or {}).get("call")
            exits = [("walk_out_of_obstacle", {}, Fact("moved"))]
            if home:
                args = {k: v for k, v in home.items() if k != "action"}
                exits.append(("use", args, Fact("used", args["item"])))
            exits.append(("request_unstuck", {}, Fact("moved")))
            for skill, args, goal in exits:
                if now >= self.recovery_due.get(skill, 0) and (op := operator(skill, args)):
                    recovery.append((skill, args, goal))
                    ranked.extend(alternatives(known, {goal: 1}, [op], estimate=estimate))
            ranked = sorted(
                (c for c in ranked if c.score >= 0), key=lambda c: c.score, reverse=True
            )
            adventure.blockers.append(dict(reason="blocked_routes"))
        ranked = ranked[:8]
        for op, thread, advice, control in supported:
            if ranked and op == ranked[0].steps[0]:
                advice.selected(
                    thread,
                    op,
                    dict(skill=control.skill, args=control.inputs) if control else None,
                )
                break
        if ranked:
            self.probe_request = None
        if exploration and ranked and ranked[0].steps[0] == exploration and not coach.chosen:
            coach.selected(coach.scope["episode"], exploration, None)
        if adventure and not self.probe_request:
            self.proposals.cursor += 1
            adventure.selected(ranked[0].steps[0] if ranked else None, state)
        if not ranked:
            return None, []
        selected = ranked[0].steps[0]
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
        if selected.skill == "use" and (
            key := use_keys.get(tuple(sorted(selected.inputs.items())))
        ):
            self.recent_uses.append((key, time.monotonic()))
        return selected, [
            dict(
                goal=asdict(plan.goal),
                **(
                    {"quest_forecast": forecasts[id(plan.steps[0])]}
                    if id(plan.steps[0]) in forecasts
                    else {}
                ),
                subject=plan_subject(state, plan.steps[0].inputs),
                score=round(plan.score, 4),
                **(
                    {"movement": movement[id(plan.steps[0])]}
                    if id(plan.steps[0]) in movement
                    else {}
                ),
                **(
                    {"route_exposure": exposure[id(plan.steps[0])]}
                    if id(plan.steps[0]) in exposure
                    else {}
                ),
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
