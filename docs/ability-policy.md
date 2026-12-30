# Learning ability choices inside fight

The local planner selects a target. With active predictions it gets fight revision 54. Revision 47 remains available for pinned calls. The scheduler still owns movement, actions, interruption and retreat. It measures the exchange from pull dispatch so damage dealt before the enemy acquires the player counts toward the decision to stay or leave.

At each opportunity the selector compares known, ready abilities and carried on-use items with closing to melee or continuing to swing. Direct spellbook actions exclude the trade sublist, passive and hidden flags. The ability to estimate an effect magnitude is independent of whether the spell can be cast. Friendly spells in this solo controller target the caster. Unsupported bindings include ground locations and other party members.

Items use the first on-use trigger from the item query. The controller checks requirements, category cooldowns and equipped status for wearable items. It dispatches by instance GUID and learns under the item entry so that another stack shares the history. A start receipt can precede an interruption.

The client supplies target bindings, ranges, equipment requirements, costs, casts, cooldowns and effect magnitudes. The generic initial preference favors damage or effective healing per second and penalizes resource cost. There are no spell names, class tests or ordered rotations in the selector. Forced movement effects such as Charge remain excluded while the client lacks reliable player spline reconciliation.

Each character uses the existing CPU outcome model. Similarity includes both health bars, power, range, opponent level relative to the character, attackers, elapsed time, repeated actions and visible effects. Occasional exploration favors options with less local evidence. Every completed fight updates the model from the observed damage, net health and resource changes, elapsed time, failures and the terminal outcome. Time-discounted returns propagate credit backward. Unseen choices receive an estimate of the same state's typical future value so a tried ability has no automatic advantage just for having preceded a kill.

The last 192 examples per ability persist privately in `abilities.json`. The `ability_choices` audit includes all candidate scores and support, the initial preference, the learned preference and the action actually attempted. Within a fight, provisional examples let the next choice use feedback immediately. Settlement replaces these estimates with observed outcomes. On interruption or loss of sight the last decision supplies a bootstrap estimate for the earlier steps and is excluded from training. A single interrupted attempt leaves only a trace. Damage attribution uses the most recent observed launch of the same spell on the fight timeline. Simultaneous swings contribute to the interval's return. This is observational evidence and cannot establish that a buff caused a particular hit.

## Live comparison

Use the isolated live VMaNGOS fixture with the disposable account cleanup audit enabled. Set `WOWSWARM_PHASE2_AUDIT=1`, `WOWSWARM_REQUIRE_SERVER=1`, `WOWSWARM_ROTATION_FIELD=flat-0` and `WOWSWARM_ABILITY_RESULTS` to a new private directory. Use the isolated realm settings for both login and world. The fixture refuses the main realm.

```sh
pytest -n 6 --long-scenarios tests/server/test_ability_policy.py
python scripts/compare-abilities.py "$WOWSWARM_ABILITY_RESULTS"
```

Each level 9 character uses starter gear and a matched spellbook for its class. The invisible referee summons one level 6 enemy at 16 yards. Each arm fights four Stonetusk Boars and four previously unseen Mangy Wolves. The fresh selector starts empty for each enemy type. The experienced selector restores the same eight-boar training history before each evaluation block. Both learn between fights. Health and mana recover naturally after each kill. Rage, cooldowns and buffs can carry over because the character stays logged in. Each arm has a different disposable character. The fixture uses a fixed exploration seed and the server rolls combat independently.

The comparison invokes the real fight skill directly to isolate ability selection. Three additional pulls through the local planner's skill library and scheduler check integration with retreat enabled. Kills require server kill XP. Throughput includes fighting and the measured wait for full recovery, excluding referee setup, teardown and verification. CPU timing covers ranking and selection only. The small samples and level advantage limit conclusions about survival and generalization.

## Measured results on December 28, 2026

