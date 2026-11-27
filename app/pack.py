"""Pure logic for offline prompt packs.

A pack is assembled from one committed catalogue snapshot.  Every must-play
item names an in-use firmware, a prompt number and 1-4 approved template ids.
Each item is filled with a *published* template of that prompt whose variables
the firmware declares.  An English-preferred item may fall back to Chinese;
a Chinese-preferred item never takes English.

Among the selections that fit the byte limit, the pack keeps as many items as
possible on their firmware's preferred language and, on a tie, stores the
fewest bytes.  Identical sentence bodies are stored and counted once, by their
UTF-8 length; every item keeps its own language and variable declaration.

The finished document is self-contained: playback renders the stored sentence
body with the submitted variable values and never reads the catalogue, so a
later edit, withdrawal or firmware reconfiguration cannot change an old pack.
"""

from __future__ import annotations

import hashlib
import itertools
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from . import domain

FORMAT_VERSION = 1

# The language an item is allowed to resolve to.  English may fall back to
# Chinese; Chinese is never served in English.
LANG_FALLBACK = domain.LANG_FALLBACK


class PackDocumentError(ValueError):
    """The submitted document is not a well-formed pack."""


class PackItemNotFound(LookupError):
    def __init__(self, firmware_id: str, prompt_no: str) -> None:
        super().__init__(
            f"pack has no item for firmware {firmware_id!r} prompt {prompt_no!r}"
        )
        self.firmware_id = firmware_id
        self.prompt_no = prompt_no


class MissingVariables(LookupError):
    def __init__(self, names: Sequence[str]) -> None:
        self.names = sorted(names)
        super().__init__("missing variable values: " + ", ".join(self.names))


class InvalidVariableValue(ValueError):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(
            f"variable {name!r} must be a string, number or boolean"
        )


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemSpec:
    """A must-play item, resolved against the catalogue by the service."""

    firmware_id: str
    prompt_no: str
    preference: str  # language configured on the in-use firmware
    variables: tuple[str, ...]  # variables the firmware declares for the prompt


@dataclass(frozen=True)
class Candidate:
    """A published template that an item may select."""

    template_id: int
    prompt_no: str
    lang: str
    content: str
    variables: tuple[str, ...]
    publish_seq: int

    @property
    def body_bytes(self) -> int:
        return len(self.content.encode("utf-8"))


@dataclass(frozen=True)
class Selection:
    candidates: tuple[Candidate, ...]
    byte_size: int
    preferred_count: int


@dataclass(frozen=True)
class SolveResult:
    selection: Selection | None  # None when nothing fits the byte limit
    required_bytes: int  # smallest possible body-byte total


def is_eligible(candidate: Candidate, item: ItemSpec) -> bool:
    return (
        candidate.prompt_no == item.prompt_no
        and candidate.lang in LANG_FALLBACK[item.preference]
        and set(candidate.variables) <= set(item.variables)
    )


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _combo_key(
    items: Sequence[ItemSpec], combo: Sequence[Candidate], cost: int
) -> tuple[int, int, tuple[int, ...]]:
    preferred = sum(1 for item, chosen in zip(items, combo) if chosen.lang == item.preference)
    return (-preferred, cost, tuple(chosen.template_id for chosen in combo))


def _body_bytes(combo: Sequence[Candidate]) -> int:
    return sum({candidate.content: candidate.body_bytes for candidate in combo}.values())


def solve(
    items: Sequence[ItemSpec],
    options: Sequence[Sequence[Candidate]],
    byte_limit: int,
) -> SolveResult:
    """Exhaustively choose one candidate per item.

    ``options[i]`` must be non-empty and sorted deterministically.  The number
    of items (1-8) and candidates per item (1-4) is small enough that an
    exhaustive search is cheap and makes the optimum exact, including the
    byte cost of bodies shared between items.
    """
    if len(items) != len(options) or not items:
        raise ValueError("items and options must be non-empty and align")
    if any(not candidates for candidates in options):
        raise ValueError("every item needs at least one eligible candidate")

    best_feasible: tuple[
        tuple[int, int, tuple[int, ...]], tuple[Candidate, ...]
    ] | None = None
    min_cost: int | None = None
    min_ids: tuple[int, ...] = ()

    for combo in itertools.product(*options):
        cost = _body_bytes(combo)
        ids = tuple(chosen.template_id for chosen in combo)
        if min_cost is None or (cost, ids) < (min_cost, min_ids):
            min_cost = cost
            min_ids = ids
        key = _combo_key(items, combo, cost)
        if cost <= byte_limit and (best_feasible is None or key < best_feasible[0]):
            best_feasible = (key, combo)

    assert min_cost is not None
    if best_feasible is None:
        return SolveResult(selection=None, required_bytes=min_cost)

    key, combo = best_feasible
    preferred = -key[0]
    return SolveResult(
        selection=Selection(tuple(combo), key[1], preferred),
        required_bytes=min_cost,
    )


