"""Download of the account data: confirmation, contents of the archive and size limit."""

from __future__ import annotations

import io
import json
import random
import zipfile
from typing import Any

import pytest

from app.training_hub.core import data_exports
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.data_exports import _build_user_data_export_archive
from app.training_hub.core.upload_workflow import _accept_training_upload

from tests.training_hub_support import Hub, case_payload, encode_cases, hub  # noqa: F401


def upload(hub: Hub, user_id: int, *cases: dict[str, Any]) -> None:
    _accept_training_upload(
        hub.settings,
        payload=encode_cases(*cases),
        original_name="cases.jsonl",
        source_ip="192.0.2.1",
        user_agent="test",
        user_id=user_id,
    )


def read_archive(content: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    return json.loads(files.pop("account-data-export.json")), files


def test_export_contains_everything_about_the_account(hub: Hub) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    upload(hub, bob, case_payload("bobs-case", "nothing to see"))
    cases = [case_payload(f"case-{number}", f"text {number}") for number in range(data_exports._CASE_PAGE_SIZE + 5)]
    upload(hub, alice, *cases)
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=bob, pattern_text="secret", match_mode="contains", use_regex=False
    )
    upload(hub, alice, case_payload("clean", "fine"), case_payload("partly", "my secret one"))
    upload(hub, alice, case_payload("only", "my secret two"))

    document, files = read_archive(_build_user_data_export_archive(hub.settings, alice)[1])

    assert document["warnings"] == []
    assert document["account"].keys() == {"id", "createdAt", "username", "isAdmin"}
    assert document["externalIdentities"][0]["subject"] == "subject-alice"
    assert {(entry["sourceIp"], entry["userAgent"]) for entry in document["uploads"]} == {("192.0.2.1", "test")}
    created = [case["caseId"] for case in document["trainingCasesCreatedByAccount"]]
    assert sorted(created) == sorted([case["caseId"] for case in cases] + ["clean"])
    assert document["counts"]["createdCases"] == document["counts"]["sourcedCases"] == len(cases) + 1
    assert document["trainingCasesCreatedByAccount"][0]["payload"]["caseId"] == "clean"
    contents = b"".join(files.values())
    assert b"my secret one" in contents and b"my secret two" in contents
    assert b"nothing to see" not in contents


def test_export_does_not_show_from_where_an_admin_changed_the_account(hub: Hub) -> None:
    alice, boss = hub.add_user("alice"), hub.add_user("boss", admin=True)
    for actor, address in ((alice, "192.0.2.1"), (boss, "192.0.2.99")):
        hub.execute(
            """
            INSERT INTO audit_logs (created_at, actor_user_id, action, target_type, target_id, details, source_ip, user_agent)
            VALUES ('2026-01-01', ?, 'admin.user.granted', 'user', ?, '', ?, ?)
            """,
            (actor, alice, address, f"Browser of {address}"),
        )

    document, files = read_archive(_build_user_data_export_archive(hub.settings, alice)[1])

    assert document["auditLogsAsActor"][0]["sourceIp"] == "192.0.2.1"
    assert document["auditLogsTargetingAccount"][0]["action"] == "admin.user.granted"
    assert "192.0.2.99" not in str(document) + str(files)


def test_too_large_export_stops_early(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    site, user_id = hub.with_settings(data_export_max_archive_bytes=20_000), hub.add_user("alice")
    for number in range(6):
        noise = random.Random(number).randbytes(15_000).hex()
        upload(site, user_id, case_payload(f"case-{number}", noise))
    written = []
    original = zipfile.ZipFile.write
    monkeypatch.setattr(zipfile.ZipFile, "write", lambda self, *a, **k: written.append(a) or original(self, *a, **k))

    with pytest.raises(data_exports.DataExportError, match="larger than"):
        _build_user_data_export_archive(site.settings, user_id)
    assert len(written) < 6
