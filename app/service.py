"""Business logic.

Invariant: every prompt configured on an *enabled* firmware resolves to at
least one published template whose variables the firmware declares.

The invariant is maintained by mutating and then verifying inside a single
``BEGIN IMMEDIATE`` transaction: if verification fails the transaction is
rolled back, so a refused request changes nothing at all.  Because SQLite
serialises write transactions and readers use WAL snapshots, playback never
observes a half-applied enable/withdraw, even when the two interleave.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from . import domain, pack
from .db import read_tx, write_tx
from .errors import ApiError
from .schemas import FirmwareEnable, FirmwarePromptIn, PackCreate, TemplateCreate, TemplateUpdate

LANG_LABEL = {"zh": "Chinese", "en": "English"}
PACK_MISSING_REASONS = {
    "firmware_not_found": "firmware not found",
    "firmware_disabled": "firmware is not in use (disabled)",
    "prompt_not_configured": "prompt is not configured on this firmware",
    "template_not_found": "template not found",
    "template_not_published": "template is not published",
    "template_prompt_mismatch": "template belongs to a different prompt number",
    "variables_unfillable": "template needs variables the firmware does not declare",
    "language_not_allowed": "template language is not allowed for this item",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------


def _template_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "prompt_no": row["prompt_no"],
        "lang": row["lang"],
        "content": row["content"],
        "variables": json.loads(row["variables_json"]),
        "status": row["status"],
        "publish_seq": row["publish_seq"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "published_at": row["published_at"],
    }


def _firmware_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    prompts = conn.execute(
        """
        SELECT prompt_no, lang, variables_json
          FROM firmware_prompts
         WHERE firmware_id = ?
         ORDER BY prompt_no
        """,
        (row["firmware_id"],),
    ).fetchall()
    return {
        "firmware_id": row["firmware_id"],
        "name": row["name"],
        "enabled": bool(row["enabled"]),
        "prompts": [
            {
                "prompt_no": prompt["prompt_no"],
                "lang": prompt["lang"],
                "variables": json.loads(prompt["variables_json"]),
            }
            for prompt in prompts
        ],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "enabled_at": row["enabled_at"],
    }


def _fetch_firmware_row(conn: sqlite3.Connection, firmware_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM firmwares WHERE firmware_id = ?", (firmware_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "firmware_not_found", f"firmware {firmware_id!r} not found")
    return row


def _fetch_template_row(conn: sqlite3.Connection, template_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM templates WHERE id = ?", (template_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "template_not_found", f"template {template_id} not found")
    return row


# ---------------------------------------------------------------------------
# Selection helpers (always read inside the caller's transaction)
# ---------------------------------------------------------------------------


def _candidates(conn: sqlite3.Connection, prompt_no: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, lang, content, variables_json, publish_seq
          FROM templates
         WHERE prompt_no = ? AND status = 'published'
        """,
        (prompt_no,),
    ).fetchall()
    return [
        {
            "id": row["id"],
            "lang": row["lang"],
            "content": row["content"],
            "variables": json.loads(row["variables_json"]),
            "publish_seq": row["publish_seq"],
        }
        for row in rows
    ]


def _missing_in_firmware(
    conn: sqlite3.Connection, firmware_id: str
) -> list[dict[str, str]]:
    """Prompts configured on *firmware_id* that currently cannot be played."""
    rows = conn.execute(
        """
        SELECT prompt_no, lang, variables_json
          FROM firmware_prompts
         WHERE firmware_id = ?
         ORDER BY prompt_no
        """,
        (firmware_id,),
    ).fetchall()
    missing = []
    for row in rows:
        variables = json.loads(row["variables_json"])
        if domain.choose(_candidates(conn, row["prompt_no"]), row["lang"], variables) is None:
            missing.append(
                {
                    "firmware_id": firmware_id,
                    "prompt_no": row["prompt_no"],
                    "lang": row["lang"],
                }
            )
    return missing


def _missing_for_prompt(
    conn: sqlite3.Connection, firmware_ids: Iterable[str], prompt_no: str
) -> list[dict[str, str]]:
    """Playability of a single prompt number on the given firmwares."""
    missing = []
    for firmware_id in firmware_ids:
        rows = conn.execute(
            """
            SELECT prompt_no, lang, variables_json
              FROM firmware_prompts
             WHERE firmware_id = ? AND prompt_no = ?
            """,
            (firmware_id, prompt_no),
        ).fetchall()
        for row in rows:
            variables = json.loads(row["variables_json"])
            if (
                domain.choose(_candidates(conn, row["prompt_no"]), row["lang"], variables)
                is None
            ):
                missing.append(
                    {
                        "firmware_id": firmware_id,
                        "prompt_no": row["prompt_no"],
                        "lang": row["lang"],
                    }
                )
    return missing


