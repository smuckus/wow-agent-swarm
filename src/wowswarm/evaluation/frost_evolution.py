"""Population search over local decisions available to the original Frost script."""

from itertools import permutations

from .frost_trials import summarize

FRACTIONS = tuple(i / 10 for i in range(11))
GENES = {
    "drink": FRACTIONS,
    "last_drink": FRACTIONS,
    "eat": FRACTIONS,
    "barrier": FRACTIONS,
    "shield": FRACTIONS,
    "armor": (False, True),
    "snap": (False, True),
    "nova": FRACTIONS,
    "reserve": (0, 0.05, 0.1, 0.2, 0.3),
    "order": tuple(permutations(("Frostbolt", "Scorch", "Fireball", "Arcane Missiles"))),
}


def population(rng, parents=(), size=16):
    """Start uniformly. Keep elites, recombine genes independently and mutate."""
    result = list(parents)
    for _ in range(size * 100):
        if len(result) == size:
            return result
        pair = rng.choices(parents, k=2) if parents else ()
        genes = {
            key: rng.choice(pair)[key] if pair and rng.random() < 0.75 else rng.choice(values)
            for key, values in GENES.items()
        }
        if genes not in result:
            result.append(genes)
    raise ValueError("Unable to generate distinct policies")


def program(g):
    """Compile to ordinary sandbox code. No trial number, future opponents or score."""

    def choice(action, condition=None):
        guard = f"{action!r} in s.ready"
        if condition:
            guard += " and " + condition
        return f"    if {guard}:\n        return {action!r}\n"

    def buff(name, threshold):
        return choice(name, f"{name!r} not in s.buffs and s.power_fraction >= {threshold}")

    rest = (
        choice("eat", f"s.hp < {g['eat']}")
        + choice("drink", f"s.drink_count > 1 and s.power_fraction < {g['drink']}")
        + choice("drink", f"s.drink_count == 1 and s.power_fraction < {g['last_drink']}")
        + "    return 'done'\n"
    )
    return (
        "def prepare(s):\n"
        + buff("Ice Barrier", g["barrier"])
        + (buff("Frost Armor", 0) if g["armor"] else "")
        + (choice("Cold Snap") if g["snap"] else "")
        + buff("Mana Shield", g["shield"])
        + rest
        + "\ndef combat(s):\n"
        + choice("Counterspell", "s.casting")
        + choice("Frost Nova", f"s.enemy_hp < {g['nova']} and s.distance <= 8")
        + "".join(choice(name, f"s.power_fraction >= {g['reserve']}") for name in g["order"])
        + choice("Ice Block", "s.hp < 0.25")
        + choice("Evocation", "s.power_points < 100")
        + choice("basic")
        + "    return 'wait'\n"
        + "\ndef recover(s):\n"
        + choice("Evocation", "s.power_fraction < 0.5")
        + rest
    )


def fitness(scores):
    """Prioritize finishing alive, then progress, survival and speed."""
    s = summarize(scores)
    return s["complete"], s["kills"], -s["deaths"], s["kills_per_min"]
