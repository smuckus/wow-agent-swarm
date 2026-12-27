# Interactive skill review on the Shadow priest

**No survival improvement.** The fresh review used replay to produce a real change. It never addressed the resource depletion between fights. The prior-draft review tried the right function once but made no effective change.

| Arm | Three-kill series | Kills | Deaths | Timeouts | Elapsed |
| --- | ---: | ---: | ---: | ---: | ---: |
| Original | 0/6 | 12 | 6 | 0 | 515.86 s |
| Fresh review | 0/6 | 12 | 6 | 0 | 512.32 s |

Each arm recorded four kills and two deaths on each opponent type. In the [36 live fights](fights.csv), every priest won twice and died on the third pull. No food or drinks were used. The revision began third pulls with 5–120 of 2,011 mana. Vampiric Embrace launched seven times across six fights, with the target effect observed in each of those fights. All 12 series passed fixture and disposal checks. The prior-draft session did not qualify for live testing.

The historical change at one cited decision was real. That check alone cannot distinguish an isolated edit from a correction that addresses the repeated failure. Before promotion, compare the predictions against the observed results and keep failed candidates out of the active library.

## Experiment

The [protocol](plan.md) was committed before running either model session. Both used Qwen3-Coder 30B locally at temperature zero with a 16,384-token context and up to 24 tool turns. The two [mixed histories](../mixed/README.md) are unchanged. All six skill definitions, ready actions, activity outcomes and chronological before/after fields were visible. The instructions supplied no diagnosis, activity to prioritize, resource or command. The previously successful guided edit was withheld.

The [driver](../../../scripts/interactive-review.py) runs a bounded authoring session against a [private workspace](../../../src/wowswarm/evaluation/skill_lab.py). Each draft is one change to the same original repository. The model can read the profile and recorded states, edit any one function, compare drafts, replay specific events, request an estimate and nominate a draft. No tool can issue a live action. The interpreter checks availability and compares commands against the original on each recorded input. A submission must cite a real changed command, a hypothesis and a measure. Only the nominated version is saved as a candidate for a separate live trial. Running the experiment does not promote candidates into a persistent fleet.

The JSON records link to the shared input and retain the tool requests, draft sources, replay results and submissions. The private logs include character data and original receipts. The initial conversation retains the full index and sources. Older tool exchanges are dropped in pairs to fit the budget. During the fresh session a comparison requested draft 2 before it existed. The resulting error string was just “2”. The driver now gives the list of available drafts for that error.

## What happened

* [Fresh review](fresh.json) inspected both deaths and read combat and preparation. Draft 1 added Vampiric Embrace before the melee fallback. It changed one of 120 recorded decisions, event 16 step 2. A later preparation edit changed none of nine. On turn 13 the coder submitted draft 1 and predicted better damage and sustained mana. See the [frozen script](Shadow.py.txt).
* [Prior-draft review](prior.json) started with the coder's earlier blind Shadowform change and its zero-change replay. The coder inspected all three field functions. It did try adding Heal to recover. That spell was unavailable at all four recorded calls. Replay reported zero changes and showed eat and drink ready four times each. None of the five new drafts changed behavior. The session reached turn 24 with no submission.
* Neither review requested prediction. The prediction tool uses the existing OutcomeModel to estimate changes in health and power at the next observation for the same skill and command. It excludes the queried activity, returns weighted support and dispersion, and abstains below one effective observation. A separate offline check found zero examples of Vampiric Embrace at 16.2 and drinking at 14.1. Neither effect could have been estimated from these histories. A replay after the first changed action still uses the original states and cannot establish a new outcome.

## Reproduction

Use the original script directory and the two logged-in character histories from the [mixed experiment](../mixed/README.md). The optional prior directory holds that experiment's expanded proposal and candidate files.

```sh
python scripts/interactive-review.py "$original" "$fresh" "$history_A" "$history_C"
python scripts/interactive-review.py "$original" "$retry" "$history_A" "$history_C" --prior "$expanded"
```

An output directory must be new. A budget expiry preserves all turn logs without emitting a candidate. A submission writes the script pair, submission and replay. For the live comparison use the isolated three-pull series setup described in the mixed experiment, with the original and submitted script directories, mixed-history collection off, and a 90-second per-fight limit. Sites A/B use Highland Striders, C/D River Crocolisks and E/F Cave Yetis. Original runs first on A, C and E. Each uses a new disposable level 40 Shadow priest and referee with the same gear, supplies, talent build and known ranks. Kills require observing the selected target dead with the character alive. Count elapsed series time once per site and arm. Time includes target setup and cleanup, excluding character creation and corpse runs.
