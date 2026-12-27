# Level 40 combat rotation trial

Three local models wrote a bounded Python function for each build. The model saw the character's learned talents, their descriptions, and the highest known rank of each supported active spell. Each disposable character had selected trainer ranks and spent 31 points through the talent interface. The two mages started with identical trainer ranks. Talent spells came from the game. Only the initial generation and revisions needed inference.

The fixture selected a single Highland Strider, handled facing, movement and spell delivery, and asked the function for one action after each observation. The author chose priorities and conditions. It had no route or retreat decisions. The interpreter never executes generated Python. Every returned action must be in the current readiness set, and the game can still reject a request. The scripts below are model output with trailing whitespace trimmed, including incorrect comments and logic.

## Live outcomes

All eight rotations that passed the initial checks landed damage or an effect but died when placed at close range in starter gear. The second condition added two level-appropriate armor pieces, defense skill, a sword for the warrior, and a nominal 19-yard starting offset. Roaming targets changed the actual distance. Equipment, skill and distance changed together. Each cell represents one equipped encounter after acquiring a visible target, with the additional warrior starts described below.

| Author | Fire mage | Frost mage | Shadow priest | Arms warrior |
| --- | --- | --- | --- | --- |
| Qwen3-Coder 30B | [Kill](qwen3-coder-30b-Fire.py.txt) | [Kill](qwen3-coder-30b-Frost.py.txt) | [Kill](qwen3-coder-30b-Shadow.py.txt) | [Kill at close range](qwen3-coder-30b-Arms.py.txt), failed after Charge |
| Qwen3 14B | Rejected | [Stalled at 1%](qwen3-14b-Frost.py.txt) | Rejected | [Kill](qwen3-14b-Arms.py.txt) |
| Qwen2.5-Coder 14B | Rejected | Rejected | [Kill](qwen2.5-coder-14b-Shadow.py.txt) | [Kill](qwen2.5-coder-14b-Arms.py.txt) |

A kill requires observing the selected target dead with the player alive. The server test checks for a matching damage event or aura, so a passing test alone says nothing about a kill. The four original 30B scripts had the following results.

* Fire began at 19 yards. Combustion applied and four rank 1 Pyroblasts dealt 913 direct damage in total. Pyroblast was a talent unlock with only its first rank trained. The script repeatedly chose a long cast even after the mob closed.
* Frost began at 19 yards. Four rank 7 Frostbolts dealt 1,271 direct damage. The opener also outranks most situational actions whenever Frostbolt is ready.
* Shadow began at 19.6 yards. Shadow Word: Pain, Shadowform and Mind Flay appeared as auras. Mind Blast dealt 402 damage. A separate probe with the enemy casting, Pain up and Mind Blast unavailable caused a rejected command. The original sweep missed that combination.
* Arms won from 4.7 yards using Bloodrage, Rend and melee. It never used Mortal Strike. At range, Charge applied its stun, but the server repeatedly rejected Rend with `unit_not_infront`. Waiting for the server's movement spline and trying a short alignment step did not resolve it. The harness stopped after four consecutive matching failures. Attempts with no visible Strider were fixture failures and were retried at other spawns.

The general 14B Fire draft referenced passive talents as actions. Its Shadow rotation sometimes fell through without returning a command. The older coder used unsupported calls and fields on both mages. These drafts were withheld.

The general 14B Frost script required over 20% enemy health for every damage action. It waited 86 times in the 48-second fight. Feeding back the trace and then the stalled state still yielded `wait` at 1% after three proposals. The [30B revision](revised-30b-Frost.py.txt) of the first repair draft chose melee there. On a new Strider it cast Fireball three times, requested basic attack 56 times, and died with the enemy at 9%. A command count includes repeated attack requests, not just landed swings.

## Isolating talent information

The offline control kept the same 15 spells for both mages, removed active talent unlocks, and varied only learned passive talent information, including the tree name. Each model produced two functions on its first attempt. At 18 yards in combat, both sides healthy, 1,800 mana and no active effects, all three authors picked a fire spell for Fire and Frostbolt for Frost.

| Author | Fire choice | Frost choice | Different actions across 240 identical states |
| --- | --- | --- | ---: |
| Qwen3-Coder 30B | Fire Blast | Frostbolt | 192 |
| Qwen3 14B | Fireball | Frostbolt | 220 |
| Qwen2.5-Coder 14B | Fireball | Frostbolt | 204 |

This establishes sensitivity to the build. Tree labels alone could explain some of the difference. These small trials against lower-level targets cannot establish a win rate or an improvement over the starter.

## Reproduction

Use the project environment and the isolated live-test realm configuration. The normal temporary-account teardown with auditing verifies removal of characters, items and mail. Use a new run directory. Only the last command enables combat. Select only builds with accepted drafts. Groups 0 through 3 choose different fixture spawns. Set `WOWSWARM_ROTATION_EQUIPPED=0` for the starter gear condition.

```bash
export WOWSWARM_PHASE2_AUDIT=1
export WOWSWARM_ROTATION_DIR=$(mktemp -d)
pytest tests/server/test_rotation_profiles.py --long-scenarios -n 4
python scripts/rotation-trial.py "$WOWSWARM_ROTATION_DIR" "$WOWSWARM_ROTATION_DIR/coder" --model qwen3-coder:30b
python scripts/rotation-trial.py "$WOWSWARM_ROTATION_DIR" "$WOWSWARM_ROTATION_DIR/control" --model qwen3-coder:30b --matched-mages
WOWSWARM_ROTATION_SCRIPTS="$WOWSWARM_ROTATION_DIR/coder" WOWSWARM_ROTATION_EQUIPPED=1 WOWSWARM_ROTATION_GROUP=0 pytest tests/server/test_rotation_profiles.py --long-scenarios -n 4
```

Temperature was zero, thinking disabled, context 8,192 and output limited to 2,048 tokens. Each build had up to three drafts with validation feedback. Checks covered 280 Fire, 288 Frost, 248 Shadow and 192 Arms states. The follow-up Frost repair was a separate manual experiment. Full private prompts, drafts and receipts stay outside the repository.
