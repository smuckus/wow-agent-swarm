"""Resolve model-supplied references against a bounded list of observed choices."""

from collections.abc import Callable, Iterable
from difflib import SequenceMatcher
from string import hexdigits


class AmbiguousReference(ValueError):
    """More than one observed identity matches the reference."""


def numeric_reference(value: object) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        text = value.strip()
        if len(text) <= 20 and text.isascii() and text.isdecimal():
            return int(text)
    return None


def ranked_name_matches(query: str, aliases: Iterable[Iterable[str]]) -> list[int]:
    """Return exact matches, or close candidates whose scores warrant confirmation.

    Multiple returned candidates are ambiguous. Never match a poor or very short
    approximation, even when there is only one observed choice.
    """
    wanted = " ".join(query.casefold().split())
    if not wanted:
        return []
    names = [tuple(" ".join(name.casefold().split()) for name in group) for group in aliases]
    exact = [index for index, group in enumerate(names) if wanted in group]
    if exact or len(wanted) < 5:
        return exact
    scores = [
        max((SequenceMatcher(None, wanted, name, autojunk=False).ratio() for name in group),
            default=0.0)
        for group in names
    ]
    best = max(scores, default=0.0)
    if best < 0.88:
        return []
    return [index for index, score in enumerate(scores) if best - score < 0.08]


def resolve_id(
    reference: int | str,
    *,
    field: str,
    choices: Callable[[], Iterable[tuple[int, Iterable[str]]]] | None = None,
    hexadecimal: bool = False,
) -> int:
    """Convert exact IDs cheaply, or choose one identity from observed aliases."""
    if (number := numeric_reference(reference)) is not None:
        return number
    if isinstance(reference, str):
        text = reference.strip()
        digits = text[2:]
        if (
            hexadecimal and text[:2].lower() == "0x" and 0 < len(digits) <= 16
            and all(char in hexdigits for char in digits)
        ):
            return int(digits, 16)
        if choices is not None:
            names: dict[int, list[str]] = {}
            for ident, aliases in choices():
                names.setdefault(ident, []).extend(name for name in aliases if name)
            ids = list(names)
            matches = ranked_name_matches(text, names.values())
            if len(matches) == 1:
                return ids[matches[0]]
            if matches:
                raise AmbiguousReference(f"ambiguous {field} {reference!r}; use an observed ID")
            raise ValueError(f"unknown {field} {reference!r}; use an observed name or ID")
    raise ValueError(f"{field} requires an ID")
