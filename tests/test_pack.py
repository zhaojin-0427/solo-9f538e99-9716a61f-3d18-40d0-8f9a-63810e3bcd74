"""Offline pack assembly and catalogue-independent replay."""

from __future__ import annotations

from tests.conftest import make_firmware, make_template, play


def build(client, byte_limit, items):
    return client.post("/api/packs", json={"byte_limit": byte_limit, "items": items})


def item(firmware_id, prompt_no, *template_ids):
    return {
        "firmware_id": firmware_id,
        "prompt_no": prompt_no,
        "template_ids": list(template_ids),
    }


def replay(client, pack, firmware_id, prompt_no, variables=None):
    return client.post(
        "/api/packs/play",
        json={
            "pack": pack,
            "firmware_id": firmware_id,
            "prompt_no": prompt_no,
            "variables": variables or {},
        },
    )


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def test_pack_selects_preferred_language_and_counts_utf8_bytes(client):
    english = make_template(client, "P1", "en", "Please gather at the gate.")
    chinese = make_template(client, "P1", "zh", "请到大门集合。")
    make_firmware(client, "fw-EN", [{"prompt_no": "P1", "lang": "en", "variables": []}])

    response = build(client, 500, [item("fw-EN", "P1", english["id"], chinese["id"])])
    assert response.status_code == 201, response.text
    body = response.json()

    assert body["item_count"] == 1
    assert body["preferred_count"] == 1
    assert body["items"][0]["lang"] == "en"
    assert body["items"][0]["fallback"] is False
    assert body["items"][0]["template_id"] == english["id"]
    assert body["byte_size"] == len("Please gather at the gate.".encode("utf-8"))
    assert body["warnings"]["fallbacks"] == []


def test_chinese_preferred_never_takes_english(client):
    english = make_template(client, "P1", "en", "English only")
    chinese = make_template(client, "P1", "zh", "只有中文")
    make_firmware(client, "fw-ZH", [{"prompt_no": "P1", "lang": "zh", "variables": []}])

    body = build(
        client, 500, [item("fw-ZH", "P1", english["id"], chinese["id"])]
    ).json()
    assert body["items"][0]["lang"] == "zh"
    assert body["items"][0]["template_id"] == chinese["id"]
    assert body["preferred_count"] == 1

    # An English template alone is not an eligible substitute for Chinese.
    english_only = make_template(client, "P2", "en", "Nope")
    client.put(
        "/api/firmwares/fw-ZH/enable",
        json={
            "prompts": [
                {"prompt_no": "P1", "lang": "zh", "variables": []},
                {"prompt_no": "P2", "lang": "zh", "variables": []},
            ]
        },
    )
    refused = build(client, 500, [item("fw-ZH", "P2", english_only["id"])])
    assert refused.status_code == 409
    assert refused.json()["code"] == "pack_missing_sentences"


def test_english_falls_back_to_chinese_when_only_chinese_is_approved(client):
    chinese = make_template(client, "P1", "zh", "请到{地点}")
    make_firmware(
        client, "fw-EN", [{"prompt_no": "P1", "lang": "en", "variables": ["地点"]}]
    )

    body = build(client, 500, [item("fw-EN", "P1", chinese["id"])]).json()
    assert body["items"][0]["lang"] == "zh"
    assert body["items"][0]["fallback"] is True
    assert body["preferred_count"] == 0
    assert body["warnings"]["fallbacks"] == [
        {
            "firmware_id": "fw-EN",
            "prompt_no": "P1",
            "preference_lang": "en",
            "used_lang": "zh",
        }
    ]


