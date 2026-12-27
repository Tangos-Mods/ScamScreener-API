from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core import account_ops, recovery_retention
from app.training_hub.core.account_ops import _delete_user_account, _delete_user_upload, _purge_user_uploads
from app.training_hub.core.admin_ops import _delete_rejected_training_case_content
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.pipeline import _run_training_pipeline
from app.training_hub.core.recovery import _run_retention_cleanup
from app.training_hub.core.upload_workflow import _accept_training_upload
from app.training_hub.infra import db as sqlite3
from training_hub_support import Hub, case_payload, confirm_admin, csrf_token, encode_cases, hub  # noqa: F401

LONG_AGO = "2001-01-01T00:00:00Z"
NOW_ISH = "2099-01-01T00:00:00Z"


def _upload(
    hub: Hub,
    *cases: dict,
    user_id: int | None = None,
    client_id: str | None = None,
    user_agent: str = "ScamScreener/2.3.0+1.21.5",
) -> dict:
    return _accept_training_upload(
        hub.settings,
        user_id=user_id,
        client_id=client_id,
        payload=encode_cases(*cases),
        original_name="training-cases-v2.jsonl",
        source_ip="203.0.113.7",
        user_agent=user_agent,
    )


def _days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def _age_upload(hub: Hub, upload_id: int) -> None:
    hub.execute("UPDATE uploads SET created_at = ? WHERE id = ?", (LONG_AGO, upload_id))


def _stored_path(hub: Hub, upload_id: int) -> Path:
    return Path(str(hub.scalar("SELECT stored_path FROM uploads WHERE id = ?", (upload_id,))))


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def test_retention_removes_expired_uploads_and_keeps_shared_files(hub: Hub) -> None:
    shared = case_payload("shared")
    old = _upload(hub, shared, client_id="client-1")["upload_id"]
    newer = _upload(hub, shared, client_id="client-2")["upload_id"]
    newest = _upload(hub, shared, client_id="client-3")["upload_id"]
    only_old = _upload(hub, case_payload("only-old"), client_id="client-1")["upload_id"]
    shared_path, only_old_path = _stored_path(hub, old), _stored_path(hub, only_old)
    _age_upload(hub, old)
    _age_upload(hub, only_old)

    summary = _run_retention_cleanup(hub.settings)

    assert summary["uploads"] == 2
    assert hub.rows("SELECT id, duplicate_of_upload_id FROM uploads ORDER BY id") == [
        {"id": newer, "duplicate_of_upload_id": None},
        {"id": newest, "duplicate_of_upload_id": newer},
    ]
    assert hub.scalar("SELECT COUNT(*) FROM upload_cases") == 2
    assert shared_path.exists()
    assert not only_old_path.exists()
    # Cases outlive the file they arrived in. Only the reference to the deleted upload goes away.
    assert hub.scalar("SELECT COUNT(*) FROM training_cases") == 2
    assert hub.scalar("SELECT source_upload_id FROM training_cases WHERE case_id = 'only-old'") is None

    _age_upload(hub, newer)
    _age_upload(hub, newest)
    assert _run_retention_cleanup(hub.settings)["uploads"] == 2
    assert not shared_path.exists()


