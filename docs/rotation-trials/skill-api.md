# Typed skill authoring

The interactive reviewer edits one sandboxed Python function at a time. The authoring check runs before decision replay. It checks every branch of the edited function against the phase, spellbook and state field types. A rejected edit has no draft ID. Read the returned error and resubmit a corrected function. A full rotation submission checks every function.

```python
def recover(s):
    if s.power_fraction < 0.6 and Action.DRINK in s.ready:
        return Action.DRINK
    return Action.DONE
```

The threshold here illustrates a choice an author can make. No threshold is built into the checker.

| State | Type and meaning |
| --- | --- |
| `health_fraction`, `enemy_health_fraction`, `power_fraction` | Values from zero to one. Power is relative to the current maximum. |
| `power_points`, `max_power_points` | Mana or rage in points. Use integer literals for point thresholds. |
| `distance_yards`, `enemies` | Distance in yards and number of enemies |
| `combat`, `casting` | Character engaged and enemy casting, both booleans |
| `self_effects`, `target_effects` | Active names on the character and on the selected target |
| `ready` | Commands currently available. Town functions see only this and distance. |

Use the built-in `Action` members listed in each function's API or their exact string values. Spell names use the character's active spellbook and the phase's allowed receivers. The single-target adapter checks known spell names against its self and target classifications. Area spells and effects outside the spellbook can have other sources, so their ownership is left open. At runtime every result must still be in the actual ready set. Enum references resolve to strings inside the interpreter. They grant no Python object access.

## Food and drink

Both commands are available in `prepare` and `recover` only. Each successful use consumes one item.

| Command | Restores | Required for availability in `s.ready` |
| --- | --- | --- |
| `Action.EAT` or `'eat'` | Health (HP), measured by `s.health_fraction` | Food in bags and health below maximum |
| `Action.DRINK` or `'drink'` | Mana, measured by `s.power_points` or `s.power_fraction` | Water or juice in bags and mana below maximum |

Drinks cannot replenish rage. With full health and missing mana, a priest carrying both supplies can drink but cannot eat. The reverse applies at full mana with missing health.

After use starts, the [runner](../../tests/server/rotation_series.py) waits until the corresponding resource is full, the character dies, or the wait expires. The wait lasts up to 31 seconds within the 40-second phase budget. A command in `s.ready` means the skill can attempt it. Use the next observation to check how much was restored. Natural regeneration can change the other resource during the wait. The checker validates command and value types. It cannot determine whether the resource tested by an author matches their intended effect.

## Replaying older code

Saved programs can still run with the old field names. For example, `s.power < s.max_power` compares two point values. A new comparison to a numeric threshold must specify the unit explicitly. Recorded HP in the history index is in points even though skill health fields are fractions. When editing an archived program, only the replacement function receives the new static checks. The whole program continues through sandbox and mechanical checks.

## Regression evidence

The [failed fresh revision](reasoning/fresh.py.txt) now fails the power comparison check. The [blind retry](reasoning/retry/retry.py.txt) fails the receiver check on Vampiric Embrace. The [successful revision](reasoning/prior.py.txt) passes as an edit to recovery. Replaying it on the original six failed series changes 12 of 20 recovery commands. This checks the authoring contract and reproduces earlier decisions. It does not measure the probability that a model will choose a good strategy after receiving an error.