def _enabled_firmwares_for_prompt(conn: sqlite3.Connection, prompt_no: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT DISTINCT f.firmware_id
          FROM firmwares AS f
          JOIN firmware_prompts AS fp ON fp.firmware_id = f.firmware_id
         WHERE f.enabled = 1 AND fp.prompt_no = ?
         ORDER BY f.firmware_id
        """,
        (prompt_no,),
    ).fetchall()
    return [row["firmware_id"] for row in rows]


def _raise_if_missing(missing: Iterable[dict[str, str]], action: str) -> None:
    missing = list(missing)
    if not missing:
        return
    rendered = ", ".join(
        f"{item['firmware_id']}/{item['prompt_no']} ({LANG_LABEL[item['lang']]})"
        for item in missing
    )
    raise ApiError(
        409,
        "prompt_missing",
        f"{action} refused: no playable template for {rendered}; "
        "the request changed nothing",
        missing=missing,
    )


# ---------------------------------------------------------------------------
# Firmwares
# ---------------------------------------------------------------------------


def create_firmware(db_path: str, payload: Any) -> dict[str, Any]:
    now = utcnow()
    with write_tx(db_path) as conn:
        if conn.execute(
            "SELECT 1 FROM firmwares WHERE firmware_id = ?", (payload.firmware_id,)
        ).fetchone():
            raise ApiError(
                409,
                "firmware_exists",
                f"firmware {payload.firmware_id!r} already exists",
            )
        conn.execute(
            """
            INSERT INTO firmwares (firmware_id, name, enabled, created_at, updated_at)
            VALUES (?, ?, 0, ?, ?)
            """,
            (payload.firmware_id, payload.name, now, now),
        )
        return _firmware_dict(conn, _fetch_firmware_row(conn, payload.firmware_id))


def list_firmwares(db_path: str, enabled: bool | None = None) -> list[dict[str, Any]]:
    with read_tx(db_path) as conn:
        if enabled is None:
            rows = conn.execute(
                "SELECT * FROM firmwares ORDER BY firmware_id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM firmwares WHERE enabled = ? ORDER BY firmware_id",
                (1 if enabled else 0,),
            ).fetchall()
        return [_firmware_dict(conn, row) for row in rows]


def get_firmware(db_path: str, firmware_id: str) -> dict[str, Any]:
    with read_tx(db_path) as conn:
        return _firmware_dict(conn, _fetch_firmware_row(conn, firmware_id))


def enable_firmware(
    db_path: str, firmware_id: str, payload: FirmwareEnable
) -> dict[str, Any]:
    """Replace the prompt configuration and enable the firmware, atomically.

    If any configured prompt would be unplayable, the transaction rolls back:
    a disabled firmware stays disabled, and an already-enabled firmware keeps
    its previous configuration intact.
    """
    if not payload.prompts:
        raise ApiError(
            400,
            "empty_prompt_set",
            "configuring a firmware requires at least one prompt",
        )
    now = utcnow()
    with write_tx(db_path) as conn:
        row = _fetch_firmware_row(conn, firmware_id)

        conn.execute("DELETE FROM firmware_prompts WHERE firmware_id = ?", (firmware_id,))
        for prompt in payload.prompts:
            conn.execute(
                """
                INSERT INTO firmware_prompts
                       (firmware_id, prompt_no, lang, variables_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    firmware_id,
                    prompt.prompt_no,
                    prompt.lang,
                    json.dumps(sorted(set(prompt.variables)), ensure_ascii=False),
                ),
            )
        conn.execute(
            """
            UPDATE firmwares
               SET enabled = 1, updated_at = ?,
                   enabled_at = COALESCE(enabled_at, ?)
             WHERE firmware_id = ?
            """,
            (now, now, firmware_id),
        )

        # Verify the post-change state before committing.
        _raise_if_missing(_missing_in_firmware(conn, firmware_id), "enable")
        return _firmware_dict(conn, _fetch_firmware_row(conn, firmware_id))


def disable_firmware(db_path: str, firmware_id: str) -> dict[str, Any]:
    now = utcnow()
    with write_tx(db_path) as conn:
        _fetch_firmware_row(conn, firmware_id)
        conn.execute(
            "UPDATE firmwares SET enabled = 0, updated_at = ? WHERE firmware_id = ?",
            (now, firmware_id),
        )
        return _firmware_dict(conn, _fetch_firmware_row(conn, firmware_id))