def test_retention_keeps_going_when_one_step_fails(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    upload_id = _upload(hub, case_payload("case-1"), client_id="client-1")["upload_id"]
    _age_upload(hub, upload_id)
    stored_path = _stored_path(hub, upload_id)
    hub.execute("UPDATE audit_logs SET created_at = ?", (LONG_AGO,))
    hub.execute(
        "INSERT INTO rate_limit_hits (bucket_key, bucket_start, count, updated_at) VALUES ('k', 1, 1, ?)", (LONG_AGO,)
    )

    def _fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database says no")

    with monkeypatch.context() as patched:
        patched.setattr(recovery_retention, "_delete_upload_rows", _fail)
        with pytest.raises(RuntimeError, match="uploads"):
            _run_retention_cleanup(hub.settings)

    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 1
    assert stored_path.exists()
    assert hub.scalar("SELECT COUNT(*) FROM audit_logs") == 0
    assert hub.scalar("SELECT COUNT(*) FROM rate_limit_hits") == 0

    assert _run_retention_cleanup(hub.settings)["uploads"] == 1


def test_retention_removes_finished_login_states_and_sessions(hub: Hub) -> None:
    user_id = hub.add_user("alice")
    for index, expires_at in enumerate((LONG_AGO, NOW_ISH)):
        hub.execute(
            """
            INSERT INTO external_auth_states (created_at, provider, state_sha256, code_verifier, nonce, redirect_path, expires_at)
            VALUES (?, 'github', ?, 'v', 'n', '/dashboard', ?)
            """,
            (LONG_AGO, str(index) * 64, expires_at),
        )
        hub.execute(
            "INSERT INTO sessions (created_at, user_id, token_sha256, expires_at) VALUES (?, ?, ?, ?)",
            (LONG_AGO, user_id, str(index) * 64, expires_at),
        )

    _run_retention_cleanup(hub.settings)

    assert hub.scalar("SELECT COUNT(*) FROM external_auth_states") == 1
    assert hub.scalar("SELECT COUNT(*) FROM sessions") == 1


def test_retention_forgets_addresses_after_a_week_and_keeps_the_rest(hub: Hub) -> None:
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=hub.add_user("owner", admin=True), pattern_text="secret", match_mode="contains", use_regex=False
    )
    tables = ("uploads", "upload_quarantine_files", "audit_logs")
    for index, age in enumerate((7.1, 6.9)):
        cases = case_payload(f"case-{index}", f"secret {index}"), case_payload(f"open-{index}")
        _upload(hub, *cases, client_id=f"client-{index}", user_agent="Firefox")
        hub.execute(
            "INSERT INTO audit_logs (created_at, action, details, source_ip, user_agent) VALUES (?, 'a', '', '203.0.113.7', 'Firefox')",
            (_days_ago(age),),
        )
        for table in tables:
            # Whatever was stored just now, the rows of the round before are at least a day old.
            hub.execute(f"UPDATE {table} SET created_at = ? WHERE created_at > ?", (_days_ago(age), _days_ago(1)))

    assert _run_retention_cleanup(hub.settings)["ip_addresses"] >= 3

    for table in tables:
        rows = hub.rows(f"SELECT * FROM {table} ORDER BY created_at")
        old = [row for row in rows if row["created_at"] < _days_ago(7)]
        assert old and len(old) < len(rows), table
        assert not any(row["source_ip"] or row.get("user_agent") for row in old), table
        assert rows[-1]["source_ip"] == "203.0.113.7" and rows[-1].get("user_agent", "none stored"), table
    assert _run_retention_cleanup(hub.settings)["ip_addresses"] == 0


@pytest.mark.parametrize(
    ("user_agent", "kept"),
    [
        ("ScamScreener/2.7.0+26.3", True),
        ("ScamScreener/28.0-beta.1+26.4-rc-1", True),
        ("ScamScreener/2.7.0+26.3 on my laptop", False),
        ("ScamScreener/alice+home", False),
        ("Mozilla/5.0 (X11; Linux x86_64)", False),
    ],
)
def test_retention_keeps_the_mod_version_of_an_upload(hub: Hub, user_agent: str, kept: bool) -> None:
    _upload(hub, case_payload("case-1"), client_id="client-1", user_agent=user_agent)
    hub.execute("UPDATE uploads SET created_at = ?", (_days_ago(8),))

    _run_retention_cleanup(hub.settings)

    assert hub.rows("SELECT source_ip, user_agent FROM uploads") == [
        {"source_ip": "", "user_agent": user_agent if kept else ""}
    ]


def test_retention_removes_training_bundles_and_interrupted_backup_folders(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("case-1"), client_id="client-1")
    hub.execute("UPDATE training_cases SET status = 'approved'")
    assert _run_training_pipeline(hub.settings, owner)["status"] != "failed"
    assert len(_names(hub.settings.bundles_dir)) == 1
    hub.execute("UPDATE training_runs SET created_at = ?", (LONG_AGO,))
    stale = hub.settings.backups_dir / "backup-build-stale"
    fresh = hub.settings.backups_dir / "backup-restore-fresh"
    unrelated = hub.settings.backups_dir / "keep-me"
    for directory in (stale, fresh, unrelated):
        directory.mkdir()
        (directory / "content").write_text("x")
    os.utime(stale, (1, 1))
    os.utime(unrelated, (1, 1))

    assert _run_retention_cleanup(hub.settings)["bundles"] == 1

    assert _names(hub.settings.bundles_dir) == []
    assert _names(hub.settings.backups_dir) == ["backup-restore-fresh", "keep-me"]


