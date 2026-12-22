# Phase 3 held-out quest pilot

Start from the Phase 2 benchmark freeze at `phase2-benchmark-v5`. The pilot
compares two disposable characters on **A Fishy Peril** in Goldshire. The
earlier Lost Necklace comparison remains a separate diagnostic.
A scripted preflight establishes that the ordinary client can accept, travel
to the recipient, and earn the reward on this fixture.

The experience comes from a separate real-model episode on **A Threat
Within**. The same model reflects on its own action results. The completed
turn-in is linked to the reward request and the matching server packet in the
client journal, with the reward independently checked in the database. The
model writes a reusable strategy and must cite that confirmed step.
Only the experienced arm
receives this strategy. The original quest progress, named sightings, travel
graph, plans, and server setup data stay outside both agents' evaluation
state. Both arms receive the same goal, model settings, skill catalog, and
time, death, and decision limits.

Run from the repository root against a live development realm and the real
inference backend:

```sh
WOWSWARM_PHASE3_SCORE=1 \
WOWSWARM_BENCHMARK_TOKENIZER=/path/to/tokenizer.json \
WOWSWARM_PHASE3_REPORT=/path/to/comparison.json \
python -m pytest -n 0 --long-scenarios tests/server/test_phase3_quest_experience.py
```

The report records the server-saved reward, XP change, time, deaths, planner
calls and rejected actions for both arms. The test checks that the starts match,
that the experience reached only the intended planner, and that the reward
receipt agrees with the database. A completed test yields a measured pair,
including gameplay failures or a tie. This fixed-order pilot is a first check
of transfer. The Phase 3 gate also needs repeated comparisons and additional
held-out quests.

During a run, the Agent page shows the character's trial role and quest in
**Learning trial**. For the experienced arm it also shows the strategy and
the training steps cited in its reflection.
