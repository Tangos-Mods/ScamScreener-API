from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core import recovery_backup, stored_files
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.pipeline import _run_training_pipeline
from app.training_hub.core.recovery_backup import (
    BACKUP_ADDITIONAL_TABLE_COLUMNS,
    BACKUP_TABLE_COLUMNS,
    BACKUP_TABLE_ORDER,
    _create_backup_archive,
    _restore_backup_archive,
)
from app.training_hub.core.storage import _init_database
from app.training_hub.core.storage_migrations import _allow_repeated_client_uploads
from app.training_hub.core.upload_workflow import _accept_training_upload
from training_hub_support import Hub, case_payload, confirm_admin, csrf_token, encode_cases, hub  # noqa: F401

_RESTORED_TABLES = sorted(
    (set(BACKUP_TABLE_COLUMNS) | set(BACKUP_ADDITIONAL_TABLE_COLUMNS)) - set(recovery_backup._EXCLUDED_TABLES)
)


def _upload(hub: Hub, *cases: dict, client_id: str | None = None, user_id: int | None = None) -> int:
    result = _accept_training_upload(
        settings=hub.settings,
        payload=encode_cases(*cases),
        original_name="training-cases-v2.jsonl",
        source_ip="203.0.113.7",
        user_agent="ScamScreener/2.3.0+1.21.5",
        user_id=user_id,
        client_id=client_id,
    )
    return int(result["upload_id"])


def _fill(hub: Hub) -> int:
    owner = hub.add_user("owner", admin=True)
    alice = hub.add_user("alice")
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=owner, pattern_text="discord", match_mode="contains", use_regex=False
    )
    _upload(hub, case_payload("case-1"), client_id="client-1")
    _upload(hub, case_payload("case-1"), user_id=alice)
    _upload(hub, case_payload("case-2"), case_payload("case-3", "join my discord ü \u2028"), user_id=alice)
    _upload(hub, case_payload("case-4", "only discord"), client_id="client-1")
    hub.execute("UPDATE training_cases SET status = 'approved'")
    assert _run_training_pipeline(hub.settings, owner)["status"] == "prepared"
    return owner


def _snapshot(hub: Hub) -> dict:
    """Everything a restore brings back, so all rows without the IP addresses."""
    hub.execute("UPDATE uploads SET source_ip = ''")
    hub.execute("UPDATE upload_quarantine_files SET source_ip = ''")
    hub.execute("UPDATE audit_logs SET source_ip = '', user_agent = ''")
    tables = {
        table: sorted(json.dumps(row, sort_keys=True, default=str) for row in hub.rows(f"SELECT * FROM {table}"))
        for table in _RESTORED_TABLES
    }
    files = {
        path.relative_to(hub.settings.storage_dir).as_posix(): path.read_bytes()
        for directory in (hub.settings.uploads_dir, hub.settings.bundles_dir, hub.settings.quarantine_dir)
        for path in directory.iterdir()
    }
    return {"tables": tables, "files": files}


def _rewrite(archive_path: Path, target_path: Path, change: Callable[[dict[str, bytes]], None], secret_key: str) -> Path:
    """Change the files of a backup and sign the result again."""
    with tarfile.open(archive_path) as archive:
        files = {
            member.name.removeprefix("backup/"): archive.extractfile(member).read()  # type: ignore[union-attr]
            for member in archive
            if member.isfile()
        }
    manifest = json.loads(files.pop("manifest.json"))
    change(files)
    manifest.pop("signature_sha256")
    manifest["files"] = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    manifest["signature_sha256"] = recovery_backup._manifest_signature(manifest, secret_key)
    files["manifest.json"] = json.dumps(manifest).encode()
    with tarfile.open(target_path, "w:gz") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(f"backup/{name}")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return target_path


def _as_first_release(files: dict[str, bytes]) -> None:
    for name in [name for name in files if name.startswith("quarantine/")]:
        del files[name]
    del files["database_export_additional.json"]


def test_restore_brings_back_every_table_and_file(hub: Hub) -> None:
    owner = _fill(hub)
    before = _snapshot(hub)
    assert all(before["tables"][table] for table in ("external_identities", "content_scrub_rules", "upload_quarantine_files"))
    backup = _create_backup_archive(hub.settings)

    _upload(hub, case_payload("case-9"), client_id="client-9")
    hub.add_user("mallory", admin=True)
    hub.execute("DELETE FROM content_scrub_rules")
    hub.execute("UPDATE training_cases SET status = 'rejected'")
    for path in hub.settings.quarantine_dir.iterdir():
        path.unlink()
    result = _restore_backup_archive(hub.settings, Path(backup["backup_path"]))

    assert _snapshot(hub) == before
    assert result["row_counts"] == {table: len(before["tables"][table]) for table in _RESTORED_TABLES}
    assert [path.name for path in hub.settings.backups_dir.iterdir()] == [backup["backup_name"]]
    # The hub keeps working, and new rows get new IDs.
    _upload(hub, case_payload("case-10"), user_id=owner)