def test_quarantined_cases_are_deleted_with_their_uploads(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=owner, pattern_text="secret", match_mode="contains", use_regex=False
    )
    private = case_payload("private", "my secret")
    partly = _upload(hub, case_payload("case-1"), private, user_id=alice)
    fully = _upload(hub, private, user_id=bob)
    assert (partly["status"], fully["status"]) == ("accepted", "quarantined")
    assert len(_names(hub.settings.quarantine_dir)) == 1

    assert _delete_user_upload(hub.settings, alice, partly["upload_id"])["ok"] is True
    assert len(_names(hub.settings.quarantine_dir)) == 1

    assert _purge_user_uploads(hub.settings, bob)["deleted_uploads"] == 1
    assert _names(hub.settings.quarantine_dir) == []


def test_retention_removes_old_files_without_an_upload(hub: Hub) -> None:
    old = hub.settings.quarantine_dir / f"{'a' * 64}.jsonl"
    recent = hub.settings.quarantine_dir / f"{'b' * 64}.jsonl"
    orphaned_upload = hub.settings.uploads_dir / f"{'c' * 64}.jsonl"
    for path in (old, recent, orphaned_upload):
        path.write_bytes(encode_cases(case_payload("case-1")))
    os.utime(old, (1, 1))
    os.utime(orphaned_upload, (1, 1))

    _run_retention_cleanup(hub.settings)

    assert _names(hub.settings.quarantine_dir) == [recent.name]
    assert _names(hub.settings.uploads_dir) == []


def test_quarantine_bundle_keeps_one_case_per_line(hub: Hub) -> None:
    cases = [case_payload(f"case-{index}") for index in range(3)]
    for index, case in enumerate(cases):
        (hub.settings.quarantine_dir / f"{index}.jsonl").write_bytes(encode_cases(case))
    client = TestClient(hub.create_app())
    hub.login(client, hub.add_user("owner", admin=True))
    confirm_admin(hub.settings, client)

    response = client.get("/admin/quarantine/bundle")

    assert response.status_code == 200
    assert [json.loads(line) for line in response.text.splitlines()] == cases


def test_account_with_every_kind_of_reference_can_be_deleted(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    leaving = hub.add_user("leaving", admin=True)
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=leaving, pattern_text="secret", match_mode="contains", use_regex=False
    )
    hub.execute(
        "INSERT INTO access_policies (policy_key, policy_value, updated_at, updated_by_user_id) VALUES ('p', 'on', ?, ?)",
        (LONG_AGO, leaving),
    )
    client = TestClient(hub.create_app())
    hub.login(client, leaving)
    upload = _upload(hub, case_payload("case-1"), user_id=leaving)
    stored_path = _stored_path(hub, upload["upload_id"])
    _upload(hub, case_payload("linked"), client_id="client-1")
    hub.execute("UPDATE client_identities SET linked_user_id = ?", (leaving,))
    hub.execute("UPDATE training_cases SET status = 'approved'")
    assert _run_training_pipeline(hub.settings, leaving)["status"] != "failed"

    result = _delete_user_account(hub.settings, leaving)

    assert result["ok"] is True
    assert result["deleted_uploads"] == 2
    assert [row["id"] for row in hub.rows("SELECT id FROM users")] == [owner]
    assert [row["user_id"] for row in hub.rows("SELECT user_id FROM external_identities")] == [owner]
    # The rule protects everybody's data, so it stays and moves to another admin.
    assert hub.scalar("SELECT created_by_user_id FROM content_scrub_rules") == owner
    assert hub.rows("SELECT policy_value, updated_by_user_id FROM access_policies WHERE policy_key = 'p'") == [
        {"policy_value": "on", "updated_by_user_id": None}
    ]
    assert hub.scalar("SELECT COUNT(*) FROM training_cases") == 0
    assert not stored_path.exists()
    assert _names(hub.settings.bundles_dir) == []
    assert hub.scalar("SELECT COUNT(*) FROM client_identities") == 0

    # The mod knows nothing of the deletion. Its next upload starts anew, without an account.
    _upload(hub, case_payload("later"), client_id="client-1")
    assert hub.rows("SELECT normalized_client_id, linked_user_id FROM client_identities") == [
        {"normalized_client_id": "client-1", "linked_user_id": None}
    ]


