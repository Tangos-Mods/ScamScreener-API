"""What happens to an admin's review of a case when uploads arrive, change or disappear."""

from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core.account_ops import _delete_user_upload
from app.training_hub.core.admin_ops import (
    _admin_case_detail,
    _admin_cases,
    _delete_rejected_training_case_content,
    _delete_training_case,
    _update_training_case_label,
    _update_training_case_status,
)
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule, _scrub_regex_value
from app.training_hub.core.pipeline import _run_training_pipeline
from app.training_hub.core.upload_workflow import _accept_training_upload
from training_hub_support import Hub, anonymous_upload, case_payload, encode_cases, hub  # noqa: F401


def _upload(hub: Hub, *cases: dict, client_id: str | None = "client-1", user_id: int | None = None) -> dict:
    return _accept_training_upload(
        settings=hub.settings,
        payload=encode_cases(*cases),
        original_name="training-cases-v2.jsonl",
        source_ip="203.0.113.7",
        user_agent="ScamScreener/2.3.0+1.21.5",
        user_id=user_id,
        client_id=None if user_id is not None else client_id,
    )


def _case(hub: Hub, case_id: str) -> dict:
    return hub.rows("SELECT * FROM training_cases WHERE case_id = ?", (case_id,))[0]


def _review(hub: Hub, case_id: str, *, status: str, label: str | None = None) -> None:
    case_db_id = int(_case(hub, case_id)["id"])
    if label is not None:
        _update_training_case_label(hub.settings.database_path, case_db_id, label=label)
    _update_training_case_status(hub.settings.database_path, case_db_id, status=status)


def _bundled_cases(hub: Hub, owner: int) -> list[str]:
    result = _run_training_pipeline(hub.settings, owner)
    assert result["status"] == "prepared", result
    bundle_path = Path(hub.scalar("SELECT bundle_path FROM training_runs WHERE id = ?", (result["run_id"],)))
    return [json.loads(line)["caseId"] for line in bundle_path.read_text(encoding="utf-8").splitlines()]


def test_sending_a_reviewed_case_again_keeps_the_review(hub: Hub) -> None:
    _upload(hub, case_payload("case-1", label="risk"))
    _review(hub, "case-1", status="approved", label="safe")

    result = _upload(hub, case_payload("case-1", label="risk"), case_payload("case-2"))

    assert (result["inserted_cases"], result["updated_cases"]) == (1, 1)
    case = _case(hub, "case-1")
    assert (case["status"], case["label"]) == ("approved", "safe")
    assert int(case["source_upload_id"]) == int(result["upload_id"])


def test_changed_content_needs_a_new_review(hub: Hub) -> None:
    _upload(hub, case_payload("case-1", "first chat", label="risk"))
    _review(hub, "case-1", status="approved", label="safe")

    _upload(hub, case_payload("case-1", "a different chat", label="risk"))

    case = _case(hub, "case-1")
    assert (case["status"], case["label"]) == ("submitted", "risk")
    assert "a different chat" in case["payload_json"]


def test_other_clients_cannot_replace_a_case(hub: Hub) -> None:
    _upload(hub, case_payload("case-1", "original chat"), client_id="client-1")
    _review(hub, "case-1", status="approved")

    result = _upload(hub, case_payload("case-1", "injected chat"), client_id="client-2")

    assert (result["status"], result["inserted_cases"], result["updated_cases"]) == ("accepted", 0, 1)
    case = _case(hub, "case-1")
    assert case["status"] == "approved"
    assert "original chat" in case["payload_json"]


def test_a_linked_account_and_its_client_can_update_the_same_case(hub: Hub) -> None:
    alice = hub.add_user("alice")
    _upload(hub, case_payload("case-1", "from the mod"), client_id="client-1")
    hub.execute("UPDATE client_identities SET linked_user_id = ? WHERE normalized_client_id = 'client-1'", (alice,))

    _upload(hub, case_payload("case-1", "from the website"), user_id=alice)
    assert "from the website" in _case(hub, "case-1")["payload_json"]

    _upload(hub, case_payload("case-1", "from the mod again"), client_id="client-1")
    assert "from the mod again" in _case(hub, "case-1")["payload_json"]


