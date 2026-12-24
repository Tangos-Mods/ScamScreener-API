from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.training_hub.core import upload_workflow
from app.training_hub.core.admin_ops import _delete_rejected_training_case_content
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.upload_workflow import _accept_training_upload
from app.training_hub.infra import db as sqlite3
from training_hub_support import Hub, anonymous_upload, case_payload, csrf_token, encode_cases, hub  # noqa: F401


def _client(hub: Hub) -> TestClient:
    return TestClient(hub.create_app(), raise_server_exceptions=False)


def _accept(hub: Hub, client_id: str, payload: bytes) -> dict:
    return _accept_training_upload(
        hub.settings,
        client_id=client_id,
        payload=payload,
        original_name="training-cases-v2.jsonl",
        source_ip="203.0.113.7",
        user_agent="ScamScreener/2.3.0+1.21.5",
    )


@pytest.mark.parametrize(
    ("line", "detail"),
    [
        (b"[" * 200_000, "Invalid JSON on line 1"),
        (b'{"format":"training_case_v2","schemaVersion":2,"caseId":"a","x":' + b"[" * 100_000 + b"]" * 100_000 + b"}", "Invalid JSON on line 1"),
        (b'{"format":"training_case_v2","schemaVersion":Infinity,"caseId":"a"}', "Invalid JSON on line 1"),
        (b'{"format":"training_case_v2","schemaVersion":1e999,"caseId":"a"}', "Invalid JSON on line 1"),
        (b'{"format":"training_case_v2","schemaVersion":2,"caseId":"a","score":NaN}', "Invalid JSON on line 1"),
        (b'{"format":"training_case_v2","schemaVersion":' + b"9" * 5000 + b',"caseId":"a"}', "Invalid JSON on line 1"),
        (b'{"format":"training_case_v2","schemaVersion":2,"caseId":"\\ud800"}', "caseId"),
        (b'{"format":"training_case_v2","schemaVersion":2,"caseId":"' + b"c" * 129 + b'"}', "caseId"),
        (b'{"format":"training_case_v2","schemaVersion":2,"caseId":null}', "missing caseId"),
        (b'{"format":"training_case_v2","schemaVersion":2,"caseId":["a"]}', "missing caseId"),
    ],
    ids=["unclosed-nesting", "deep-nesting", "infinity", "float-overflow", "nan", "huge-int", "surrogate", "long-case-id", "null-case-id", "list-case-id"],
)
def test_malformed_uploads_are_rejected_without_leaving_rows(hub: Hub, line: bytes, detail: str) -> None:
    response = anonymous_upload(_client(hub), "client-1", line)

    assert response.status_code == 400
    assert detail in response.json()["detail"]
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 0
    assert hub.scalar("SELECT COUNT(*) FROM client_identities") == 0
    assert list(hub.settings.uploads_dir.iterdir()) == []


@pytest.mark.parametrize("with_rule", [False, True], ids=["no-rules", "scrub-rule"])
def test_nesting_is_limited(hub: Hub, with_rule: bool) -> None:
    owner = hub.add_user("owner", admin=True)
    if with_rule:
        _create_content_scrub_rule(
            hub.settings.database_path, actor_user_id=owner, pattern_text="secret", match_mode="contains", use_regex=False
        )
    client = _client(hub)
    case = b'{"format":"training_case_v2","schemaVersion":2,"caseId":"a","x":'

    for depth in (100, 1_000, 9_994):
        response = anonymous_upload(client, "client-1", case + b"[" * depth + b"]" * depth + b"}")
        assert (response.status_code, response.json()["detail"]) == (400, "Invalid JSON on line 1: Nesting is too deep")
    assert anonymous_upload(client, "client-1", case + b"[" * 99 + b"]" * 99 + b"}").status_code == 201
    assert anonymous_upload(client, "client-1", case + b"[" + b"[]," * 5_000 + b"[]]}").status_code == 201


def test_only_newlines_separate_cases(hub: Hub) -> None:
    text = "next\u0085line \u2028 paragraph \u2029 tab"
    first = json.dumps(case_payload("case-1", text), ensure_ascii=False).encode()
    second = json.dumps(case_payload("case-2")).encode()

    response = anonymous_upload(_client(hub), "client-1", first + b"\r\n\n" + second + b"\n")

    assert response.status_code == 201
    assert response.json()["insertedCases"] == 2
    stored = json.loads(hub.scalar("SELECT payload_json FROM training_cases WHERE case_id = 'case-1'"))
    assert stored["caseData"]["messages"][0]["text"] == text