def test_restore_ends_sessions_and_login_attempts(hub: Hub) -> None:
    owner = _fill(hub)
    client = TestClient(hub.create_app())
    hub.login(client, owner)
    backup = _create_backup_archive(hub.settings)
    own_session = int(hub.scalar("SELECT id FROM sessions"))
    hub.login(TestClient(hub.create_app()), owner)

    _restore_backup_archive(hub.settings, Path(backup["backup_path"]), keep_session_id=own_session)

    assert [int(row["id"]) for row in hub.rows("SELECT id FROM sessions")] == [own_session]
    assert client.get("/admin", follow_redirects=False).status_code == 200


def test_backup_contains_no_login_secrets(hub: Hub) -> None:
    owner = _fill(hub)
    hub.login(TestClient(hub.create_app()), owner)
    backup = _create_backup_archive(hub.settings)

    with tarfile.open(backup["backup_path"]) as archive:
        export = json.load(archive.extractfile("backup/database_export.json"))  # type: ignore[arg-type]
    # Hubs of the first release expect all of their tables, and no others.
    assert sorted(export["tables"]) == sorted(BACKUP_TABLE_ORDER)
    assert export["tables"]["sessions"] == []
    assert export["tables"]["auth_flow_tokens"] == []


def test_backup_contains_no_addresses(hub: Hub) -> None:
    _fill(hub)
    hub.execute(
        "INSERT INTO audit_logs (created_at, action, details, source_ip, user_agent) VALUES ('2026', 'a', '', '203.0.113.7', 'Firefox')"
    )
    hub.execute("UPDATE uploads SET user_agent = 'Firefox' WHERE client_identity_id IS NULL")
    assert hub.scalar("SELECT COUNT(*) FROM uploads WHERE source_ip = '203.0.113.7' AND user_agent = 'Firefox'")

    with tarfile.open(_create_backup_archive(hub.settings)["backup_path"]) as archive:
        contents = b"".join(archive.extractfile(member).read() for member in archive if member.isfile())  # type: ignore[union-attr]

    assert b"203.0.113.7" not in contents
    assert b"Firefox" not in contents


def test_restore_of_an_older_backup_leaves_out_what_is_no_longer_stored(hub: Hub, tmp_path: Path) -> None:
    owner = _fill(hub)
    hub.execute("UPDATE uploads SET user_agent = '' WHERE client_identity_id IS NULL")
    hub.execute(
        "INSERT INTO audit_logs (created_at, action, details) VALUES ('2026', 'security.alert.raised', 'signal=x;count=10')"
    )

    def _as_before(files: dict[str, bytes]) -> None:
        export = json.loads(files["database_export.json"])
        for user in export["tables"]["users"]:
            user.update(email=f"{user['username']}@example.com", password_hash="secret", last_login_at="2026-01-01")
        for table in ("uploads", "audit_logs"):
            for row in export["tables"][table]:
                row.update(source_ip="192.0.2.99", user_agent=row["user_agent"] or "Secret Browser")
        for row in export["tables"]["audit_logs"]:
            row["details"] = row["details"].replace("signal=x;", "signal=x;ip=192.0.2.99;")
        files["database_export.json"] = json.dumps(export, separators=(",", ":")).encode()
        additional = json.loads(files["database_export_additional.json"])
        additional["tables"]["user_passkeys"] = [{"id": 1, "user_id": owner, "public_key": "x"}]
        additional["tables"]["external_identities"][0]["email"] = "owner@example.com"
        files["database_export_additional.json"] = json.dumps(additional, separators=(",", ":")).encode()

    archive_path = Path(_create_backup_archive(hub.settings)["backup_path"])
    before = _snapshot(hub)
    old_backup = _rewrite(archive_path, tmp_path / "older.tar.gz", _as_before, hub.settings.secret_key)

    _restore_backup_archive(hub.settings, old_backup)

    for table in _RESTORED_TABLES:
        assert not re.search("example.com|secret|192.0.2.99", str(hub.rows(f"SELECT * FROM {table}")), re.I), table
    assert _snapshot(hub) == before