def firmware_missing(db_path: str, firmware_id: str) -> list[dict[str, str]]:
    with read_tx(db_path) as conn:
        _fetch_firmware_row(conn, firmware_id)
        return _missing_in_firmware(conn, firmware_id)


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


def _variables_of(content: str) -> list[str]:
    try:
        return domain.variables(content)
    except domain.TemplateSyntaxError as exc:
        raise ApiError(422, "template_syntax_error", str(exc), position=exc.position)


def create_template(db_path: str, payload: TemplateCreate) -> dict[str, Any]:
    variable_names = _variables_of(payload.content)
    now = utcnow()
    with write_tx(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO templates
                   (prompt_no, lang, content, variables_json, status,
                    publish_seq, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'draft', 0, ?, ?)
            """,
            (
                payload.prompt_no,
                payload.lang,
                payload.content,
                json.dumps(variable_names, ensure_ascii=False),
                now,
                now,
            ),
        )
        return _template_dict(_fetch_template_row(conn, int(cursor.lastrowid)))


def list_templates(
    db_path: str,
    prompt_no: str | None = None,
    lang: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if prompt_no is not None:
        clauses.append("prompt_no = ?")
        params.append(prompt_no)
    if lang is not None:
        clauses.append("lang = ?")
        params.append(lang)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with read_tx(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM templates {where} ORDER BY id", params
        ).fetchall()
        return [_template_dict(row) for row in rows]


def get_template(db_path: str, template_id: int) -> dict[str, Any]:
    with read_tx(db_path) as conn:
        return _template_dict(_fetch_template_row(conn, template_id))


def update_template(
    db_path: str, template_id: int, payload: TemplateUpdate
) -> dict[str, Any]:
    """Edit template content.

    Editing a *published* template is allowed only if every enabled firmware
    that uses the same prompt number still has a playable template afterwards
    (its own other templates may cover it).  Otherwise the edit rolls back.
    """
    variable_names = _variables_of(payload.content)
    now = utcnow()
    with write_tx(db_path) as conn:
        row = _fetch_template_row(conn, template_id)
        conn.execute(
            """
            UPDATE templates
               SET content = ?, variables_json = ?, updated_at = ?
             WHERE id = ?
            """,
            (
                payload.content,
                json.dumps(variable_names, ensure_ascii=False),
                now,
                template_id,
            ),
        )
        if row["status"] == "published":
            affected = _enabled_firmwares_for_prompt(conn, row["prompt_no"])
            _raise_if_missing(
                _missing_for_prompt(conn, affected, row["prompt_no"]),
                "edit",
            )
        return _template_dict(_fetch_template_row(conn, template_id))


def publish_template(db_path: str, template_id: int) -> dict[str, Any]:
    now = utcnow()
    with write_tx(db_path) as conn:
        row = _fetch_template_row(conn, template_id)
        if row["status"] == "published":
            raise ApiError(
                409, "template_is_published", "template is already published"
            )
        seq = conn.execute(
            "SELECT COALESCE(MAX(publish_seq), 0) + 1 AS seq FROM templates"
        ).fetchone()["seq"]
        conn.execute(
            """
            UPDATE templates
               SET status = 'published', publish_seq = ?, published_at = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (seq, now, now, template_id),
        )
        return _template_dict(_fetch_template_row(conn, template_id))


def withdraw_template(db_path: str, template_id: int) -> dict[str, Any]:
    """Take a published template out of service if doing so keeps supply.

    Only enabled firmwares configured with the same prompt number are
    re-checked.  The status change and the check share one transaction, so a
    concurrent enable cannot slip in between them.
    """
    now = utcnow()
    with write_tx(db_path) as conn:
        row = _fetch_template_row(conn, template_id)
        if row["status"] != "published":
            raise ApiError(
                409,
                "template_not_published",
                f"template is {row['status']}, not published",
            )
        conn.execute(
            "UPDATE templates SET status = 'withdrawn', updated_at = ? WHERE id = ?",
            (now, template_id),
        )
        affected = _enabled_firmwares_for_prompt(conn, row["prompt_no"])
        _raise_if_missing(
            _missing_for_prompt(conn, affected, row["prompt_no"]),
            "withdraw",
        )
        return _template_dict(_fetch_template_row(conn, template_id))


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------