def test_oversized_index_values_do_not_block_an_upload(hub: Hub) -> None:
    case = case_payload("case-1", label="l" * 500, outcome="o" * 500)
    case["caseData"]["caseSignalTagIds"] = ["\ud800-tag"]
    case["caseData"]["messages"][0]["text"] = "lone \ud800 surrogate"
    payload = encode_cases(case)

    response = anonymous_upload(_client(hub), "client-1", payload, **{"X-ScamScreener-Filename": "f" * 400 + ".jsonl"})

    assert response.status_code == 201
    row = hub.rows("SELECT label, outcome, payload_json FROM training_cases")[0]
    assert row["label"] == "l" * 128
    assert row["outcome"] == "o" * 64
    assert json.loads(row["payload_json"]) == case
    file_name = str(hub.scalar("SELECT original_file_name FROM uploads"))
    assert len(file_name) == 255
    assert file_name.endswith(".jsonl")


def test_surrogates_in_label_and_outcome_do_not_block_an_upload(hub: Hub) -> None:
    response = anonymous_upload(
        _client(hub), "client-1", encode_cases(case_payload("case-1", label="ri\ud800sk", outcome="re\udfffview"))
    )

    assert response.status_code == 201
    assert hub.rows("SELECT label, outcome FROM training_cases") == [{"label": "ri?sk", "outcome": "re?view"}]


def test_repeated_case_id_in_one_file_keeps_the_last_version(hub: Hub) -> None:
    payload = encode_cases(case_payload("case-1", "old"), case_payload("case-2"), case_payload("case-1", "new"))

    response = anonymous_upload(_client(hub), "client-1", payload)

    assert response.status_code == 201
    assert response.json()["insertedCases"] == 2
    assert response.json()["updatedCases"] == 0
    stored = json.loads(hub.scalar("SELECT payload_json FROM training_cases WHERE case_id = 'case-1'"))
    assert stored["caseData"]["messages"][0]["text"] == "new"
    assert hub.scalar("SELECT COUNT(*) FROM upload_cases") == 2


def test_case_ids_that_only_differ_in_case_do_not_fail(hub: Hub) -> None:
    client = _client(hub)

    first = anonymous_upload(client, "client-1", encode_cases(case_payload("case-A"), case_payload("CASE-a")))
    second = anonymous_upload(client, "client-1", encode_cases(case_payload("Case-A", "again"), case_payload("case-b")))

    assert first.status_code == 201
    assert second.status_code == 201


def test_failed_ingest_leaves_no_upload_behind(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*args: object, **kwargs: object) -> tuple[int, int, int]:
        raise RuntimeError("ingest failed")

    client = _client(hub)
    payload = encode_cases(case_payload("case-1"))
    with monkeypatch.context() as patched:
        patched.setattr(upload_workflow, "_ingest_cases_from_upload", _fail)
        assert anonymous_upload(client, "client-1", payload).status_code == 500
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 0
    # Files without an upload would count towards no quota.
    assert list(hub.settings.uploads_dir.iterdir()) == []

    retry = anonymous_upload(client, "client-1", payload)

    assert retry.status_code == 201
    assert retry.json()["insertedCases"] == 1