def test_backup_of_the_first_release_can_be_restored(hub: Hub, tmp_path: Path) -> None:
    owner = _fill(hub)
    before = _snapshot(hub)
    backup = _create_backup_archive(hub.settings)
    old_backup = _rewrite(
        Path(backup["backup_path"]), tmp_path / "old.tar.gz", _as_first_release, hub.settings.secret_key
    )
    late_user = hub.add_user("late")
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=late_user, pattern_text="late", match_mode="contains", use_regex=False
    )

    _restore_backup_archive(hub.settings, old_backup)

    after = _snapshot(hub)
    late_rule = hub.rows("SELECT * FROM content_scrub_rules WHERE pattern_text = 'late'")[0]
    assert int(late_rule["created_by_user_id"]) == owner
    after["tables"].pop("content_scrub_rules")
    before["tables"].pop("content_scrub_rules")
    assert after == before


def test_backup_with_an_upload_that_is_stored_twice_can_be_restored(hub: Hub) -> None:
    """Hubs that ran a release from before anonymous uploads can have such uploads, new hubs do not allow them."""
    upload_id = _upload(hub, case_payload("case-1"), client_id="client-1")
    _allow_repeated_client_uploads(hub.settings.database_path)
    columns = ", ".join(column for column in hub.rows("SELECT * FROM uploads")[0] if column != "id")
    hub.execute(f"INSERT INTO uploads ({columns}) SELECT {columns} FROM uploads WHERE id = ?", (upload_id,))
    before = _snapshot(hub)
    archive_path = Path(_create_backup_archive(hub.settings)["backup_path"])
    hub.execute("DELETE FROM uploads WHERE id <> ?", (upload_id,))
    if hub.driver == "sqlite":
        hub.execute("DROP INDEX idx_uploads_client_identity_sha")
    _init_database(hub.settings.database_path)

    _restore_backup_archive(hub.settings, archive_path)

    assert _snapshot(hub) == before
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 2
    _init_database(hub.settings.database_path)


def test_restore_into_another_storage_directory(hub: Hub, tmp_path: Path) -> None:
    owner = _fill(hub)
    backup = _create_backup_archive(hub.settings)
    moved = hub.with_settings(storage_dir=tmp_path / "moved")
    TestClient(moved.create_app())

    _restore_backup_archive(moved.settings, Path(backup["backup_path"]))

    client = TestClient(moved.create_app())
    hub.login(client, owner)
    upload_ids = [int(row["id"]) for row in moved.rows("SELECT id FROM uploads")]
    assert upload_ids
    for upload_id in upload_ids:
        assert client.get(f"/dashboard/uploads/{upload_id}/download").status_code == 200
    for row in moved.rows("SELECT bundle_path FROM training_runs"):
        assert Path(row["bundle_path"]).read_bytes()