All 72 evaluation kills and 24 additional training kills earned server XP. No character died. All three scheduler checks passed after fixing the contact measurement. The fixture verified temporary account, character, item, mail and auction cleanup.

The table reports per-fight means. HP and mana are net losses. Changes count non-exploratory decisions that differed from the cold preference on the same state. This includes decisions to wait or approach. The p95 CPU column measures milliseconds per selection.

| Class | Controller | Enemy | Kills/min | Fight s | Regen s | HP | Mana | Changes / choices | p95 CPU ms |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| mage | starter | boar | 2.002 | 11.72 | 18.24 | 24.75 | 150 | — | — |
| mage | starter | wolf | 2.024 | 11.23 | 18.41 | 18 | 150 | — | — |
| mage | fresh | boar | 2.168 | 9.73 | 17.95 | 23.25 | 150 | 3/19 | 0.392 |
| mage | fresh | wolf | 2.16 | 9.61 | 18.17 | 13.5 | 152.5 | 0/19 | 0.404 |
| mage | experienced | boar | 2.082 | 10.64 | 18.18 | 22.75 | 152.5 | 1/25 | 0.884 |
| mage | experienced | wolf | 2.286 | 9.52 | 16.74 | 12.25 | 146.25 | 0/19 | 0.933 |
| druid | starter | boar | 1.584 | 17.31 | 20.56 | 43 | 170 | — | — |
| druid | starter | wolf | 1.523 | 17.39 | 22.01 | 48.75 | 170 | — | — |
| druid | fresh | boar | 1.773 | 13.41 | 20.43 | 12.5 | 182.25 | 2/30 | 0.591 |
| druid | fresh | wolf | 2.054 | 10.58 | 18.63 | 14.5 | 158.75 | 0/22 | 0.477 |
| druid | experienced | boar | 1.996 | 11.29 | 18.77 | 22.75 | 158.75 | 5/26 | 1.513 |
| druid | experienced | wolf | 2.131 | 11.47 | 16.68 | 20 | 157.5 | 6/27 | 1.26 |
| warrior | starter | boar | 1.433 | 24.04 | 17.82 | 71.25 | — | — | — |
| warrior | starter | wolf | 1.308 | 26.71 | 19.14 | 76 | — | — | — |
| warrior | fresh | boar | 1.588 | 21.73 | 16.05 | 65.25 | — | 6/76 | 0.618 |
| warrior | fresh | wolf | 1.631 | 21.21 | 15.59 | 60 | — | 15/71 | 0.826 |
| warrior | experienced | boar | 2.047 | 16.9 | 12.41 | 49.25 | — | 13/58 | 1.899 |
| warrior | experienced | wolf | 1.675 | 20.33 | 15.49 | 58.25 | — | 16/69 | 1.934 |

Across equal numbers of fights, pooled rates were 1.603, 1.864 and 2.018 kills per minute for starter, fresh and experienced. Saved experience added 12.6% over fresh on boars and 4.0% on wolves. Mean wolf combat time was nearly identical at 13.80 seconds fresh and 13.77 experienced. Recovery accounted for almost all of the difference on wolves.

I verified that the two evaluation histories for each experienced character began with identical saved samples. These comprised 34 mage, 57 druid and 147 warrior decisions. The first wolf fight after reload is the clearest check of transfer, as each policy updates only after a bout.

- The druid substituted Moonfire for Wrath twice on the first wolf.
- The warrior chose Battle Shout over Rend and continued swinging on four other occasions when the cold preference was Rend.
- The mage stayed with Fireball on wolves. Frost Armor from training was still triggering Chilled, so the mage timing cannot establish a benefit from the learned ranking. The report excludes these automatic effects from counts of selected casts.

The starter repeated rank 1 Frostbolt or Wrath, or used autoattack alone. The fresh selector could already choose stronger ranks from spell data. Most of the overall improvement came from introducing that selector. The smaller incremental benefit from saved experience needs more runs with independently reset buffs, cooldowns and opponents of comparable or greater difficulty.
