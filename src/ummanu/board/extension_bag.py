"""The one top-level key of a row's `extensions` bag (docs/BOARD_STORE.md §8.2).

Every metadata key the model does not name lives under it, in rows and in card documents. A checkpoint
or archive older than revision `0014_neutral_extension_bag` may name another key; only
`fold_extension_bags` reads such a record.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

EXTENSION_BAG = "extra"

#: Top-level keys beside the bag (docs/BOARD_STORE.md §3.10): an imported row's note of the fields the
#: retired board never gave it.
EXTENSION_MARKERS = ("board_never_named",)


def card_bag(task: Mapping[str, Any]) -> Mapping[str, Any]:
    """A card document's bag, or an empty one when the card carries none or a malformed one."""
    extensions = task.get("extensions")
    bag = extensions.get(EXTENSION_BAG) if isinstance(extensions, Mapping) else None
    return bag if isinstance(bag, Mapping) else {}


def bag_json(task: Mapping[str, Any], key: str) -> Any:
    """A bag field decoded from JSON; an object is returned as is, and unreadable text is None."""
    raw = card_bag(task).get(key)
    if isinstance(raw, Mapping):
        return raw
    try:
        return json.loads(str(raw or ""))
    except ValueError:
        return None


def fold_extension_bags(extensions: Any) -> dict[str, Any]:
    """`extensions` with every top-level key but `EXTENSION_MARKERS` folded into `EXTENSION_BAG`.

    An object contributes its fields, any other value one field named by its key. The current bag wins a
    field both name. Anything that is not an object reads as empty.
    """
    if not isinstance(extensions, dict):
        return {}
    result = {key: extensions[key] for key in EXTENSION_MARKERS if key in extensions}
    folded: dict[str, Any] = {}
    for key, value in extensions.items():
        if key == EXTENSION_BAG or key in EXTENSION_MARKERS:
            continue
        if isinstance(value, dict):
            folded.update(value)
        else:
            folded[str(key)] = value
    current = extensions.get(EXTENSION_BAG)
    if isinstance(current, dict):
        folded.update(current)
    if folded:
        result[EXTENSION_BAG] = folded
    return result
