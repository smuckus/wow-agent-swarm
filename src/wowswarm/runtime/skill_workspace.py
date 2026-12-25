"""Compile a versioned workspace of data-only skills from one local Git commit."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from .authoring import child_calls, validate_definition
from .library import SkillLibrary
from .replay_protocol import SkillRef


@dataclass(frozen=True, slots=True)
class SkillWorkspaceTrial:
    commit: str
    entry: SkillRef
    programs: dict[SkillRef, dict]


class SkillWorkspace:
    """Use Git for release identity and SQLite for runtime bindings and outcomes."""

    def __init__(self, path: Path, library: SkillLibrary):
        self.path = path
        self.library = library

    def _git(self, *args: str, data: str = "") -> str:
        if not self.path.exists():
            subprocess.run(
                ["git", "init", "--bare", "--object-format=sha1", str(self.path)],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
        completed = subprocess.run(
            ["git", f"--git-dir={self.path}", *args],
            input=data,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "WowSwarm",
                "GIT_AUTHOR_EMAIL": "skills@localhost",
                "GIT_COMMITTER_NAME": "WowSwarm",
                "GIT_COMMITTER_EMAIL": "skills@localhost",
            },
        )
        return completed.stdout.rstrip("\n")

    def prepare(self, edits: list[dict], entry_name: str, episode: str) -> SkillWorkspaceTrial:
        try:
            return self._prepare(edits, entry_name, episode)
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError("could not create the local Git skill commit") from exc

    def entry_names(self) -> frozenset[str]:
        try:
            return frozenset(self._existing_programs(self.library.accepted_workspace()))
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError("could not read the local Git skill commit") from exc

    def _existing_programs(self, parent: str | None) -> dict:
        if parent:
            files = self._git("ls-tree", "--name-only", parent).splitlines()
            programs = {
                name.removesuffix(".json"): json.loads(self._git("show", f"{parent}:{name}"))
                for name in files
                if not name.startswith(".")
            }
        else:
            programs = {}
        for card in self.library.authored_cards():
            if card.trial_status == "pending":
                continue
            if card.ref.name not in programs or len(card.ref.revision) != 49:
                definition = self.library.authored_definition(card.ref)
                if definition is not None:
                    programs[card.ref.name] = definition
        return programs

    def _prepare(self, edits: list[dict], entry_name: str, episode: str) -> SkillWorkspaceTrial:
        parent = self.library.accepted_workspace()
        programs = self._existing_programs(parent)
        starters = self.library.starter_cards()
        normalized = []
        for edit in edits:
            name = edit.get("name") if isinstance(edit, dict) else None
            starter = starters.get(name) if isinstance(name, str) else None
            normalized.append(
                validate_definition(
                    edit,
                    inherited_inputs=starter.inputs if starter else None,
                )
            )
        edits = normalized
        reserved = self.library.built_in_names() - starters.keys()
        reserved = {edit["name"] for edit in edits} & reserved
        if reserved:
            names = ", ".join(sorted(reserved))
            raise ValueError(f"These names have no public skill contract: {names}")
        for edit in edits:
            programs[edit["name"]] = edit
        if entry_name not in programs:
            raise ValueError("the workspace trial entry skill is missing")
        proof = programs[entry_name].get("hypothesis", {}).get("evidence", {})
        if entry_name == "fight" and proof.get("kind") == "target_nearby":
            raise ValueError(
                "fight.hypothesis.evidence cannot use proximity. Use kind event, "
                "event target_defeated, field target, input target."
            )

        builtins = {}
        graph = {}
        for name, program in programs.items():
            edges = graph[name] = set()
            for call in child_calls(program["body"]):
                child_name = call["skill"]
                if call.get("revision") == "starter" or child_name == name and name in starters:
                    if child_name not in starters:
                        raise ValueError(f"{child_name} has no shipped starter revision")
                    builtins[child_name] = starters[child_name].ref.revision
                    call["revision"] = "starter"
                elif child_name in programs:
                    call.pop("revision", None)
                    edges.add(child_name)
                else:
                    ref = (
                        starters[child_name]
                        if child_name in starters
                        else self.library.latest(child_name)
                    ).ref
                    if ref.revision.startswith("authored-"):
                        raise ValueError("a workspace child is missing from the proposed commit")
                    builtins[child_name] = ref.revision
                    call.pop("revision", None)
        depths: dict[str, int] = {}
        try:
            order = tuple(TopologicalSorter(graph).static_order())
        except CycleError as exc:
            raise ValueError(f"Recursive skill dependency: {' → '.join(exc.args[1])}") from exc
        for name in order:
            depths[name] = 1 + max((depths[child] for child in graph[name]), default=0)
            if depths[name] > 8:
                raise ValueError("the skill workspace exceeds the allowed call depth")
        files = {f"{name}.json": program for name, program in programs.items()}
        files[".builtins.json"] = builtins
        trial_guidance = None
        if entry_name not in {edit["name"] for edit in edits}:
            source = next((edit["guidance"] for edit in edits if edit.get("guidance")), None)
            if source:
                entry = programs[entry_name]
                existing = entry.get("guidance", {})
                required = [
                    name for name, spec in entry["input_schema"].items() if spec.get("required")
                ]
                inputs = ", ".join(required) if required else "no required inputs"
                trial_guidance = {
                    "episode_observation": source["episode_observation"],
                    "when_to_use": source["when_to_use"],
                    "how_to_use": (
                        existing.get("how_to_use") or f"Call {entry_name} with {inputs}."[:160]
                    ),
                }
                files[".trial.json"] = {"entry": entry_name, "guidance": trial_guidance}
        entries = []
        for path, content in sorted(files.items()):
            content_json = json.dumps(content, sort_keys=True)
            blob = self._git("hash-object", "-w", "--stdin", data=content_json)
            entries.append(f"100644 blob {blob}\t{path}\n")
        tree = self._git("mktree", data="".join(entries))
        parent_arg = ("-p", parent) if parent else ()
        commit = self._git("commit-tree", tree, *parent_arg, data=f"Learn from {episode}\n")
        self._git("update-ref", f"refs/trials/{commit}", commit)

        if trial_guidance:
            programs[entry_name] = {**programs[entry_name], "guidance": trial_guidance}
        revision = f"authored-{commit}"
        workspace = {}
        for name, program in programs.items():
            for call in child_calls(program["body"]):
                child_name = call["skill"]
                call["revision"] = (
                    builtins[child_name]
                    if call.get("revision") == "starter" or child_name not in programs
                    else revision
                )
            workspace[SkillRef(name, revision)] = program
        prepared = {
            ref: self.library.prepare_authored(program, workspace=workspace)
            for ref, program in workspace.items()
        }
        return SkillWorkspaceTrial(commit, SkillRef(entry_name, revision), prepared)
