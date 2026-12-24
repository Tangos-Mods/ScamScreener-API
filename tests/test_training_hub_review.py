"""What happens to an admin's review of a case when uploads arrive, change or disappear."""

from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core import account_ops, admin_ops, upload_workflow
from app.training_hub.core.account_ops import _delete_user_upload
from app.training_hub.core.admin_ops import (
    _admin_case_detail,
    _admin_cases,
    _approve_training_cases,
    _delete_rejected_training_case_content,
    _delete_training_case,
    _update_training_case_label,
    _update_training_case_status,
)
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.scrub_matching import count_regex_matches
from app.training_hub.core.pipeline import _run_training_pipeline
from app.training_hub.core.recovery_retention import _run_retention_cleanup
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


def _approve_submitted_cases(hub: Hub) -> None:
    for row in hub.rows("SELECT case_id FROM training_cases WHERE status = 'submitted'"):
        _review(hub, row["case_id"], status="approved")


def _bundle(hub: Hub, owner: int) -> list[dict]:
    result = _run_training_pipeline(hub.settings, owner)
    assert result["status"] == "prepared", result
    run = hub.rows("SELECT bundle_path, case_count FROM training_runs WHERE id = ?", (result["run_id"],))[0]
    cases = [json.loads(line) for line in Path(run["bundle_path"]).read_text(encoding="utf-8").splitlines()]
    assert int(run["case_count"]) == len(cases)
    return cases


def _bundled_cases(hub: Hub, owner: int) -> list[str]:
    return [case["caseId"] for case in _bundle(hub, owner)]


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


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_a_review_stays_when_only_the_export_format_changes(hub: Hub, status: str) -> None:
    _upload(hub, case_payload("case-1", label="risk"), case_payload("case-2", label="risk"))
    _review(hub, "case-1", status=status, label="safe")

    # A new release of the mod exports one more field for every message.
    newer = [case_payload("case-1", label="risk"), case_payload("case-2", label="risk")]
    for case in newer:
        case["caseData"]["messages"][0]["mappingIds"] = ["stage.rule:rule.link"]
    result = _upload(hub, *newer)

    case = _case(hub, "case-1")
    assert (case["status"], case["label"]) == (status, "safe")
    assert "rule.link" in case["payload_json"]
    assert int(case["source_upload_id"]) == int(result["upload_id"])
    assert (_case(hub, "case-2")["status"], _case(hub, "case-2")["label"]) == ("submitted", "risk")


def test_a_new_verdict_of_the_player_does_not_replace_a_corrected_label(hub: Hub) -> None:
    _upload(hub, case_payload("case-1", label="risk"), case_payload("case-2", label="risk"))
    _review(hub, "case-1", status="approved", label="safe")
    _review(hub, "case-2", status="approved")

    _upload(hub, case_payload("case-1", label="ignored"), case_payload("case-2", label="ignored"))

    assert (_case(hub, "case-1")["status"], _case(hub, "case-1")["label"]) == ("approved", "safe")
    # Nobody has corrected this label. The approval was for the old one, so the case has to be reviewed again.
    assert (_case(hub, "case-2")["status"], _case(hub, "case-2")["label"]) == ("submitted", "ignored")


def test_a_rejected_case_does_not_return_with_another_verdict(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("case-1", label="risk"), case_payload("case-2"))
    _review(hub, "case-1", status="rejected")

    _upload(hub, case_payload("case-1", label="safe"), case_payload("case-2"))
    _approve_submitted_cases(hub)

    assert _case(hub, "case-1")["status"] == "rejected"
    assert _bundled_cases(hub, owner) == ["case-2"]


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


def test_changing_a_verdict_back_and_forth_always_keeps_the_last_one(hub: Hub) -> None:
    for label in ("risk", "safe", "risk", "safe", "risk"):
        _upload(hub, case_payload("case-1", label=label))
        assert _case(hub, "case-1")["label"] == label