def test_failed_restore_changes_nothing(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    _fill(hub)
    backup = _create_backup_archive(hub.settings)
    _upload(hub, case_payload("case-9"), client_id="client-9")
    before = _snapshot(hub)
    original_rename = Path.rename

    def _failing_rename(self: Path, target: Path) -> Path:
        if self.name == "bundles" and "backup-restore-" in str(self):
            raise OSError(28, "No space left on device")
        return original_rename(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", _failing_rename)
        with pytest.raises(OSError, match="No space left"):
            _restore_backup_archive(hub.settings, Path(backup["backup_path"]))

    assert _snapshot(hub) == before


def test_uploads_during_a_restore_keep_their_files(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    _fill(hub)
    backup = _create_backup_archive(hub.settings)
    late_payload = encode_cases(case_payload("case-late"))
    late_sha = hashlib.sha256(late_payload).hexdigest()
    original_split = recovery_backup._split_export

    def _split_while_uploading(*args: object) -> None:
        # The file is written to the directory that is about to be replaced.
        stored_files._write_payload(hub.settings.uploads_dir / f"{late_sha}.jsonl", late_payload)
        original_split(*args)

    monkeypatch.setattr(recovery_backup, "_split_export", _split_while_uploading)
    _restore_backup_archive(hub.settings, Path(backup["backup_path"]))
    upload_id = _upload(hub, case_payload("case-late"), client_id="client-late")

    stored_path = Path(hub.scalar("SELECT stored_path FROM uploads WHERE id = ?", (upload_id,)))
    assert hashlib.sha256(stored_path.read_bytes()).hexdigest() == hub.scalar(
        "SELECT payload_sha256 FROM uploads WHERE id = ?", (upload_id,)
    )


def test_nothing_is_extracted_before_the_signature_is_checked(hub: Hub, tmp_path: Path) -> None:
    _fill(hub)
    backup = _create_backup_archive(hub.settings)
    before = _snapshot(hub)
    forged = _rewrite(Path(backup["backup_path"]), tmp_path / "forged.tar.gz", lambda files: None, "another-secret-key")
    written: list[Path] = []
    original_mkdir = Path.mkdir

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "mkdir", lambda self, *args, **kwargs: (written.append(self), original_mkdir(self, *args, **kwargs))[1])
        with pytest.raises(ValueError, match="signature is invalid"):
            _restore_backup_archive(hub.settings, forged)

    assert written == []
    assert _snapshot(hub) == before


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda files: files.update({"database_export.json": files["database_export.json"][:-20]}), "incomplete|invalid"),
        (lambda files: files.update({"database_export.json": b'{"format":"other","version":1,"tables":{}}'}), "format is invalid"),
        (
            lambda files: files.update(
                {"database_export.json": files["database_export.json"].replace(b'"version":1}', b'"version":2}')}
            ),
            "version is unsupported",
        ),
        (
            lambda files: files.update(
                {"database_export.json": files["database_export.json"].replace(b'"uploads":[', b'"other":[')}
            ),
            "unexpected tables",
        ),
        (
            lambda files: files.update(
                {"database_export.json": files["database_export.json"].replace(b'"size_bytes"', b'"other_column"')}
            ),
            "unsupported columns",
        ),
        (lambda files: files.pop("database_export.json"), "missing database_export.json"),
    ],
    ids=["truncated", "format", "version", "table", "column", "no-export"],
)
def test_invalid_backups_are_refused(hub: Hub, tmp_path: Path, change: Callable, message: str) -> None:
    _fill(hub)
    backup = _create_backup_archive(hub.settings)
    before = _snapshot(hub)
    broken = _rewrite(Path(backup["backup_path"]), tmp_path / "broken.tar.gz", change, hub.settings.secret_key)

    with pytest.raises(ValueError, match=message):
        _restore_backup_archive(hub.settings, broken)
    assert _snapshot(hub) == before


def test_archives_with_links_or_outside_paths_are_refused(hub: Hub, tmp_path: Path) -> None:
    link = tarfile.TarInfo("backup/uploads/link")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    for member, message in ((link, "link entries"), (tarfile.TarInfo("backup/../../evil"), "unsafe paths")):
        archive_path = tmp_path / "evil.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.addfile(member)
        with pytest.raises(ValueError, match=message):
            _restore_backup_archive(hub.settings, archive_path)