def test_cases_others_sent_too_survive_the_deletion_of_an_account(hub: Hub) -> None:
    hub.add_user("owner", admin=True)
    leaving, bob = hub.add_user("leaving"), hub.add_user("bob")
    _upload(hub, case_payload("shared"), client_id="client-1")
    hub.execute("UPDATE client_identities SET linked_user_id = ?", (leaving,))
    _upload(hub, case_payload("shared"), user_id=bob)

    assert _delete_user_account(hub.settings, leaving)["ok"]

    assert hub.rows("SELECT case_id, created_by_client_identity_id FROM training_cases") == [
        {"case_id": "shared", "created_by_client_identity_id": None}
    ]


def test_two_admins_leaving_at_once_never_leave_the_hub_without_an_admin(hub: Hub) -> None:
    admins = [hub.add_user(f"admin-{index}", admin=True) for index in range(4)]
    barrier = threading.Barrier(len(admins))

    def _leave(user_id: int) -> bool:
        barrier.wait()
        return bool(_delete_user_account(hub.settings, user_id)["ok"])

    with ThreadPoolExecutor(max_workers=len(admins)) as pool:
        results = [future.result() for future in [pool.submit(_leave, user_id) for user_id in admins]]

    assert sorted(results) == [False, True, True, True]
    assert hub.scalar("SELECT COUNT(*) FROM users WHERE is_admin = 1") == 1


def test_deleting_an_upload_keeps_reviews_of_cases_others_submitted_too(hub: Hub) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    shared = case_payload("shared")
    _upload(hub, shared, user_id=alice)
    own = _upload(hub, shared, case_payload("only-bob"), user_id=bob)["upload_id"]
    hub.execute("UPDATE training_cases SET status = 'approved', label = 'safe' WHERE case_id = 'shared'")

    result = _delete_user_upload(hub.settings, bob, own)

    assert (result["deleted_cases"], result["rebuilt_cases"]) == (1, 1)
    assert hub.rows("SELECT case_id, status, label, created_by_user_id FROM training_cases") == [
        {"case_id": "shared", "status": "approved", "label": "safe", "created_by_user_id": alice}
    ]


def test_a_case_stays_when_the_upload_of_its_owner_has_only_expired(hub: Hub) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    _age_upload(hub, _upload(hub, case_payload("shared"), user_id=alice)["upload_id"])
    _run_retention_cleanup(hub.settings)
    own = _upload(hub, case_payload("shared"), case_payload("only-bob"), user_id=bob)["upload_id"]

    assert _delete_user_upload(hub.settings, bob, own)["deleted_cases"] == 1
    assert hub.rows("SELECT case_id, created_by_user_id FROM training_cases") == [
        {"case_id": "shared", "created_by_user_id": alice}
    ]

    assert _purge_user_uploads(hub.settings, alice)["deleted_cases"] == 1
    assert hub.rows("SELECT id FROM training_cases") == []


@pytest.mark.parametrize("text", ["changed by bob", "hello there"])
def test_deleting_an_upload_leaves_a_case_alone_that_got_nothing_from_it(hub: Hub, text: str) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    _age_upload(hub, _upload(hub, case_payload("shared"), user_id=alice)["upload_id"])
    hub.execute("UPDATE training_cases SET status = 'approved'")
    _run_retention_cleanup(hub.settings)
    first = _upload(hub, case_payload("shared", text), user_id=bob)["upload_id"]
    _upload(hub, case_payload("shared", text), case_payload("only-bob"), user_id=bob)
    before = hub.rows("SELECT * FROM training_cases WHERE case_id = 'shared'")

    _delete_user_upload(hub.settings, bob, first)

    assert hub.rows("SELECT * FROM training_cases WHERE case_id = 'shared'") == before