def test_same_new_client_uploading_twice_at_once_gets_one_upload(hub: Hub) -> None:
    payload = encode_cases(*(case_payload(f"case-{index}") for index in range(40)))
    barrier = threading.Barrier(6)

    def _upload() -> str:
        barrier.wait()
        return str(_accept(hub, "client-1", payload)["status"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = sorted(future.result() for future in [pool.submit(_upload) for _ in range(6)])

    assert statuses == ["accepted"] + ["duplicate"] * 5
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 1
    assert hub.scalar("SELECT COUNT(*) FROM client_identities") == 1
    assert hub.scalar("SELECT COUNT(*) FROM training_cases") == 40


def test_upload_succeeds_while_the_same_content_of_somebody_else_is_deleted(hub: Hub) -> None:
    payload = encode_cases(case_payload("case-1"))
    first = _accept(hub, "client-1", payload)
    with ThreadPoolExecutor(max_workers=1) as pool, sqlite3.connect(hub.settings.database_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM upload_cases")
        connection.execute("DELETE FROM training_cases")
        connection.execute("DELETE FROM uploads")
        second = pool.submit(_accept, hub, "client-2", payload)
        time.sleep(0.5)
        connection.commit()
        result = second.result()

    assert (result["status"], result["inserted_cases"]) == ("accepted", 1)
    assert hub.rows("SELECT id, duplicate_of_upload_id FROM uploads WHERE id <> ?", (first["upload_id"],)) == [
        {"id": result["upload_id"], "duplicate_of_upload_id": None}
    ]


def test_different_clients_with_the_same_cases_at_once_all_succeed(hub: Hub) -> None:
    cases = [case_payload(f"case-{index}") for index in range(40)]
    barrier = threading.Barrier(6)

    def _upload(number: int) -> str:
        ordered = cases if number % 2 else list(reversed(cases))
        payload = encode_cases(*ordered, case_payload(f"own-{number}"))
        barrier.wait()
        return str(_accept(hub, f"client-{number}", payload)["status"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = [future.result() for future in [pool.submit(_upload, number) for number in range(6)]]

    assert statuses == ["accepted"] * 6
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 6
    assert hub.scalar("SELECT COUNT(*) FROM training_cases") == 46
    assert hub.scalar("SELECT COUNT(*) FROM upload_cases") == 6 * 41


def test_parallel_uploads_cannot_exceed_the_daily_quota(hub: Hub) -> None:
    limited = hub.with_settings(max_uploads_per_day_per_user=3)
    _accept(limited, "client-1", encode_cases(case_payload("first")))
    barrier = threading.Barrier(6)

    def _upload(number: int) -> str:
        payload = encode_cases(case_payload(f"case-{number}"))
        barrier.wait()
        return str(_accept(limited, "client-1", payload)["status"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = [future.result() for future in [pool.submit(_upload, number) for number in range(6)]]

    assert sorted(statuses) == ["accepted"] * 2 + ["quota-exceeded"] * 4
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 3


def test_uploads_in_the_first_second_of_the_day_count_towards_the_quota(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    limited = hub.with_settings(max_uploads_per_day_per_user=1)
    _accept(limited, "client-1", encode_cases(case_payload("case-1")))
    today = str(hub.scalar("SELECT created_at FROM uploads"))[:10]
    hub.execute("UPDATE uploads SET created_at = ?", (f"{today}T00:00:00.250000Z",))

    result = _accept(limited, "client-1", encode_cases(case_payload("case-2")))

    assert result["status"] == "quota-exceeded"


def test_quota_response_leaves_no_new_client_identity(hub: Hub) -> None:
    limited = hub.with_settings(max_uploads_per_day_per_ip=0)

    result = _accept(limited, "client-1", encode_cases(case_payload("case-1")))

    assert result["status"] == "quota-exceeded"
    assert hub.scalar("SELECT COUNT(*) FROM client_identities") == 0


def test_reupload_does_not_restore_deleted_rejected_cases(hub: Hub) -> None:
    client = _client(hub)
    cases = [case_payload("case-1"), case_payload("case-2")]
    anonymous_upload(client, "client-1", encode_cases(*cases))
    hub.execute("UPDATE training_cases SET status = 'rejected' WHERE case_id = 'case-1'")
    assert _delete_rejected_training_case_content(hub.settings.database_path)["deleted_cases"] == 1

    response = anonymous_upload(client, "client-1", encode_cases(*cases, case_payload("case-3")))

    assert response.status_code == 201
    assert (response.json()["insertedCases"], response.json()["updatedCases"]) == (1, 1)
    assert hub.scalar("SELECT payload_json FROM training_cases WHERE case_id = 'case-1'") == "{}"
    assert hub.scalar("SELECT COUNT(*) FROM upload_cases WHERE case_id = 'case-1'") == 0


def test_stored_file_is_repaired_when_it_was_truncated(hub: Hub) -> None:
    payload = encode_cases(case_payload("case-1"))
    _accept(hub, "client-1", payload)
    stored_path = Path(str(hub.scalar("SELECT stored_path FROM uploads")))
    stored_path.write_bytes(payload[:10])

    _accept(hub, "client-2", payload)

    assert stored_path.read_bytes() == payload
    assert [path.name for path in hub.settings.uploads_dir.iterdir()] == [stored_path.name]


def test_authenticated_client_can_log_out_through_the_api(hub: Hub) -> None:
    client = _client(hub)
    user_id = hub.add_user("alice")
    token = hub.login(client, user_id)
    client.cookies.clear()

    response = client.post("/api/v1/client/auth/logout", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert hub.scalar("SELECT COUNT(*) FROM sessions WHERE revoked_at IS NULL") == 0
    assert hub.scalar("SELECT COUNT(*) FROM audit_logs WHERE action = 'auth.api.logout'") == 1


def test_web_upload_form_rejects_malformed_files_without_a_server_error(hub: Hub) -> None:
    client = _client(hub)
    hub.login(client, hub.add_user("alice"))

    response = client.post(
        "/dashboard/upload",
        data={"csrf_token": csrf_token(client)},
        files={"training_file": ("cases.jsonl", b"[" * 200_000, "application/x-ndjson")},
    )

    assert response.status_code == 400
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 0


def test_upload_of_an_account_deleted_in_the_meantime_is_refused(hub: Hub) -> None:
    with pytest.raises(HTTPException) as caught:
        _accept_training_upload(
            hub.settings,
            user_id=4711,
            payload=encode_cases(case_payload("case-1")),
            original_name="cases.jsonl",
            source_ip="203.0.113.7",
            user_agent="agent",
        )

    assert caught.value.status_code == 401
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 0
