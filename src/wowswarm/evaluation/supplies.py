"""The rotation fixture's fixed kit. Entry names match observed client item receipts."""

KIT = {
    3927: ("eat", "Fine Aged Cheddar", "food_count"),
    1645: ("drink", "Moonberry Juice", "drink_count"),
}
ITEM_COMMANDS = {f"{verb} {name}": verb for verb, name, _ in KIT.values()}
if len(set(ITEM_COMMANDS.values())) != len(KIT):
    raise ValueError("Single-item shortcuts require one distinct item per action")

SUPPLY_INTERFACE = (
    " The fixed kit has s.food_count units of Fine Aged Cheddar and s.drink_count units "
    "of Moonberry Juice remaining, summed across stacks. These are inventory counts, "
    "independent of readiness. Outside combat, guard and return 'eat Fine Aged Cheddar' "
    "or 'drink Moonberry Juice' in s.ready. Each successful use consumes one unit. "
    "The existing eat and drink shortcuts select those same items."
)


def counts(inventory):
    if inventory is None:
        return {}
    return {key: inventory.get(str(entry), 0) for entry, (_, _, key) in KIT.items()}


def stock(before, after):
    """Missing inventory evidence must remain distinct from an observed empty bag."""
    a, b = counts(before.get("inventory_counts")), counts(after.get("inventory_counts"))
    return {name: dict(before=a.get(key), after=b.get(key)) for _, name, key in KIT.values()}
