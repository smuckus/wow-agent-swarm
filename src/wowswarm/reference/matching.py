"""Resolve model-supplied references against a bounded list of observed choices."""

from collections.abc import Iterable
from difflib import SequenceMatcher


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