def test_a_file_is_applied_when_its_client_was_linked_after_the_first_try(hub: Hub) -> None:
    alice = hub.add_user("alice")
    _upload(hub, case_payload("case-1", label="risk"), user_id=alice)
    newer = case_payload("case-1", label="safe")
    _upload(hub, newer, client_id="client-1")
    assert _case(hub, "case-1")["label"] == "risk"
    hub.execute("UPDATE client_identities SET linked_user_id = ? WHERE normalized_client_id = 'client-1'", (alice,))

    assert _upload(hub, newer, client_id="client-1")["status"] == "duplicate"

    assert _case(hub, "case-1")["label"] == "safe"


def test_repeating_an_upload_with_cases_of_others_changes_nothing(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    _upload(hub, case_payload("case-1", "original chat"), client_id="client-1")
    own = (case_payload("case-1", "other chat"), case_payload("case-2"))
    _upload(hub, *own, client_id="client-2")
    monkeypatch.setattr(upload_workflow, "_ingest_cases_from_upload", lambda *args, **kwargs: pytest.fail("applied again"))

    assert _upload(hub, *own, client_id="client-2")["status"] == "duplicate"


def test_deleting_an_upload_does_not_replace_a_case_of_somebody_else(hub: Hub) -> None:
    alice, mallory = hub.add_user("alice"), hub.add_user("mallory")
    _upload(hub, case_payload("case-1", "original chat"), user_id=alice)
    _review(hub, "case-1", status="approved", label="safe")
    first = _upload(hub, case_payload("case-1", "injected chat"), user_id=mallory)
    _upload(hub, case_payload("case-1", "injected again"), user_id=mallory)

    _delete_user_upload(hub.settings, mallory, int(first["upload_id"]))

    case = _case(hub, "case-1")
    assert (case["status"], case["label"], case["created_by_user_id"]) == ("approved", "safe", alice)
    assert "original chat" in case["payload_json"]


def test_deleting_an_old_upload_keeps_the_owner_of_its_cases(hub: Hub) -> None:
    alice, mallory = hub.add_user("alice"), hub.add_user("mallory")
    first = _upload(hub, case_payload("case-1", "version 1"), user_id=alice)
    _upload(hub, case_payload("case-1", "injected chat"), user_id=mallory)
    _upload(hub, case_payload("case-1", "version 2"), user_id=alice)

    _delete_user_upload(hub.settings, alice, int(first["upload_id"]))
    assert "version 2" in _case(hub, "case-1")["payload_json"]
    _upload(hub, case_payload("case-1", "injected again"), user_id=mallory)
    _upload(hub, case_payload("case-1", "version 3"), user_id=alice)

    case = _case(hub, "case-1")
    assert case["created_by_user_id"] == alice
    assert "version 3" in case["payload_json"]


def test_deleting_the_current_version_brings_back_the_one_before(hub: Hub) -> None:
    alice, mallory = hub.add_user("alice"), hub.add_user("mallory")
    _upload(hub, case_payload("case-1", "version 1"), user_id=alice)
    current = _upload(hub, case_payload("case-1", "version 2"), user_id=alice)
    _upload(hub, case_payload("case-1", "injected chat"), user_id=mallory)
    _review(hub, "case-1", status="approved")

    _delete_user_upload(hub.settings, alice, int(current["upload_id"]))

    case = _case(hub, "case-1")
    assert (case["status"], case["created_by_user_id"]) == ("submitted", alice)
    assert "version 1" in case["payload_json"]


def test_deleting_an_older_upload_keeps_a_verdict_that_was_taken_back(hub: Hub) -> None:
    alice = hub.add_user("alice")
    oldest = _upload(hub, case_payload("case-1", "draft"), user_id=alice)
    risk = _upload(hub, case_payload("case-1", label="risk"), user_id=alice)
    _upload(hub, case_payload("case-1", label="safe"), user_id=alice)
    _upload(hub, case_payload("case-1", label="risk"), user_id=alice)
    _review(hub, "case-1", status="approved")

    _delete_user_upload(hub.settings, alice, int(oldest["upload_id"]))

    case = _case(hub, "case-1")
    assert (case["status"], case["label"], case["source_upload_id"]) == ("approved", "risk", risk["upload_id"])


def test_cases_uploaded_while_another_upload_is_deleted_are_kept(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    shared = [case_payload(f"case-{number}") for number in range(5)]
    own = _upload(hub, *shared, user_id=alice)
    in_between = threading.Thread(target=lambda: _upload(hub, *shared, case_payload("only-bob"), user_id=bob))
    original = account_ops._case_ids_in_uploads

    def _then_upload(*args: object) -> set[str]:
        case_ids = original(*args)
        in_between.start()
        in_between.join(timeout=1)  # SQLite makes the upload wait until the deletion is finished.
        return case_ids

    monkeypatch.setattr(account_ops, "_case_ids_in_uploads", _then_upload)
    _delete_user_upload(hub.settings, alice, int(own["upload_id"]))
    in_between.join()

    rows = hub.rows("SELECT case_id, created_by_user_id FROM training_cases ORDER BY case_id")
    assert [row["case_id"] for row in rows] == [*(f"case-{number}" for number in range(5)), "only-bob"]
    assert {row["created_by_user_id"] for row in rows} == {bob}


def test_content_deleted_while_an_upload_is_deleted_stays_deleted(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    own = _upload(hub, case_payload("case-1", "version 1"), user_id=alice)
    _upload(hub, case_payload("case-1", "version 1"), case_payload("case-2"), user_id=bob)
    _review(hub, "case-1", status="rejected")
    in_between = threading.Thread(target=lambda: _delete_rejected_training_case_content(hub.settings.database_path))
    original = account_ops._case_ids_in_uploads

    def _then_delete(*args: object) -> set[str]:
        case_ids = original(*args)
        in_between.start()
        in_between.join(timeout=1)
        return case_ids

    monkeypatch.setattr(account_ops, "_case_ids_in_uploads", _then_delete)
    _delete_user_upload(hub.settings, alice, int(own["upload_id"]))
    in_between.join()

    assert (_case(hub, "case-1")["status"], _case(hub, "case-1")["payload_json"]) == ("rejected", "{}")
    assert hub.rows("SELECT id FROM upload_cases WHERE case_id = 'case-1'") == []


@pytest.mark.parametrize("trigger", ["training-run", "retention"])
def test_deleted_content_that_an_older_version_brought_back_is_removed(hub: Hub, trigger: str) -> None:
    alice = hub.add_user("alice", admin=True)
    texts = {"in-index": "deleted text", "in-case": "deleted text", "kept": "hello"}
    upload = _upload(hub, *(case_payload(case_id, text) for case_id, text in texts.items()), user_id=alice)
    entries = hub.rows("SELECT * FROM upload_cases WHERE case_id <> 'kept'")
    for case_id in ("in-index", "in-case"):
        _review(hub, case_id, status="rejected")
    _delete_rejected_training_case_content(hub.settings.database_path)
    for entry in entries:
        hub.execute(
            "INSERT INTO upload_cases (upload_id, case_id, label, outcome, tag_ids_json, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
            tuple(entry[key] for key in ("upload_id", "case_id", "label", "outcome", "tag_ids_json", "payload_json")),
        )
    hub.execute(
        "UPDATE training_cases SET status = 'submitted', payload_json = ?, source_upload_id = ? WHERE case_id = 'in-case'",
        (entries[0]["payload_json"], upload["upload_id"]),
    )

    assert _upload(hub, case_payload("in-case", "deleted text"), user_id=alice)["skipped_rejected_cases"] == 1

    if trigger == "training-run":
        _review(hub, "kept", status="approved")
        assert _bundled_cases(hub, alice) == ["kept"]
    else:
        assert _run_retention_cleanup(hub.settings)["restored_case_content"] == 2
        assert _run_retention_cleanup(hub.settings)["restored_case_content"] == 0

    assert "deleted text" not in str(hub.rows("SELECT * FROM training_cases") + hub.rows("SELECT * FROM upload_cases"))
    assert (_case(hub, "in-case")["status"], _case(hub, "in-case")["label"]) == ("rejected", "")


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
    _approve_submitted_cases(hub)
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
    _approve_submitted_cases(hub)

    assert _bundled_cases(hub, owner) == ["case-2"]


def test_a_deleted_case_returns_with_the_next_changed_file(hub: Hub) -> None:
    """The mod sends its complete file again as soon as it has a new case. Only "Delete Rejected" blocks one."""
    _upload(hub, case_payload("case-1"), case_payload("case-2"))
    _delete_training_case(hub.settings.database_path, int(_case(hub, "case-1")["id"]))

    assert _upload(hub, case_payload("case-1"), case_payload("case-2"))["status"] == "duplicate"
    assert hub.rows("SELECT id FROM training_cases WHERE case_id = 'case-1'") == []

    _upload(hub, case_payload("case-1"), case_payload("case-2"), case_payload("case-3"))
    assert _case(hub, "case-1")["status"] == "submitted"


def test_only_approved_cases_are_part_of_new_bundles(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("rejected"), case_payload("approved"), case_payload("not-reviewed"))
    _review(hub, "rejected", status="rejected")
    _review(hub, "approved", status="approved")

    assert _bundled_cases(hub, owner) == ["approved"]


def test_an_approved_case_with_a_changed_chat_waits_for_a_new_review(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("case-1", "first version"), case_payload("case-2"))
    _approve_submitted_cases(hub)
    _upload(hub, case_payload("case-1", "second version"), case_payload("case-2"))

    assert _bundled_cases(hub, owner) == ["case-2"]
    _approve_submitted_cases(hub)
    assert _bundled_cases(hub, owner) == ["case-1", "case-2"]


@pytest.mark.parametrize("status", ["submitted", "rejected"])
def test_a_bundle_without_any_approved_case_is_not_built(hub: Hub, status: str) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("case-1"))
    if status == "rejected":
        _review(hub, "case-1", status="rejected")

    result = _run_training_pipeline(hub.settings, owner)

    assert (result["status"], result["run_id"]) == ("failed", None)
    assert "approved" in result["message"]
    assert list(hub.settings.bundles_dir.iterdir()) == []


def test_every_case_is_in_a_bundle_once_in_its_current_version(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("case-1", "first version"), case_payload("case-2"))
    _upload(hub, case_payload("case-1", "second version"), case_payload("case-2"), case_payload("case-3"))
    _upload(hub, case_payload("case-1", "version of somebody else"), client_id="client-2")
    _approve_submitted_cases(hub)

    cases = _bundle(hub, owner)

    assert [case["caseId"] for case in cases] == ["case-1", "case-2", "case-3"]
    assert cases[0]["caseData"]["messages"][0]["text"] == "second version"


def test_cases_of_expired_uploads_are_not_part_of_new_bundles(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    expired = _upload(hub, case_payload("case-1"))
    _upload(hub, case_payload("case-2"), client_id="client-2")
    hub.execute("UPDATE uploads SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (expired["upload_id"],))
    _approve_submitted_cases(hub)
    _run_retention_cleanup(hub.settings)

    assert _bundled_cases(hub, owner) == ["case-2"]


def _supervised_case(case_id: str, label: str) -> dict:
    """A case as the mod writes it: target and hints follow from the verdict."""
    case = case_payload(case_id, label=label)
    weight = {"risk": 2, "safe": -2}[label]
    case["supervision"] = {
        "contextStage": {"targetLabel": label, "signalMessageIndices": [0], "targetSignalTagIds": ["middleman-claim"]},
        "fixedStageCalibrations": [
            {
                "mappingId": "stage.rule:rule.link",
                "action": "increase" if weight > 0 else "decrease",
                "strength": "strong",
                "weightDeltaHint": weight,
                "becauseMessageIndices": [0],
            }
        ],
    }
    return case


def test_a_corrected_label_reaches_the_bundle_without_contradictions(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    corrected, confirmed = _supervised_case("case-1", "risk"), _supervised_case("case-2", "risk")
    _upload(hub, corrected, confirmed)
    _review(hub, "case-1", status="approved", label="safe")
    _review(hub, "case-2", status="approved", label="risk")

    bundled = _bundle(hub, owner)

    corrected["caseData"]["label"] = "safe"
    corrected["supervision"]["contextStage"]["targetLabel"] = "safe"
    corrected["supervision"]["fixedStageCalibrations"] = []
    assert bundled == [corrected, confirmed]
    # The upload itself stays as it was sent.
    assert '"label":"risk"' in _case(hub, "case-1")["payload_json"]


def test_a_label_corrected_and_put_back_changes_nothing_in_the_bundle(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    case = _supervised_case("case-1", "risk")
    _upload(hub, case)
    for label in ("safe", "risk"):
        _update_training_case_label(hub.settings.database_path, int(_case(hub, "case-1")["id"]), label=label)
    _review(hub, "case-1", status="approved")

    assert _bundle(hub, owner) == [case]


@pytest.mark.parametrize("change", [{"supervision": "text"}, {"supervision": {"contextStage": 1}}, {"caseData": {}}])
def test_a_label_can_be_corrected_on_incomplete_cases(hub: Hub, change: dict) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, {**case_payload("case-1", label="risk"), **change})
    _review(hub, "case-1", status="approved", label="safe")

    assert [case["caseData"]["label"] for case in _bundle(hub, owner)] == ["safe"]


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


def _as_listed(hub: Hub, *case_ids: str) -> dict[int, str]:
    """What the list of cases knows about these cases right now."""
    return {int(case["id"]): case["updated_at"] for case in (_case(hub, case_id) for case_id in case_ids)}


def test_several_cases_can_be_approved_at_once(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, *[case_payload(f"case-{index}") for index in range(4)])
    listed = _as_listed(hub, "case-0", "case-2")

    assert _approve_training_cases(hub.settings.database_path, listed) == (list(listed), 0)

    assert _bundled_cases(hub, owner) == ["case-0", "case-2"]
    assert _case(hub, "case-1")["status"] == "submitted"
    assert _case(hub, "case-0")["updated_at"] > listed[int(_case(hub, "case-0")["id"])]


def test_a_case_that_was_updated_after_it_was_listed_is_not_approved(hub: Hub) -> None:
    _upload(hub, case_payload("case-1"), case_payload("case-2"))
    listed = _as_listed(hub, "case-1", "case-2")
    _upload(hub, case_payload("case-1", "a chat that no admin has seen"))

    assert _approve_training_cases(hub.settings.database_path, listed) == ([int(_case(hub, "case-2")["id"])], 1)

    assert _case(hub, "case-1")["status"] == "submitted"


def test_cases_that_were_only_sent_again_are_approved(hub: Hub) -> None:
    _upload(hub, case_payload("case-1"), case_payload("case-2"))
    listed = _as_listed(hub, "case-1", "case-2")
    _upload(hub, case_payload("case-1"), case_payload("case-2"), case_payload("case-3"))

    assert _approve_training_cases(hub.settings.database_path, listed) == (list(listed), 0)


@pytest.mark.parametrize(("newer", "expected"), [("same chat", "approved"), ("another chat", "submitted")])
def test_deleting_an_upload_only_stops_the_approval_if_the_chat_changes(hub: Hub, newer: str, expected: str) -> None:
    alice = hub.add_user("alice")
    _upload(hub, case_payload("case-1", "same chat"), user_id=alice)
    upload = _upload(hub, case_payload("case-1", newer), case_payload("case-2"), user_id=alice)
    listed = _as_listed(hub, "case-1")

    _delete_user_upload(hub.settings, alice, int(upload["upload_id"]))
    _approve_training_cases(hub.settings.database_path, listed)

    assert _case(hub, "case-1")["status"] == expected


def test_cases_that_no_longer_wait_are_not_approved_together_with_others(hub: Hub) -> None:
    names = ("waiting", "approved", "rejected", "emptied", "deleted")
    _upload(hub, *[case_payload(name) for name in names])
    listed = _as_listed(hub, *names)
    _review(hub, "emptied", status="rejected")
    _delete_rejected_training_case_content(hub.settings.database_path)
    _review(hub, "approved", status="approved")
    _review(hub, "rejected", status="rejected")
    _delete_training_case(hub.settings.database_path, int(_case(hub, "deleted")["id"]))
    others = "SELECT * FROM training_cases WHERE case_id <> 'waiting' ORDER BY id"
    before = hub.rows(others)

    approved, left_out = _approve_training_cases(hub.settings.database_path, listed)

    assert approved == [int(_case(hub, "waiting")["id"])]
    assert left_out == 3
    assert _approve_training_cases(hub.settings.database_path, _as_listed(hub, "rejected", "emptied")) == ([], 2)
    assert hub.rows(others) == before
    # Sending the same form twice is no reason to look at the cases again.
    assert _approve_training_cases(hub.settings.database_path, _as_listed(hub, "waiting", "approved")) == ([], 0)


def test_a_chat_that_changes_while_cases_are_approved_is_not_approved(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    _upload(hub, case_payload("case-1", "seen"), case_payload("case-2"))
    listed = _as_listed(hub, "case-1", "case-2")
    in_between = threading.Thread(target=lambda: _upload(hub, case_payload("case-1", "not seen")))
    original = admin_ops._now_utc_iso

    def _then_upload() -> str:
        if not in_between.ident:
            in_between.start()
            in_between.join(timeout=0.5)  # The upload has to wait until the checked cases are approved.
        return original()

    monkeypatch.setattr(admin_ops, "_now_utc_iso", _then_upload)
    _approve_training_cases(hub.settings.database_path, listed)
    in_between.join()

    assert (_case(hub, "case-1")["status"], _case(hub, "case-2")["status"]) == ("submitted", "approved")


def _chat(case_id: str, *texts: str, **indices: list[int]) -> dict:
    case = case_payload(case_id)
    case["caseData"]["messages"] = [{"index": index, "text": text} for index, text in enumerate(texts)]
    case["supervision"] = {"contextStage": {f"{role}MessageIndices": listed for role, listed in indices.items()}}
    return case


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ({"signal": [2, 3], "context": [0, 1]}, {"texts": ["add me on discord", "hurry"], "more": 3}),
        ({"context": [1], "excluded": [0]}, {"texts": ["free coins"], "more": 4}),
        ({"excluded": [0]}, {"texts": ["free coins", "add me on discord", "hurry"], "more": 2}),
        ({}, {"texts": ["hello", "free coins", "add me on discord"], "more": 2}),
        ({"excluded": [0, 1, 2, 3, 4]}, None),
    ],
)
def test_the_list_shows_the_messages_that_decide_about_a_waiting_case(hub: Hub, roles: dict, expected: dict) -> None:
    _upload(hub, _chat("case-1", "hello", "free coins", "add me on discord", "hurry", "bye", **roles))

    ((case,), _) = _admin_cases(hub.settings.database_path)

    assert case["chat"] == expected


def test_the_list_cuts_long_messages(hub: Hub) -> None:
    _upload(hub, _chat("case-1", "a" * 300), _chat("case-2", "b" * 200))

    chats = {case["case_id"]: case["chat"]["texts"] for case in _admin_cases(hub.settings.database_path)[0]}

    assert chats == {"case-1": ["a" * 199 + "…"], "case-2": ["b" * 200]}


@pytest.mark.parametrize(
    "stored",
    [
        "not json",
        "[]",
        "{}",
        '{"caseData": 1, "supervision": []}',
        '{"caseData": {"messages": 5}}',
        '{"caseData": {"messages": [{"text": "  "}, null, ""]}}',
        "[" * 20_000,
        json.dumps(_chat("case-1", "hello", "x" * 50_000)),
        json.dumps(_chat("case-1", *["hello"] * 201)),
    ],
    ids=["broken", "list", "empty", "wrong types", "a number", "no text", "too deep", "too long", "too many messages"],
)
def test_the_list_opens_although_a_chat_cannot_be_shown(hub: Hub, stored: str) -> None:
    _upload(hub, case_payload("case-1"), case_payload("case-2"))
    hub.execute("UPDATE training_cases SET payload_json = ? WHERE case_id = 'case-1'", (stored,))

    cases, _ = _admin_cases(hub.settings.database_path)

    assert {case["case_id"]: case["chat"] is not None for case in cases} == {"case-1": False, "case-2": True}
    # The list sends the admin to the page of the case instead.
    assert _admin_case_detail(hub.settings.database_path, int(_case(hub, "case-1")["id"])) is not None


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_the_list_does_not_load_the_chat_of_reviewed_cases(hub: Hub, status: str) -> None:
    _upload(hub, case_payload("case-1"))
    _review(hub, "case-1", status=status)

    ((case,), _) = _admin_cases(hub.settings.database_path)

    assert case["chat"] is None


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
    stored = json.dumps(payload)[:-1] + ', "supervision": {"contextStage": {"signalMessageIndices": [1e999, 2147483648, 3]}}}'
    hub.execute("UPDATE training_cases SET payload_json = ?", (stored,))

    detail = _admin_case_detail(hub.settings.database_path, int(_case(hub, "case-1")["id"]))

    assert detail is not None
    assert detail["context_stage"]["signal_message_indices"] == [3]


@pytest.mark.parametrize("search", ["Händler", "händler", "GRÜSSE vom", "100% legit", "a_b"])
def test_case_search_finds_the_text_as_written(hub: Hub, search: str) -> None:
    _upload(hub, case_payload("case-1", "GRÜSSE vom Händler, 100% legit a_b"), case_payload("case-2", "nothing here 100 axb"))

    cases, _ = _admin_cases(hub.settings.database_path, search)
    assert [case["case_id"] for case in cases] == ["case-1"]


def test_case_search_treats_wildcards_as_text(hub: Hub) -> None:
    _upload(hub, case_payload("case-1", "plain text"))

    assert _admin_cases(hub.settings.database_path, "%") == ([], 0)
    assert _admin_cases(hub.settings.database_path, "p_ain") == ([], 0)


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
    ("pattern", "text"),
    [
        (r"\d{4}", "call 0151234"),
        (r"[A-Z]{2}", "ABC"),
        (r"(?i)DISCORD", "join discord"),
        (r"(?#invites)(?i)DISCORD", "join discord"),
        ("(?x) # invites\n (?i) DISCORD", "join discord"),
        (r" (?#a\)(?i)gg|discord", "discord"),
        ("#[\n(?i)]x", "join #ix"),
        (r"a|bc", "xbc"),
        (r"(?x) \d+  # a number", "code 12"),
        (r"foo$", "a foo"),
    ],
)
def test_regex_rules_match_at_the_very_end(pattern: str, text: str) -> None:
    assert count_regex_matches(text, re.compile(pattern), "ends_with") == 1
    assert count_regex_matches(text + " .", re.compile(pattern), "ends_with") == 0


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


@pytest.mark.parametrize("field", ["messages", "caseSignalTagIds"])
def test_the_size_limit_counts_what_is_stored(hub: Hub, field: str) -> None:
    """Characters outside ASCII are stored as escapes, which take up to twelve times the space."""
    case = case_payload("case-1")
    case["caseData"][field] = ["\U0001f600" * 90_000]
    client = TestClient(hub.create_app())

    response = anonymous_upload(client, "client-1", json.dumps(case, ensure_ascii=False).encode("utf-8"))

    assert response.status_code == 400
    assert "longer than 1000000 characters" in response.json()["detail"]
    case["caseData"][field] = ["\U0001f600" * 80_000]
    assert anonymous_upload(client, "client-1", json.dumps(case, ensure_ascii=False).encode("utf-8")).status_code == 201
