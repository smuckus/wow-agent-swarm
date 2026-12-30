# Learning equipment choices from encounters

With active prediction, the sustained CPU planner compares the equipped loadout with every distinct, eligible one-item swap. The client supplies proficiency, requirement and slot information. The comparison accounts for both hands, both ring and trinket slots, and broken items. Bag capacity is a separate operation with an immediately observable effect.

The opening of each combat commitment records the total visible armor, attribute bonuses, health and mana bonuses, resistances and DPS by hand or ranged slot. A fight that spans multiple skills still supplies one observation at clearance or death. This uses the existing private, bounded outcome model and its restart history. Old records missing tooltips still inform combat risk and do not count as trials of a loadout.

Both actual and proposed outfits include per-slot item level and quality. For the eight armor slots the model also records whether the material matches the heaviest armor proficiency the character currently knows. Five item levels, one quality tier and a change in that match each contribute one unit of squared distance to the comparison. Outcomes determine the direction of preference. Missing fields in older records are unknown and do not reset trial counts. Duplicate copies of the same entry compete once per destination slot.

For each option the planner holds the last opponent and starting resource fractions fixed. It applies the proposed tooltip changes to the **current** observed character sheet. The [VMaNGOS stat mechanics](https://github.com/vmangos/core/blob/development/src/game/StatSystem.cpp) determine how stamina and intellect change the resource pools, how agility changes armor, and how class and attributes affect attack power. The [armor calculation](https://warcraft.wiki.gg/wiki/Damage_reduction) uses the opponent's level. The projected inputs include maximum health, mana capacity, armor, melee and ranged attack power, nominal melee DPS, physical mitigation and effective HP against physical hits. Class only enters the stat conversion.

The existing model weights similar combat openings. For equipment comparisons it projects each neighbor's measured outcome onto the proposed sheet before taking the weighted average. Each credited kill contributes a measured interval between first and last damaging attack, the fraction of outgoing damage from swings and the fraction of incoming damage attributed to melee. A weapon DPS change scales the active interval according to the melee share. The approach stays fixed. Expected HP cost reflects exposure time and physical mitigation. Net mana expenditure is compared against projected capacity. The trace includes conditional kill time and extrapolated seconds to health or mana exhaustion when those resources declined. These timing estimates assume the same net rates. Deaths, withdrawals and unconfirmed kills retain their observed outcomes.

The existing utility function compares progress, health and power changes, time and death. Using conditional means avoids making little-tested gear look safe by shrinking its death risk toward zero. The planner does not require class-specific stat preferences or a second trained model.

Limitations include unmodeled special effects, percentage buffs, individual swing timing, avoidance and critical hits. The melee fraction is an approximation from the combat journal. An improvement in raw swing DPS has no speed benefit in a spell-only record. A transfer prediction cannot establish the causal effect of a particular item.

An exploration bonus falls from 0.18 to 0.09 after the first fight and to zero after the second with matching stats and known slot features. Ties keep the current gear. The highest positive gain competes against other work in the local planner. The progress trace includes the baseline and up to two alternatives under `equipment_comparison`, with predictions, trial counts, bonus and gain.

## Reproducing the comparison

Use the [isolated ability test setup](ability-policy.md) with the regular disposable account teardown audit enabled. Set `WOWSWARM_GEAR_RESULTS` to a new private directory. Run the suites separately because they use the same lanes.

```sh
pytest -n 8 --long-scenarios tests/server/test_equipment_policy.py
```

Eight disposable level 9 warriors each fight six level 6 Stonetusk Boars. Each starts with one sword equipped and one in inventory. The sustained local planner chooses whether to swap before each fight. The test verifies opposing tooltip changes and use of both swords. It closes the training database and reloads each character's private history.

Each warrior then fights four previously unseen level 6 Mangy Wolves. For each of two starting weapons, one decision uses an empty model and one uses the restored model. Both models stay frozen through evaluation. Starting weapon and arm order are counterbalanced. Each fight uses the same starter melee skill from 16 yards with full health and a server kill XP check. The test controls the opponent and the opportunity to equip gear. It does not test how frequently that opportunity wins against questing in a free-running swarm.

Each lane writes the decisions and server receipts to `results.json` and the private training history to `training.sqlite`. Fight time includes approach. Recovery measures the wait for full health after the referee removes the opponent. The sum excludes referee setup, gear changes, and verification delays.

## December 29 baseline using item bonuses alone

All 48 training fights and 32 held-out fights earned server kill XP. No deaths occurred. The two sword pairs each involved a loss of stamina in exchange for damage and other attributes.

| Pair | Higher stamina | Higher damage | Experienced agents choosing each |
|---|---|---|---|
| A | Brushwood Blade, 5.33 DPS, +1 stamina | Daryl's Shortsword, 8.70 DPS, +2 agility | 2 and 2 |
| B | Elegant Shortsword, 10.00 DPS, +3 stamina | Slatemetal Cutlass, 12.27 DPS, +2 strength and +2 agility | 2 and 2 |

| Held-out arm | Changes from initial weapon | Kill XP | Mean fight | Mean HP lost | Mean fight plus recovery |
|---|---:|---:|---:|---:|---:|
| Fresh | 0/16 | 720 | 11.94 s | 32.75 | 19.76 s |
| Restored | 8/16 | 720 | 12.12 s | 32.31 | 20.40 s |

Each restored agent chose the same weapon from either start with zero exploration bonus. Each arm ultimately used each sword four times. No reliable improvement was demonstrated. On the eight pairs where the weapon changed, mean fight plus recovery went from 20.51 to 19.66 seconds. The eight same-weapon pairs varied more, from 19.02 to 21.13 seconds.

Replay reproduced all 80 decisions. Removing one training fight could reverse the preferred sword for four of eight agents, even when both swords retained at least two observations. In one case the sixth boar dealt 124 damage, including hits for 64 and 32. The next comparison should increase independent samples per loadout and measure preference stability before drawing conclusions about gear upgrades. These easy fights provide little evidence about survival, armor or caster gear.

## December 29 rerun with projected character sheets

The same eight lanes, six private training encounters per character and counterbalanced wolf comparison produced 80 server-confirmed kills with no deaths. All 29 recorded training swaps from the baseline and all 28 training swaps in the rerun matched the projected maximum HP, armor, melee and ranged attack power. The fixture checked the same fields before all 80 new fights. Cleanup removed the disposable characters and swords.

| Held-out arm | Changes from initial weapon | Kill XP | Mean fight | Mean HP lost | Mean fight plus recovery |
|---|---:|---:|---:|---:|---:|
| Fresh | 0/16 | 720 | 11.78 s | 31.94 | 19.94 s |
| Restored | 8/16 | 720 | 10.48 s | 27.94 | 17.68 s |

The restored agents all chose Daryl's Shortsword in pair A, even from a Brushwood Blade start. Mean fight plus recovery fell from 21.89 to 17.76 seconds. Pair B split two agents per sword and its mean fell from 18.00 to 17.61 seconds. All restored decisions used zero exploration bonus. The eight comparisons where the weapon changed averaged 21.26 seconds fresh and 16.09 restored. The other eight averaged 18.62 fresh and 19.28 restored.

### Controlling for different training fights

We reconstructed each agent's damage mix and active interval from its own recorded events. Replay reproduced every recorded choice under the corresponding selector. We then compared both selectors on both sets of six-fight histories while holding the training encounters fixed. The speed check uses the single fresh wolf fight recorded with each sword per agent. It is noisy and only measures speed.

| Training histories | Selector | Chose faster observed sword | Mean absolute fight time error | Agents whose preference could flip after dropping one fight |
|---|---|---:|---:|---:|
| Baseline | Item bonuses | 4/8 | 1.68 s | 4/8 |
| Baseline | Projected | 6/8 | 1.40 s | 1/8 |
| Rerun | Item bonuses | 5/8 | 1.23 s | 2/8 |
| Rerun | Projected | 5/8 | 1.41 s | 1/8 |

The sensitivity check only removed observations that left at least two per weapon. Both selectors picked identical final weapons on the rerun's training histories. The projected selector changed two decisions on the baseline histories. The live advantage over a fresh policy is promising, but these data do not isolate a consistent advantage over the original learned selector. This trial tested warrior melee against easy opponents. Caster resource estimates were checked in unit tests only.