@pytest.mark.parametrize("action", ["upload", "purge", "account"])
def test_content_that_an_older_release_brought_back_is_deleted_with_its_owner(hub: Hub, action: str) -> None:
    hub.add_user("owner", admin=True)
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    upload = _upload(hub, case_payload("case-1", "private chat"), user_id=alice)["upload_id"]
    _upload(hub, case_payload("case-1", "private chat"), user_id=bob)
    # Deleting another upload with a rejected case used to restore its content, its owner and its status.
    hub.execute("UPDATE training_cases SET content_deleted_at = ?", (NOW_ISH,))

    if action == "account":
        assert _delete_user_account(hub.settings, alice)["ok"]
    elif action == "purge":
        assert _purge_user_uploads(hub.settings, alice)["ok"]
    else:
        assert _delete_user_upload(hub.settings, alice, int(upload))["ok"]

    case = hub.rows("SELECT * FROM training_cases")[0]
    assert (case["status"], case["payload_json"], case["source_upload_id"]) == ("rejected", "{}", None)
    assert case["created_by_user_id"] is None


@pytest.mark.parametrize("action", ["purge", "account", "retention"])
def test_the_same_file_can_arrive_while_the_first_copy_is_deleted(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    first = _upload(hub, case_payload("case-1"), user_id=alice)["upload_id"]
    _age_upload(hub, first)
    in_between = threading.Thread(target=lambda: _upload(hub, case_payload("case-1"), user_id=bob))
    original = account_ops._repoint_duplicate_upload_references

    def _then_upload(*args: object) -> None:
        original(*args)
        if in_between.ident is None:
            in_between.start()
            in_between.join(timeout=1)  # SQLite makes the upload wait until the deletion is finished.

    monkeypatch.setattr(account_ops, "_repoint_duplicate_upload_references", _then_upload)
    if action == "purge":
        assert _purge_user_uploads(hub.settings, alice)["deleted_uploads"] == 1
    elif action == "account":
        assert _delete_user_account(hub.settings, alice)["ok"] is True
    else:
        assert _run_retention_cleanup(hub.settings)["uploads"] == 1
    in_between.join()

    [upload] = hub.rows("SELECT user_id, duplicate_of_upload_id, stored_path FROM uploads")
    assert (upload["user_id"], upload["duplicate_of_upload_id"]) == (bob, None)
    assert Path(upload["stored_path"]).exists()
    assert len(hub.rows("SELECT id FROM training_cases")) == 1


def test_deleting_a_large_upload_updates_all_its_cases_in_batches(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    alice, bob, carol = (hub.add_user(name) for name in ("alice", "bob", "carol"))
    shared = [case_payload(f"shared-{number:03d}") for number in range(410)]
    changed = [case_payload(f"changed-{number:03d}", "first version") for number in range(5)]
    own = [case_payload(f"own-{number:03d}") for number in range(205)]
    from_alice = _upload(hub, *shared, *changed, *own, user_id=alice)
    from_bob = _upload(hub, *shared[:250], *[case_payload(case["caseId"], "other version") for case in changed], user_id=bob)
    from_carol = _upload(hub, *shared[250:], user_id=carol)
    hub.execute("UPDATE training_cases SET status = 'approved'")
    statements: list[str] = []
    original = sqlite3._ConnectionWrapper.execute
    monkeypatch.setattr(
        sqlite3._ConnectionWrapper, "execute", lambda self, sql, *args: statements.append(sql) or original(self, sql, *args)
    )

    assert _delete_user_upload(hub.settings, alice, from_alice["upload_id"])["ok"] is True

    monkeypatch.undo()
    assert len(statements) < 80
    rows = hub.rows("SELECT case_id, status, source_upload_id, created_by_user_id, payload_json FROM training_cases ORDER BY case_id")
    assert [row["case_id"] for row in rows] == sorted(case["caseId"] for case in shared + changed)
    for row in rows:
        origin = (from_carol["upload_id"], carol) if row["case_id"] >= "shared-250" else (from_bob["upload_id"], bob)
        assert (row["source_upload_id"], row["created_by_user_id"]) == origin
        is_changed = row["case_id"].startswith("changed-")
        assert row["status"] == ("submitted" if is_changed else "approved")
        assert ("other version" in row["payload_json"]) == is_changed


def test_deleted_rejected_content_does_not_return_when_uploads_are_deleted(hub: Hub) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    rejected = case_payload("rejected", "personal data")
    _upload(hub, rejected, user_id=alice)
    own = _upload(hub, rejected, case_payload("case-2"), user_id=bob)["upload_id"]
    hub.execute("UPDATE training_cases SET status = 'rejected' WHERE case_id = 'rejected'")
    assert _delete_rejected_training_case_content(hub.settings.database_path)["deleted_cases"] == 1

    assert _delete_user_upload(hub.settings, bob, own)["ok"] is True

    assert hub.rows("SELECT case_id, status, payload_json FROM training_cases") == [
        {"case_id": "rejected", "status": "rejected", "payload_json": "{}"}
    ]
    assert hub.scalar("SELECT COUNT(*) FROM upload_cases") == 0


def test_uploads_from_before_the_case_index_are_still_indexed_on_deletion(hub: Hub) -> None:
    alice, bob = hub.add_user("alice"), hub.add_user("bob")
    shared = case_payload("shared")
    _upload(hub, shared, user_id=alice)
    own = _upload(hub, shared, case_payload("only-bob"), user_id=bob)["upload_id"]
    hub.execute("DELETE FROM upload_cases")

    assert _delete_user_upload(hub.settings, bob, own)["ok"] is True

    assert [row["case_id"] for row in hub.rows("SELECT case_id FROM training_cases")] == ["shared"]


def test_large_numbers_of_rejected_cases_can_be_cleared(hub: Hub) -> None:
    _upload(hub, *(case_payload(f"case-{index}") for index in range(1200)), client_id="client-1")
    hub.execute("UPDATE training_cases SET status = 'rejected'")

    result = _delete_rejected_training_case_content(hub.settings.database_path)

    assert result["deleted_cases"] == 1200
    assert hub.scalar("SELECT COUNT(*) FROM upload_cases") == 0


def test_retention_route_reports_a_failed_step(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(hub.create_app(), raise_server_exceptions=False)
    hub.login(client, hub.add_user("owner", admin=True))
    form = {"csrf_token": csrf_token(client)}

    assert client.post("/admin/retention/run", data=form).status_code == 200
    assert hub.scalar("SELECT COUNT(*) FROM audit_logs WHERE action = 'retention.cleanup.completed'") == 1

    def _fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("table audit_logs is broken")

    monkeypatch.setattr(recovery_retention, "_delete_upload_rows", _fail)
    _age_upload(hub, _upload(hub, case_payload("case-1"), client_id="client-1")["upload_id"])

    response = client.post("/admin/retention/run", data=form)

    assert response.status_code == 500
    assert "is broken" not in response.text
    assert hub.scalar("SELECT COUNT(*) FROM audit_logs WHERE action = 'retention.cleanup.completed'") == 1


def test_training_bundles_built_in_the_same_second_are_separate_files(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    _upload(hub, case_payload("case-1"), client_id="client-1")
    hub.execute("UPDATE training_cases SET status = 'approved'")

    for _ in range(3):
        assert _run_training_pipeline(hub.settings, owner)["status"] == "prepared"

    assert len(_names(hub.settings.bundles_dir)) == 3
    assert hub.scalar("SELECT COUNT(DISTINCT bundle_path) FROM training_runs") == 3


def test_a_failed_training_run_leaves_no_bundle_behind(hub: Hub) -> None:
    owner = hub.add_user("owner", admin=True)
    upload_id = _upload(hub, case_payload("case-1"), client_id="client-1")["upload_id"]
    # An upload from before the case index whose file is gone.
    _stored_path(hub, upload_id).unlink()
    hub.execute("DELETE FROM upload_cases")
    hub.execute("UPDATE training_cases SET status = 'approved'")

    assert _run_training_pipeline(hub.settings, owner)["status"] == "failed"
    assert _names(hub.settings.bundles_dir) == []