def test_shared_body_is_stored_and_counted_once(client):
    shared = make_template(client, "P1", "en", "Welcome to the museum.")
    make_firmware(client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": []}])
    make_firmware(client, "fw-B", [{"prompt_no": "P1", "lang": "en", "variables": []}])

    size = len("Welcome to the museum.".encode("utf-8"))
    # Both items share one sentence, so only one body must fit.
    response = build(
        client,
        size,
        [item("fw-A", "P1", shared["id"]), item("fw-B", "P1", shared["id"])],
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["item_count"] == 2
    assert body["byte_size"] == size
    assert len(body["contents"]) == 1
    assert body["contents"][0]["prompt_nos"] == ["P1"]
    assert {entry["firmware_id"] for entry in body["items"]} == {"fw-A", "fw-B"}


def test_duplicate_bodies_across_languages_share_one_content(client):
    # Same literal text in two languages is still one body.
    zh = make_template(client, "P1", "zh", "OK")
    en = make_template(client, "P1", "en", "OK")
    make_firmware(client, "fw-ZH", [{"prompt_no": "P1", "lang": "zh", "variables": []}])
    make_firmware(client, "fw-EN", [{"prompt_no": "P1", "lang": "en", "variables": []}])

    body = build(
        client, 2, [item("fw-ZH", "P1", zh["id"]), item("fw-EN", "P1", en["id"])]
    ).json()
    assert body["byte_size"] == 2
    assert len(body["contents"]) == 1
    assert body["contents"][0]["langs"] == ["en", "zh"]
    # Each item still records its own language.
    assert {entry["lang"] for entry in body["items"]} == {"en", "zh"}


def test_pack_too_large_reports_minimum_required_bytes(client):
    first = make_template(client, "P1", "en", "abcdefghij")
    second = make_template(client, "P2", "en", "klmnopqrst")
    make_firmware(
        client,
        "fw-A",
        [
            {"prompt_no": "P1", "lang": "en", "variables": []},
            {"prompt_no": "P2", "lang": "en", "variables": []},
        ],
    )

    response = build(
        client, 19, [item("fw-A", "P1", first["id"]), item("fw-A", "P2", second["id"])]
    )
    assert response.status_code == 409
    payload = response.json()
    assert payload["code"] == "pack_too_large"
    assert payload["byte_limit"] == 19
    assert payload["required_bytes"] == 20


def test_missing_sentence_lists_items_and_returns_no_pack(client):
    published = make_template(client, "P1", "en", "Fine")
    primary = make_template(client, "P2", "en", "Primary")
    make_template(client, "P2", "en", "Backup")
    make_firmware(
        client,
        "fw-A",
        [
            {"prompt_no": "P1", "lang": "en", "variables": []},
            {"prompt_no": "P2", "lang": "en", "variables": []},
        ],
    )
    # Withdrawing the primary is allowed because the backup still covers P2.
    assert client.post(f"/api/templates/{primary['id']}/withdraw").status_code == 200

    response = build(
        client,
        500,
        [
            item("fw-A", "P1", published["id"]),
            item("fw-A", "P2", primary["id"]),
            item("fw-missing", "P1", published["id"]),
        ],
    )
    assert response.status_code == 409
    payload = response.json()
    assert payload["code"] == "pack_missing_sentences"
    listed = {(entry["firmware_id"], entry["prompt_no"]) for entry in payload["missing"]}
    assert listed == {("fw-A", "P2"), ("fw-missing", "P1")}
    reasons = {
        (entry["firmware_id"], entry["prompt_no"]): {
            item["reason"] for item in entry["reasons"]
        }
        for entry in payload["missing"]
    }
    assert reasons[("fw-A", "P2")] == {"template_not_published"}
    assert reasons[("fw-missing", "P1")] == {"firmware_not_found"}
    assert "pack_id" not in payload


def test_disabled_firmware_cannot_contribute_items(client):
    template = make_template(client, "P1", "en", "Fine")
    make_firmware(client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": []}])
    client.post("/api/firmwares/fw-A/disable")

    response = build(client, 500, [item("fw-A", "P1", template["id"])])
    assert response.status_code == 409
    reasons = response.json()["missing"][0]["reasons"]
    assert [entry["reason"] for entry in reasons] == ["firmware_disabled"]


def test_variable_unfillable_is_missing_but_bad_approved_id_is_skipped(client):
    needs_time = make_template(client, "P1", "en", "At {time}")
    plain = make_template(client, "P1", "en", "Any time")
    make_firmware(client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": []}])

    # The plain template fills the item; the unfillable id is reported as skipped.
    body = build(
        client, 500, [item("fw-A", "P1", needs_time["id"], plain["id"])]
    ).json()
    assert body["items"][0]["template_id"] == plain["id"]
    assert [entry["reason"] for entry in body["warnings"]["skipped"]] == [
        "variables_unfillable"
    ]

    # Without the plain one, the item has no sentence at all.
    refused = build(client, 500, [item("fw-A", "P1", needs_time["id"])])
    assert refused.status_code == 409
    assert refused.json()["missing"][0]["reasons"][0]["reason"] == "variables_unfillable"


# ---------------------------------------------------------------------------
# Optimisation
# ---------------------------------------------------------------------------


def test_prefers_preferred_language_over_byte_savings(client):
    # English costs more but the limit is generous: use English for both.
    a_en = make_template(client, "P1", "en", "AAAAAAAAAA")
    a_zh = make_template(client, "P1", "zh", "甲")
    b_en = make_template(client, "P2", "en", "BBBBBBBBBB")
    b_zh = make_template(client, "P2", "zh", "乙")
    make_firmware(
        client,
        "fw-A",
        [
            {"prompt_no": "P1", "lang": "en", "variables": []},
            {"prompt_no": "P2", "lang": "en", "variables": []},
        ],
    )

    body = build(
        client,
        100,
        [
            item("fw-A", "P1", a_en["id"], a_zh["id"]),
            item("fw-A", "P2", b_en["id"], b_zh["id"]),
        ],
    ).json()
    assert body["preferred_count"] == 2
    assert [entry["lang"] for entry in body["items"]] == ["en", "en"]


def test_maximises_preferred_items_within_limit(client):
    a_en = make_template(client, "P1", "en", "ENGLISH-A")
    a_zh = make_template(client, "P1", "zh", "ZH-A")
    b_en = make_template(client, "P2", "en", "ENGLISH-B")
    b_zh = make_template(client, "P2", "zh", "ZH-B")
    make_firmware(
        client,
        "fw-A",
        [
            {"prompt_no": "P1", "lang": "en", "variables": []},
            {"prompt_no": "P2", "lang": "en", "variables": []},
        ],
    )

    # Both preferred = 18 bytes, over the 13-byte limit; one preferred = 13.
    body = build(
        client,
        13,
        [
            item("fw-A", "P1", a_en["id"], a_zh["id"]),
            item("fw-A", "P2", b_en["id"], b_zh["id"]),
        ],
    ).json()
    assert body["preferred_count"] == 1
    assert body["byte_size"] == 13
    assert sum(entry["lang"] == "en" for entry in body["items"]) == 1


def test_tie_on_preferred_count_takes_fewest_bytes(client):
    a_en = make_template(client, "P1", "en", "AAAA")
    a_zh = make_template(client, "P1", "zh", "甲")
    b_en = make_template(client, "P2", "en", "BBBB")
    b_zh = make_template(client, "P2", "zh", "甲乙丙")
    make_firmware(
        client,
        "fw-A",
        [
            {"prompt_no": "P1", "lang": "en", "variables": []},
            {"prompt_no": "P2", "lang": "en", "variables": []},
        ],
    )

    # Preferred both = 8 > limit 7. One preferred: either 4+9=13 (A en) or
    # 3+4=7 (B en). Both have one preferred item; the cheaper combination wins.
    body = build(
        client,
        7,
        [
            item("fw-A", "P1", a_en["id"], a_zh["id"]),
            item("fw-A", "P2", b_en["id"], b_zh["id"]),
        ],
    ).json()
    assert body["preferred_count"] == 1
    assert body["byte_size"] == 7
    langs = [entry["lang"] for entry in body["items"]]
    assert langs == ["zh", "en"]


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def test_replay_uses_only_the_pack_after_edits_withdrawals_and_reconfigure(client):
    template = make_template(client, "P1", "en", "Meet at {place}.")
    make_firmware(
        client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": ["place"]}]
    )
    pack = build(client, 500, [item("fw-A", "P1", template["id"])]).json()

    # Change everything the catalogue side can change.
    client.post("/api/firmwares/fw-A/disable")
    assert (
        client.patch(
            f"/api/templates/{template['id']}", json={"content": "Edited beyond recognition."}
        ).status_code
        == 200
    )
    assert client.post(f"/api/templates/{template['id']}/withdraw").status_code == 200
    replacement = make_template(client, "P1", "zh", "新的句子")
    client.put(
        "/api/firmwares/fw-A/enable",
        json={"prompts": [{"prompt_no": "P1", "lang": "zh", "variables": []}]},
    )

    response = replay(client, pack, "fw-A", "P1", {"place": "north gate"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["text"] == "Meet at north gate."
    assert body["used_lang"] == "en"
    assert body["template_id"] == template["id"]
    assert body["content_ref"] == pack["items"][0]["content_ref"]

    # The live catalogue now serves the replacement, not the pack.
    live = play(client, "fw-A", "P1").json()
    assert live["template_id"] == replacement["id"]
    assert live["text"] == "新的句子"


def test_replay_returns_actual_language_on_fallback(client):
    chinese = make_template(client, "P1", "zh", "请到{地点}")
    make_firmware(
        client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": ["地点"]}]
    )
    pack = build(client, 500, [item("fw-A", "P1", chinese["id"])]).json()

    response = replay(client, pack, "fw-A", "P1", {"地点": "北门"})
    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "请到北门"
    assert body["used_lang"] == "zh"
    assert body["requested_lang"] == "en"
    assert body["fallback"] is True
    assert response.headers["X-Prompt-Fallback"] == "en->zh"


def test_replay_errors_for_unknown_item_missing_values_and_bad_pack(client):
    template = make_template(client, "P1", "en", "Hi {name}")
    make_firmware(
        client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": ["name"]}]
    )
    pack = build(client, 500, [item("fw-A", "P1", template["id"])]).json()

    assert replay(client, pack, "fw-A", "P9").status_code == 404
    missing = replay(client, pack, "fw-A", "P1")
    assert missing.status_code == 422
    assert missing.json()["code"] == "missing_variables"
    assert missing.json()["missing_variables"] == ["name"]

    broken = dict(pack, format_version=99)
    bad = replay(client, broken, "fw-A", "P1", {"name": "x"})
    assert bad.status_code == 422
    assert bad.json()["code"] == "invalid_pack_document"

    assert replay(client, pack, "fw-A", "P1", {"name": {"nested": 1}}).status_code == 422


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------


def test_pack_request_limits_and_uniqueness(client):
    template = make_template(client, "P1", "en", "x")
    make_firmware(client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": []}])

    too_many = build(
        client,
        10,
        [item("fw-A", f"P{i}", template["id"]) for i in range(9)],
    )
    assert too_many.status_code == 422

    assert build(client, 10, []).status_code == 422
    assert build(client, 0, [item("fw-A", "P1", template["id"])]).status_code == 422

    five_ids = build(client, 10, [item("fw-A", "P1", *range(1, 6))])
    assert five_ids.status_code == 422

    duplicated = build(
        client,
        10,
        [item("fw-A", "P1", template["id"]), item("fw-A", "P1", template["id"])],
    )
    assert duplicated.status_code == 422


def test_bytes_are_utf8_not_characters(client):
    chinese = make_template(client, "P1", "zh", "请到大门集合。")
    make_firmware(client, "fw-ZH", [{"prompt_no": "P1", "lang": "zh", "variables": []}])

    assert len("请到大门集合。") == 7
    assert len("请到大门集合。".encode("utf-8")) == 21

    # 20 bytes is enough for 7 characters but not for their UTF-8 encoding.
    refused = build(client, 20, [item("fw-ZH", "P1", chinese["id"])])
    assert refused.status_code == 409
    assert refused.json()["required_bytes"] == 21

    ok = build(client, 21, [item("fw-ZH", "P1", chinese["id"])])
    assert ok.status_code == 201
    assert ok.json()["byte_size"] == 21


def test_template_for_another_prompt_and_unknown_template_are_rejected(client):
    make_template(client, "P1", "en", "Playable backup")
    other = make_template(client, "P2", "en", "Other prompt")
    make_firmware(client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": []}])

    response = build(client, 500, [item("fw-A", "P1", other["id"], 9999)])
    assert response.status_code == 409
    reasons = response.json()["missing"][0]["reasons"]
    assert {entry["reason"] for entry in reasons} == {
        "template_prompt_mismatch",
        "template_not_found",
    }


def test_building_a_pack_does_not_write_to_the_catalogue(client):
    template = make_template(client, "P1", "en", "Hello")
    make_firmware(client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": []}])
    before = client.get("/api/templates").json()
    firmware_before = client.get("/api/firmwares").json()

    assert build(client, 500, [item("fw-A", "P1", template["id"])]).status_code == 201

    assert client.get("/api/templates").json() == before
    assert client.get("/api/firmwares").json() == firmware_before


def test_eight_items_are_allowed_and_nine_are_not(client):
    template = make_template(client, "P1", "en", "Shared")
    for index in range(8):
        make_firmware(
            client,
            f"fw-{index}",
            [{"prompt_no": "P1", "lang": "en", "variables": []}],
        )
    eight = [item(f"fw-{index}", "P1", template["id"]) for index in range(8)]
    body = build(client, 6, eight).json()
    assert body["item_count"] == 8
    assert body["byte_size"] == len("Shared")  # one shared body


def test_pack_replay_survives_firmware_disabled_and_firmware_reenabled_in_chinese(client):
    template = make_template(client, "P1", "en", "Hello {who}")
    make_firmware(
        client, "fw-A", [{"prompt_no": "P1", "lang": "en", "variables": ["who"]}]
    )
    pack = build(client, 500, [item("fw-A", "P1", template["id"])]).json()

    client.post("/api/firmwares/fw-A/disable")
    assert replay(client, pack, "fw-A", "P1", {"who": "guest"}).json()["text"] == "Hello guest"

    make_template(client, "P1", "zh", "你好")
    client.put(
        "/api/firmwares/fw-A/enable",
        json={"prompts": [{"prompt_no": "P1", "lang": "zh", "variables": []}]},
    )
    body = replay(client, pack, "fw-A", "P1", {"who": "guest"}).json()
    assert body["text"] == "Hello guest"
    assert body["used_lang"] == "en"