def test_every_column_is_part_of_the_backup(hub: Hub) -> None:
    not_in_backup = {
        *recovery_backup._TRANSIENT_TABLES,
        "api_request_metric_buckets",
        "api_request_metric_endpoint_totals",
        "api_request_metric_agent_totals",
        "api_request_metric_totals",
        "sqlite_sequence",
    }
    if hub.driver == "mariadb":
        columns = hub.rows(
            "SELECT table_name AS t, column_name AS c FROM information_schema.columns WHERE table_schema = DATABASE()"
        )
    else:
        tables = [row["name"] for row in hub.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = [{"t": table, "c": row["name"]} for table in tables for row in hub.rows(f"PRAGMA table_info({table})")]
    actual: dict[str, set[str]] = {}
    for row in columns:
        actual.setdefault(row["t"], set()).add(row["c"])

    known = BACKUP_TABLE_COLUMNS | BACKUP_ADDITIONAL_TABLE_COLUMNS
    assert {table: names for table, names in actual.items() if table not in not_in_backup and known.get(table) != names} == {}


def _admin_client(hub: Hub) -> tuple[TestClient, int]:
    owner = _fill(hub)
    client = TestClient(hub.create_app())
    hub.login(client, owner)
    confirm_admin(hub.settings, client)
    return client, owner


def test_backup_and_restore_through_the_admin_page(hub: Hub) -> None:
    client, owner = _admin_client(hub)
    created = client.post("/admin/backups/create", data={"csrf_token": csrf_token(client)})
    assert created.status_code == 200
    assert list(hub.settings.backups_dir.iterdir()) == []
    before = _snapshot(hub)

    restored = client.post(
        "/admin/backups/restore",
        data={"csrf_token": csrf_token(client)},
        files={"backup_file": ("backup.tar.gz", created.content, "application/gzip")},
    )

    # Reloading the answer must not restore the old state a second time.
    assert [answer.status_code for answer in restored.history] == [303]
    assert restored.url.path == "/admin/system"
    assert "The backup was restored." in restored.text
    after = _snapshot(hub)
    audit = hub.rows("SELECT * FROM audit_logs WHERE action = 'backup.restored'")
    assert [int(row["actor_user_id"]) for row in audit] == [owner]
    for table in ("audit_logs",):
        before["tables"].pop(table), after["tables"].pop(table)
    assert after == before


def test_restore_by_an_admin_the_backup_does_not_know(hub: Hub) -> None:
    client, _ = _admin_client(hub)
    created = client.post("/admin/backups/create", data={"csrf_token": csrf_token(client)})
    second = hub.add_user("second", admin=True)
    second_client = TestClient(hub.create_app())
    hub.login(second_client, second)
    confirm_admin(hub.settings, second_client)

    restored = second_client.post(
        "/admin/backups/restore",
        data={"csrf_token": csrf_token(second_client)},
        files={"backup_file": ("backup.tar.gz", created.content, "application/gzip")},
    )

    assert restored.url.path == "/login"
    assert "The backup was restored. Your account is not in it, so please sign in again." in restored.text
    audit = hub.rows("SELECT * FROM audit_logs WHERE action = 'backup.restored'")
    assert [row["actor_user_id"] for row in audit] == [None]
    assert "second" in audit[0]["details"]
    assert hub.scalar("SELECT COUNT(*) FROM sessions") == 0


def test_a_restore_brings_back_no_former_admin(hub: Hub) -> None:
    client, owner = _admin_client(hub)
    former = hub.add_user("former", admin=True)
    created = client.post("/admin/backups/create", data={"csrf_token": csrf_token(client)})
    hub.settings.admin_subjects.discard("subject-former")

    restored = client.post(
        "/admin/backups/restore",
        data={"csrf_token": csrf_token(client)},
        files={"backup_file": ("backup.tar.gz", created.content, "application/gzip")},
    )

    assert "The backup was restored." in restored.text
    assert hub.scalar("SELECT is_admin FROM users WHERE id = ?", (former,)) == 0
    assert hub.scalar("SELECT is_admin FROM users WHERE id = ?", (owner,)) == 1


@pytest.mark.parametrize(
    ("content", "status", "message"),
    [
        (b"", 400, "Uploaded backup file is empty."),
        (b"not an archive", 400, "not a readable backup archive"),
        (b"\x1f\x8b\x08\x00" + b"\x00" * 60, 400, "not a readable backup archive"),
        (b"x" * 2_000, 413, "The file is bigger than the limit of 1000 B."),
    ],
    ids=["empty", "text", "broken-gzip", "too-large"],
)
def test_restore_page_explains_unusable_files(hub: Hub, content: bytes, status: int, message: str) -> None:
    limited = hub.with_settings(backup_restore_max_bytes=1_000)
    client, _ = _admin_client(limited)

    response = client.post(
        "/admin/backups/restore",
        data={"csrf_token": csrf_token(client)},
        files={"backup_file": ("backup.tar.gz", content, "application/gzip")},
    )

    assert response.status_code == status
    assert message in response.text


def test_unexpected_restore_errors_are_logged_but_not_shown(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, _ = _admin_client(hub)
    created = client.post("/admin/backups/create", data={"csrf_token": csrf_token(client)})

    def _broken(*args: object) -> None:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(recovery_backup, "_clear_tables", _broken)
    with caplog.at_level(logging.ERROR):
        response = client.post(
            "/admin/backups/restore",
            data={"csrf_token": csrf_token(client)},
            files={"backup_file": ("backup.tar.gz", created.content, "application/gzip")},
        )

    assert response.status_code == 500
    assert "secret internal detail" not in response.text
    assert "secret internal detail" in caplog.text


def test_quarantine_bundle_is_built_on_the_data_volume(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    leftover = hub.settings.storage_dir / "tmp" / "leftover"
    leftover.parent.mkdir()
    leftover.write_text("from a killed process")
    (hub.settings.quarantine_dir / "part.jsonl").write_text('{"caseId":"held"}\n')
    admin = hub.add_user("owner", admin=True)
    monkeypatch.setattr(tempfile, "tempdir", "/nonexistent")

    with TestClient(hub.create_app()) as client:
        assert not leftover.exists()
        hub.login(client, admin)
        confirm_admin(hub.settings, client)
        response = client.get("/admin/quarantine/bundle")

    assert response.status_code == 200
    assert response.text == '{"caseId":"held"}\n'
    assert list((hub.settings.storage_dir / "tmp").iterdir()) == []