def test_taking_a_verdict_back_reaches_the_hub(hub: Hub) -> None:
    _upload(hub, case_payload("case-1", label="risk"))
    _upload(hub, case_payload("case-1", label="safe"))
    assert _case(hub, "case-1")["label"] == "safe"

    result = _upload(hub, case_payload("case-1", label="risk"))

    assert result["status"] == "duplicate"
    assert _case(hub, "case-1")["label"] == "risk"


def test_deleting_an_upload_leaves_other_cases_alone(hub: Hub) -> None:
    alice = hub.add_user("alice")
    _upload(hub, case_payload("case-1", label="risk"), case_payload("case-2"), user_id=alice)
    last = _upload(hub, case_payload("case-3"), user_id=alice)
    _review(hub, "case-1", status="approved", label="safe")
    _review(hub, "case-2", status="rejected")

    _delete_user_upload(hub.settings, alice, int(last["upload_id"]))

    assert (_case(hub, "case-1")["status"], _case(hub, "case-1")["label"]) == ("approved", "safe")
    assert _case(hub, "case-2")["status"] == "rejected"
    assert hub.rows("SELECT id FROM training_cases WHERE case_id = 'case-3'") == []


def test_a_case_an_admin_deleted_stays_deleted(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    alice = hub.add_user("alice")
    first = _upload(hub, case_payload("case-1", "private chat"), user_id=alice)
    second = _upload(hub, case_payload("case-1", "private chat"), case_payload("case-2"), user_id=alice)
    _delete_training_case(hub.settings.database_path, int(_case(hub, "case-1")["id"]))

    assert _bundled_cases(hub, owner) == ["case-2"]
    _delete_user_upload(hub.settings, alice, int(second["upload_id"]))
    assert hub.rows("SELECT id FROM training_cases") == []
    assert int(hub.scalar("SELECT COUNT(*) FROM upload_cases WHERE upload_id = ?", (first["upload_id"],))) == 0


def test_deleted_rejected_content_is_not_part_of_new_bundles(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("case-1", "private chat"), case_payload("case-2"))
    _review(hub, "case-1", status="rejected")
    _delete_rejected_training_case_content(hub.settings.database_path)

    assert _bundled_cases(hub, owner) == ["case-2"]


def test_approving_and_rejecting_at_once_has_one_winner(hub: Hub) -> None:
    cases = [case_payload(f"case-{index}") for index in range(8)]
    _upload(hub, *cases)
    ids = [int(row["id"]) for row in hub.rows("SELECT id FROM training_cases ORDER BY id")]

    for case_db_id in ids:
        barrier = threading.Barrier(2)

        def _decide(status: str) -> bool:
            barrier.wait()
            return bool(_update_training_case_status(hub.settings.database_path, case_db_id, status=status)["changed"])

        with ThreadPoolExecutor(max_workers=2) as executor:
            assert sorted(executor.map(_decide, ("approved", "rejected"))) == [False, True]


def test_uploads_during_a_cleanup_do_not_restore_deleted_content(hub: Hub) -> None:
    cases = [case_payload(f"case-{index}") for index in range(60)]
    _upload(hub, *cases)
    hub.execute("UPDATE training_cases SET status = 'rejected'")
    barrier = threading.Barrier(4)

    def _reupload(index: int) -> None:
        barrier.wait()
        _upload(hub, *cases, case_payload(f"extra-{index}"))

    def _clean_up() -> None:
        barrier.wait()
        _delete_rejected_training_case_content(hub.settings.database_path)

    with ThreadPoolExecutor(max_workers=4) as executor:
        for future in [executor.submit(_reupload, index) for index in range(3)] + [executor.submit(_clean_up)]:
            future.result()

    leftovers = hub.rows(
        "SELECT case_id FROM training_cases WHERE content_deleted_at IS NOT NULL AND payload_json NOT IN ('', '{}')"
    )
    assert leftovers == []


def test_a_case_with_numbers_out_of_range_can_still_be_opened(hub: Hub) -> None:
    payload = case_payload("case-1")
    _upload(hub, payload)
    stored = json.dumps(payload)[:-1] + ', "supervision": {"contextStage": {"signalMessageIndices": [1e999, 3]}}}'
    hub.execute("UPDATE training_cases SET payload_json = ?", (stored,))

    detail = _admin_case_detail(hub.settings.database_path, int(_case(hub, "case-1")["id"]))

    assert detail is not None
    assert detail["context_stage"]["signal_message_indices"] == [3]


@pytest.mark.parametrize("search", ["Händler", "händler", "GRÜSSE vom", "100% legit", "a_b"])
def test_case_search_finds_the_text_as_written(hub: Hub, search: str) -> None:
    _upload(hub, case_payload("case-1", "GRÜSSE vom Händler, 100% legit a_b"), case_payload("case-2", "nothing here 100 axb"))

    assert [case["case_id"] for case in _admin_cases(hub.settings.database_path, search)] == ["case-1"]


def test_case_search_treats_wildcards_as_text(hub: Hub) -> None:
    _upload(hub, case_payload("case-1", "plain text"))

    assert _admin_cases(hub.settings.database_path, "%") == []
    assert _admin_cases(hub.settings.database_path, "p_ain") == []


def test_scrub_rule_counters_only_count_stored_uploads(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    rule = _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=owner, pattern_text="discord", match_mode="contains", use_regex=False
    )
    cases = [case_payload("case-1", "join my discord"), case_payload("case-2")]
    for _ in range(3):
        _upload(hub, *cases)
    limited = hub.with_settings(max_uploads_per_day_per_user=1)
    refused = _upload(limited, *cases, case_payload("case-3", "discord again"), case_payload("case-4"))
    assert refused["status"] == "quota-exceeded"

    assert int(hub.scalar("SELECT match_count FROM content_scrub_rules WHERE id = ?", (rule["id"],))) == 1


def test_uploads_that_match_the_same_rules_do_not_deadlock(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    words = ["alpha", "beta", "gamma"]
    for word in words:
        _create_content_scrub_rule(
            hub.settings.database_path, actor_user_id=owner, pattern_text=word, match_mode="contains", use_regex=False
        )
    client = TestClient(hub.create_app())

    def _send(index: int) -> int:
        order = words if index % 2 else list(reversed(words))
        hits = [case_payload(f"hit-{index}-{word}", word) for word in order]
        return anonymous_upload(client, f"client-{index}", encode_cases(*hits, case_payload(f"ok-{index}"))).status_code

    with ThreadPoolExecutor(max_workers=6) as executor:
        assert list(executor.map(_send, range(18))) == [201] * 18
    assert {int(row["match_count"]) for row in hub.rows("SELECT match_count FROM content_scrub_rules")} == {18}


@pytest.mark.parametrize(
    ("pattern", "text", "rest"),
    [
        (r"\d{4}", "call 0151234", "call 015"),
        (r"[A-Z]{2}", "ABC", "A"),
        (r"(?i)DISCORD", "join discord", "join "),
        (r"a|bc", "xbc", "x"),
        (r"(?x) \d+  # a number", "code 12", "code "),
        (r"foo$", "a foo", "a "),
    ],
)
def test_regex_rules_match_at_the_very_end(pattern: str, text: str, rest: str) -> None:
    assert _scrub_regex_value(text, re.compile(pattern), "ends_with") == (rest, 1)
    assert _scrub_regex_value(text + " .", re.compile(pattern), "ends_with") == (text + " .", 0)


def test_large_uploads_are_indexed_completely(hub: Hub) -> None:
    cases = [case_payload(f"case-{index:04d}", f"message {index}") for index in range(1_050)]

    assert _upload(hub, *cases[:700])["inserted_cases"] == 700
    result = _upload(hub, *cases)

    assert (result["inserted_cases"], result["updated_cases"]) == (350, 700)
    assert int(hub.scalar("SELECT COUNT(*) FROM training_cases")) == 1_050
    assert int(hub.scalar("SELECT COUNT(*) FROM upload_cases")) == 1_750


def test_a_single_case_has_a_size_limit(hub: Hub) -> None:
    response = anonymous_upload(TestClient(hub.create_app()), "client-1", encode_cases(case_payload("case-1", "x" * 1_000_001)))

    assert response.status_code == 400
    assert "longer than 1000000 characters" in response.json()["detail"]
