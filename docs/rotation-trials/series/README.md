# Can a rotation sustain three consecutive fights?

Qwen3-Coder 30B wrote a new script per level 40 build with `prepare`, `combat` and `recover`. Across eight live series the new scripts finished six and the [original rotations](../README.md) finished two. Every series that ended early ended in player death. The strongest change was survival. Throughput went from 1.99 to 2.06 kills per minute before counting any time lost to death.

| Build and generated script | Original kills / deaths | New kills / deaths | Original seconds | New seconds |
| --- | ---: | ---: | ---: | ---: |
| [Fire](Fire.py.txt) | 2 / 2 | 6 / 0 | 130.8 | 176.0 |
| [Frost](Frost.py.txt) | 6 / 0 | 6 / 0 | 106.3 | 151.9 |
| [Shadow](Shadow.py.txt) | 4 / 2 | 4 / 2 | 111.8 | 163.3 |
| [Arms](Arms.py.txt) | 4 / 2 | 6 / 0 | 133.2 | 150.9 |
| Total | 16 / 6 | 22 / 2 | 482.1 | 642.1 |

The [58 fight records](fights.csv) include the additional control below. Count series_seconds once per build, field and arm. Combat choices count commands, including repeated attempts to enable melee. They do not count landed hits. Pull resources and active effects come from character updates.

## What changed

* Fire buffed intellect, used Fireball in place of repeated low-rank Pyroblast, and ate and drank in all four gaps. Recovery took 81.8 seconds across the two series.
* Arms prepared Bloodrage and Battle Shout. Food restored the warrior to 1,289 HP for each subsequent pull. Recovery took 24.2 seconds.
* Frost used three drinks interleaved with defensive spells before the first pull in each series. It survived both ways and slowed from 3.39 to 2.37 kills per minute.
* Shadow entered Shadowform and shielded before the second fight. Its recovery checked low health and ignored mana. It ended both second fights with 5 mana, returned done, and started the third with 5 and 116 mana respectively. Both third pulls were fatal.

Running only the new combat function for one series per build produced 9 kills and 3 deaths in 244.9 seconds. Only Frost finished. Fire won twice before dying, so a changed attack sequence alone may have helped Fire. This control used field A except for Frost on B. It is small and cannot distinguish buffs from recovery.

## Method and limitations

The [author instructions and checks](../../../src/wowswarm/evaluation/rotation_trial.py) exposed learned talents, the known spellbook with supported active ranks, readiness, resources and limited supplies. No specific spell was suggested. Generation used temperature zero, an 8,192-token context and a 2,048-token output limit with thinking disabled. Frost passed the first validation. Fire, Arms and Shadow each needed one revision after feedback on repeated effects or waiting. The saved scripts have trailing whitespace trimmed. There were no edits or model calls during fights. A restricted interpreter evaluated each decision on a fresh observation.

The [isolated live fixture](../../../tests/server/rotation_series.py) used disposable accounts, the same equipment per build, 31 talent points, two food and three drinks for mana users, and two food for Arms. The original rotation has no out-of-combat interface. Each arm used one character per build at each of two fields. Health, resources, cooldowns, effects and supplies persisted across pulls. The referee summoned one temporary level 30–31 Highland Strider at a time at approximately 18 yards for casters or 3 for Arms. The harness chose the opponent, handled movement and removed each summon. No loot was collected. Test accounts and supplies were subject to fixture cleanup.

Each series stopped after three kills or death. Preparation and recovery each had a 40-second limit, combat 48 seconds. Time includes target setup and cleanup between fights and excludes character creation and corpse runs. Invalid fixture attempts involving interference, missing targets or setup failures were excluded and rerun. Death was a scored outcome. Level rolls varied. These are easy opponents relative to the character level. This tests generated behavior, without any learning from the live outcomes or decisions about routing, retreat or target choice.

To repeat with saved level 40 profiles, run `scripts/rotation-trial.py PROFILES OUTPUT --model qwen3-coder:30b --cycle`. On the isolated audit realm use `tests/server/test_rotation_profiles.py --long-scenarios` with `WOWSWARM_PHASE2_AUDIT=1`, `WOWSWARM_HOST=127.0.0.2`, `WOWSWARM_ROTATION_EQUIPPED=1`, `WOWSWARM_ROTATION_FIELD=A` or `B`, and `WOWSWARM_ROTATION_SERIES=original`, `cycle` or `combat_only`. Set `WOWSWARM_ROTATION_SCRIPTS` to the corresponding directory of TREE.candidate.txt files and use a separate `WOWSWARM_ROTATION_RESULTS` directory for each field and arm.