# ---------------------------------------------------------------------------
# Document
# ---------------------------------------------------------------------------


def build_document(
    *,
    pack_id: str,
    created_at: str,
    byte_limit: int,
    items: Sequence[ItemSpec],
    selection: Selection,
) -> dict[str, Any]:
    contents: dict[str, dict[str, Any]] = {}
    item_docs: list[dict[str, Any]] = []

    for item, chosen in zip(items, selection.candidates):
        digest = hashlib.sha256(chosen.content.encode("utf-8")).hexdigest()
        ref = f"sha256:{digest}"
        entry = contents.get(ref)
        if entry is None:
            entry = {
                "ref": ref,
                "text": chosen.content,
                "byte_size": chosen.body_bytes,
                "template_ids": [],
                "langs": [],
                "prompt_nos": [],
            }
            contents[ref] = entry
        for bucket, value in (
            ("template_ids", chosen.template_id),
            ("langs", chosen.lang),
            ("prompt_nos", chosen.prompt_no),
        ):
            if value not in entry[bucket]:
                entry[bucket].append(value)

        item_docs.append(
            {
                "firmware_id": item.firmware_id,
                "prompt_no": item.prompt_no,
                "preference_lang": item.preference,
                "lang": chosen.lang,
                "fallback": chosen.lang != item.preference,
                "template_id": chosen.template_id,
                "variables": list(item.variables),
                "content_ref": ref,
            }
        )

    content_docs = []
    for entry in sorted(contents.values(), key=lambda value: value["ref"]):
        entry["template_ids"].sort()
        entry["langs"].sort()
        entry["prompt_nos"].sort()
        content_docs.append(entry)

    fallbacks = [
        {
            "firmware_id": doc["firmware_id"],
            "prompt_no": doc["prompt_no"],
            "preference_lang": doc["preference_lang"],
            "used_lang": doc["lang"],
        }
        for doc in item_docs
        if doc["fallback"]
    ]

    byte_size = sum(entry["byte_size"] for entry in content_docs)
    if byte_size != selection.byte_size:  # pragma: no cover - defensive
        raise AssertionError("document byte accounting disagrees with selection")

    return {
        "pack_id": pack_id,
        "format_version": FORMAT_VERSION,
        "created_at": created_at,
        "byte_limit": byte_limit,
        "byte_size": byte_size,
        "item_count": len(item_docs),
        "preferred_count": selection.preferred_count,
        "items": item_docs,
        "contents": content_docs,
        "warnings": {"fallbacks": fallbacks},
    }


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------


def _value_text(name: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise InvalidVariableValue(name)


def _pack_items(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if not isinstance(document, Mapping):
        raise PackDocumentError("pack must be a JSON object")
    if document.get("format_version") != FORMAT_VERSION:
        raise PackDocumentError(
            f"unsupported pack format_version {document.get('format_version')!r}"
        )
    items = document.get("items")
    contents = document.get("contents")
    if not isinstance(items, list) or not isinstance(contents, list):
        raise PackDocumentError("pack needs 'items' and 'contents' arrays")
    for entry in contents:
        if (
            not isinstance(entry, Mapping)
            or not isinstance(entry.get("ref"), str)
            or not isinstance(entry.get("text"), str)
        ):
            raise PackDocumentError("every content entry needs string 'ref' and 'text'")
    return items


def play(
    document: Mapping[str, Any],
    firmware_id: str,
    prompt_no: str,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    """Render one item using only the pack document and the supplied values."""
    items = _pack_items(document)
    contents = document["contents"]
    texts = {entry["ref"]: entry["text"] for entry in contents}

    target = next(
        (
            item
            for item in items
            if isinstance(item, Mapping)
            and item.get("firmware_id") == firmware_id
            and item.get("prompt_no") == prompt_no
        ),
        None,
    )
    if target is None:
        raise PackItemNotFound(firmware_id, prompt_no)

    ref = target.get("content_ref")
    if not isinstance(ref, str) or ref not in texts:
        raise PackDocumentError(
            f"item {firmware_id}/{prompt_no} references an unknown content"
        )
    text = texts[ref]

    try:
        needed = domain.variables(text)
    except domain.TemplateSyntaxError as exc:  # pragma: no cover - defensive
        raise PackDocumentError(f"stored sentence is malformed: {exc}") from exc

    missing = [name for name in needed if name not in values]
    if missing:
        raise MissingVariables(missing)
    rendered = domain.render(text, {name: _value_text(name, values[name]) for name in needed})

    used_lang = target.get("lang")
    requested_lang = target.get("preference_lang")
    return {
        "pack_id": document.get("pack_id"),
        "firmware_id": firmware_id,
        "prompt_no": prompt_no,
        "requested_lang": requested_lang,
        "used_lang": used_lang,
        "fallback": bool(target.get("fallback")),
        "template_id": target.get("template_id"),
        "content_ref": ref,
        "text": rendered,
    }