def _coerce_value(name: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ApiError(
        422,
        "invalid_variable_value",
        f"variable {name!r} must be a string, number or boolean",
    )


def play(
    db_path: str, firmware_id: str, prompt_no: str, values: Mapping[str, Any]
) -> dict[str, Any]:
    with read_tx(db_path) as conn:
        firmware = _fetch_firmware_row(conn, firmware_id)
        if not firmware["enabled"]:
            raise ApiError(
                409, "firmware_disabled", f"firmware {firmware_id!r} is not enabled"
            )
        config = conn.execute(
            """
            SELECT lang, variables_json
              FROM firmware_prompts
             WHERE firmware_id = ? AND prompt_no = ?
            """,
            (firmware_id, prompt_no),
        ).fetchone()
        if config is None:
            raise ApiError(
                404,
                "prompt_not_configured",
                f"prompt {prompt_no!r} is not configured for firmware {firmware_id!r}",
            )

        declared = json.loads(config["variables_json"])
        absent = sorted(set(declared) - set(values))
        if absent:
            raise ApiError(
                422,
                "missing_variables",
                "missing variable values: " + ", ".join(absent),
                missing_variables=absent,
            )
        rendered_values = {name: _coerce_value(name, values[name]) for name in declared}

        chosen = domain.choose(_candidates(conn, prompt_no), config["lang"], declared)
        if chosen is None:
            # The invariant should make this unreachable; report clearly if the
            # catalogue was tampered with out of band.
            raise ApiError(
                409,
                "prompt_unavailable",
                f"no playable template for prompt {prompt_no!r} "
                f"({LANG_LABEL[config['lang']]})",
            )
        return {
            "firmware_id": firmware_id,
            "prompt_no": prompt_no,
            "requested_lang": config["lang"],
            "used_lang": chosen["lang"],
            "fallback": chosen["lang"] != config["lang"],
            "template_id": chosen["id"],
            "text": domain.render(chosen["content"], rendered_values),
        }


# ---------------------------------------------------------------------------
# Offline packs
# ---------------------------------------------------------------------------


def _pack_rejection(
    firmware_id: str,
    prompt_no: str,
    preference: str | None,
    reason: str,
    template_id: int | None = None,
) -> dict[str, Any]:
    return {
        "template_id": template_id,
        "reason": reason,
        "message": PACK_MISSING_REASONS[reason],
        "firmware_id": firmware_id,
        "prompt_no": prompt_no,
        "preference_lang": preference,
    }


def _item_rejection(
    firmware_id: str,
    prompt_no: str,
    preference: str | None,
    reasons: list[dict[str, Any]],
) -> dict[str, Any]:
    """One missing-item entry: the item plus why each approved id failed."""
    return {
        "firmware_id": firmware_id,
        "prompt_no": prompt_no,
        "preference_lang": preference,
        "reasons": reasons,
    }


def _resolve_pack_item(
    conn: sqlite3.Connection, item: Any
) -> tuple[pack.ItemSpec, list[pack.Candidate], list[dict[str, Any]], str | None]:
    """Resolve one requested item against the committed catalogue.

    Returns the item specification, its eligible candidates, the reasons any
    approved template id cannot serve it, and the firmware's preferred language
    (``None`` when the firmware/prompt is unknown).  A reason is fatal when no
    candidate survives; otherwise the item can still be filled, and the skipped
    ids are reported in the pack's warnings.
    """
    approved = list(dict.fromkeys(item.template_ids))
    reasons: list[dict[str, Any]] = []

    firmware = conn.execute(
        "SELECT enabled FROM firmwares WHERE firmware_id = ?", (item.firmware_id,)
    ).fetchone()
    if firmware is None:
        return (
            pack.ItemSpec(item.firmware_id, item.prompt_no, "", ()),
            [],
            [
                _pack_rejection(
                    item.firmware_id, item.prompt_no, None, "firmware_not_found"
                )
            ],
            None,
        )
    config = conn.execute(
        """
        SELECT lang, variables_json
          FROM firmware_prompts
         WHERE firmware_id = ? AND prompt_no = ?
        """,
        (item.firmware_id, item.prompt_no),
    ).fetchone()
    if not firmware["enabled"]:
        preference = config["lang"] if config is not None else None
        return (
            pack.ItemSpec(item.firmware_id, item.prompt_no, preference or "", ()),
            [],
            [
                _pack_rejection(
                    item.firmware_id, item.prompt_no, preference, "firmware_disabled"
                )
            ],
            preference,
        )
    if config is None:
        return (
            pack.ItemSpec(item.firmware_id, item.prompt_no, "", ()),
            [],
            [
                _pack_rejection(
                    item.firmware_id, item.prompt_no, None, "prompt_not_configured"
                )
            ],
            None,
        )
    preference = config["lang"]
    declared = json.loads(config["variables_json"])

    allowed = pack.LANG_FALLBACK[preference]
    spec_preference = preference
    candidates: list[pack.Candidate] = []
    rows_by_id: dict[int, sqlite3.Row] = {}
    if approved:
        placeholders = ", ".join("?" for _ in approved)
        rows = conn.execute(
            f"SELECT * FROM templates WHERE id IN ({placeholders})", approved
        ).fetchall()
        rows_by_id = {row["id"]: row for row in rows}
    for template_id in approved:
        row = rows_by_id.get(template_id)
        if row is None:
            reasons.append(
                _pack_rejection(
                    item.firmware_id,
                    item.prompt_no,
                    preference,
                    "template_not_found",
                    template_id,
                )
            )
            continue
        if row["status"] != "published":
            reasons.append(
                _pack_rejection(
                    item.firmware_id,
                    item.prompt_no,
                    preference,
                    "template_not_published",
                    template_id,
                )
            )
            continue
        if row["prompt_no"] != item.prompt_no:
            reasons.append(
                _pack_rejection(
                    item.firmware_id,
                    item.prompt_no,
                    preference,
                    "template_prompt_mismatch",
                    template_id,
                )
            )
            continue
        candidate = pack.Candidate(
            template_id=row["id"],
            prompt_no=row["prompt_no"],
            lang=row["lang"],
            content=row["content"],
            variables=tuple(json.loads(row["variables_json"])),
            publish_seq=row["publish_seq"],
        )
        if not set(candidate.variables) <= set(declared):
            reasons.append(
                _pack_rejection(
                    item.firmware_id,
                    item.prompt_no,
                    preference,
                    "variables_unfillable",
                    template_id,
                )
            )
            continue
        if candidate.lang not in allowed:
            reasons.append(
                _pack_rejection(
                    item.firmware_id,
                    item.prompt_no,
                    preference,
                    "language_not_allowed",
                    template_id,
                )
            )
            continue
        candidates.append(candidate)

    spec = pack.ItemSpec(
        firmware_id=item.firmware_id,
        prompt_no=item.prompt_no,
        preference=spec_preference,
        variables=tuple(sorted(set(declared))),
    )
    candidates = [c for c in candidates if pack.is_eligible(c, spec)]
    # Deterministic option order: preferred language first, then smallest
    # bodies first, then newest publish, then id.
    candidates.sort(
        key=lambda c: (c.lang != spec.preference, c.body_bytes, -c.publish_seq, c.template_id)
    )
    return spec, candidates, reasons, preference


def create_pack(db_path: str, payload: PackCreate) -> dict[str, Any]:
    """Assemble a pack from one catalogue snapshot; write nothing."""
    with read_tx(db_path) as conn:
        specs: list[pack.ItemSpec] = []
        options: list[list[pack.Candidate]] = []
        skipped: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []

        for item in payload.items:
            spec, candidates, reasons, preference = _resolve_pack_item(conn, item)
            if not candidates:
                missing.append(
                    _item_rejection(
                        item.firmware_id, item.prompt_no, preference, reasons
                    )
                )
                continue
            specs.append(spec)
            options.append(candidates)
            skipped.extend(reasons)

        if missing:
            raise ApiError(
                409,
                "pack_missing_sentences",
                "pack not built: some items have no usable template",
                missing=missing,
            )

        result = pack.solve(specs, options, payload.byte_limit)
        if result.selection is None:
            raise ApiError(
                409,
                "pack_too_large",
                "pack not built: the required sentences exceed the byte limit",
                byte_limit=payload.byte_limit,
                required_bytes=result.required_bytes,
            )

        now = utcnow()
        pack_id = f"pack-{now[:10].replace('-', '')}-{secrets.token_hex(6)}"
        document = pack.build_document(
            pack_id=pack_id,
            created_at=now,
            byte_limit=payload.byte_limit,
            items=specs,
            selection=result.selection,
        )
        document["warnings"]["skipped"] = skipped
        return document


def play_pack(
    payload: Any,
) -> dict[str, Any]:
    """Render from the submitted pack alone; the catalogue is never read."""
    try:
        return pack.play(
            payload.pack,
            payload.firmware_id,
            payload.prompt_no,
            payload.variables,
        )
    except pack.PackItemNotFound as exc:
        raise ApiError(
            404,
            "pack_item_not_found",
            str(exc),
            firmware_id=exc.firmware_id,
            prompt_no=exc.prompt_no,
        )
    except pack.MissingVariables as exc:
        raise ApiError(
            422,
            "missing_variables",
            str(exc),
            missing_variables=exc.names,
        )
    except pack.InvalidVariableValue as exc:
        raise ApiError(
            422,
            "invalid_variable_value",
            str(exc),
        )
    except pack.PackDocumentError as exc:
        raise ApiError(422, "invalid_pack_document", str(exc))
