"""Account data exports: requests, contents of the archive, size limit and recovery from failures."""

from __future__ import annotations

import io
import json
import random
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core import data_exports
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.data_exports import _process_next_data_export_request, _queue_user_data_export_request
from app.training_hub.core.upload_workflow import _accept_training_upload

from tests.training_hub_support import Hub, case_payload, encode_cases, hub  # noqa: F401


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Collects the export emails instead of sending them."""
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(data_exports, "send_account_data_export_email", lambda _settings, **mail: sent.append(mail))
    return sent


def with_email(hub: Hub, **overrides: Any) -> Hub:
    return hub.with_settings(smtp_host="mail.invalid", smtp_from_email="hub@example.com", **overrides)


def upload(hub: Hub, user_id: int, *cases: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    options = {"original_name": "cases.jsonl", "source_ip": "192.0.2.1", "user_agent": "test", "user_id": user_id}
    result = _accept_training_upload(hub.settings, payload=encode_cases(*cases), **{**options, **overrides})
    return result


def request_export(hub: Hub, user_id: int) -> dict[str, Any]:
    return _queue_user_data_export_request(hub.settings, user_id, "192.0.2.1", "test")


def read_archive(mail: dict[str, Any]) -> tuple[dict[str, Any], dict[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(mail["archive_bytes"])) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    return json.loads(files.pop("account-data-export.json")), files


def test_simultaneous_requests_queue_one_export(hub: Hub) -> None:
    site, user_id = with_email(hub), hub.add_user("alice")
    barrier = threading.Barrier(4)

    def _request(_: int) -> bool:
        barrier.wait()
        return bool(request_export(site, user_id)["ok"])

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(_request, range(4))) == [False, False, False, True]
    assert hub.scalar("SELECT COUNT(*) FROM data_export_requests") == 1


def test_export_contains_everything_about_the_account(hub: Hub, outbox: list[dict[str, Any]]) -> None:
    site, alice, bob = with_email(hub), hub.add_user("alice"), hub.add_user("bob")
    upload(site, bob, case_payload("bobs-case", "nothing to see"))
    cases = [case_payload(f"case-{number}", f"text {number}") for number in range(data_exports._CASE_PAGE_SIZE + 5)]
    upload(site, alice, *cases)
    _create_content_scrub_rule(
        site.settings.database_path, actor_user_id=bob, pattern_text="secret", match_mode="contains", use_regex=False
    )
    upload(site, alice, case_payload("clean", "fine"), case_payload("partly", "my secret one"))
    upload(site, alice, case_payload("only", "my secret two"))

    assert request_export(site, alice)["ok"]
    assert _process_next_data_export_request(site.settings) is True

    document, files = read_archive(outbox[0])
    assert document["warnings"] == []
    assert document["externalIdentities"][0]["subject"] == "subject-alice"
    assert "adminMfaChallenges" not in document
    created = [case["caseId"] for case in document["trainingCasesCreatedByAccount"]]
    assert sorted(created) == sorted([case["caseId"] for case in cases] + ["clean"])
    assert document["counts"]["createdCases"] == document["counts"]["sourcedCases"] == len(cases) + 1
    assert document["trainingCasesCreatedByAccount"][0]["payload"]["caseId"] == "clean"
    contents = b"".join(files.values())
    assert b"my secret one" in contents and b"my secret two" in contents
    assert b"nothing to see" not in contents
    assert hub.scalar("SELECT status FROM data_export_requests") == "sent"


def test_too_large_export_stops_early(hub: Hub, outbox: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    site, user_id = with_email(hub, data_export_max_archive_bytes=20_000), hub.add_user("alice")
    for number in range(6):
        noise = random.Random(number).randbytes(15_000).hex()
        upload(site, user_id, case_payload(f"case-{number}", noise))
    written = []
    original = zipfile.ZipFile.write
    monkeypatch.setattr(zipfile.ZipFile, "write", lambda self, *a, **k: written.append(a) or original(self, *a, **k))

    request_export(site, user_id)
    assert _process_next_data_export_request(site.settings) is True
    assert outbox == []
    row = hub.rows("SELECT status, delivery_error FROM data_export_requests")[0]
    assert row == {
        "status": "failed",
        "delivery_error": "Account data export exceeds the configured email attachment limit.",
    }
    assert len(written) < 6


def test_sent_export_is_closed_after_a_short_outage(
    hub: Hub, outbox: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    site, user_id = with_email(hub), hub.add_user("alice")
    request_export(site, user_id)
    monkeypatch.setattr(data_exports, "_COMPLETION_RETRY_DELAYS_SECONDS", (0.0, 0.0, 0.0))
    original, failures = data_exports.sqlite3.run_in_transaction, [1, 2]

    def _run(*args: Any, **kwargs: Any) -> Any:
        if outbox and failures:
            failures.pop()
            raise ConnectionError("database is restarting")
        return original(*args, **kwargs)

    monkeypatch.setattr(data_exports.sqlite3, "run_in_transaction", _run)
    assert _process_next_data_export_request(site.settings) is True
    assert len(outbox) == 1
    assert hub.scalar("SELECT status FROM data_export_requests") == "sent"


def test_worker_continues_after_a_database_error(
    hub: Hub, outbox: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    site, user_id = with_email(hub), hub.add_user("alice")
    request_export(site, user_id)
    original, failures = data_exports._claim_next_data_export_request, [1, 2]

    def _claim(database_path: Any) -> Any:
        if failures:
            failures.pop()
            raise ConnectionError("database is restarting")
        return original(database_path)

    real_wait_for = asyncio.wait_for

    async def _short_wait(awaitable: Any, timeout: float) -> Any:
        return await real_wait_for(awaitable, min(timeout, 0.05))

    monkeypatch.setattr(data_exports, "_claim_next_data_export_request", _claim)
    monkeypatch.setattr("app.training_hub.main.asyncio.wait_for", _short_wait)
    with TestClient(site.create_app()):
        deadline = time.monotonic() + 10
        while hub.scalar("SELECT status FROM data_export_requests") != "sent" and time.monotonic() < deadline:
            time.sleep(0.02)
    assert len(outbox) == 1
    assert hub.scalar("SELECT status FROM data_export_requests") == "sent"
