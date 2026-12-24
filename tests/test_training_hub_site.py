"""Behavior that all or several pages share: caching, confirmation dialogs, the metrics stream and email logs."""

from __future__ import annotations

import re
import smtplib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core import content_scrubbing
from app.training_hub.infra import db as sqlite3
from app.training_hub.routes import admin_analytics
from app.training_hub.services import mailer

from tests.training_hub_support import Hub, anonymous_upload, case_payload, csrf_token, encode_cases, hub  # noqa: F401

SITES = Path(__file__).resolve().parents[1] / "sites"


def test_pages_with_personal_content_are_never_cached(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    client.get("/login")
    hub.login(client, hub.add_user("alice"))
    client.get("/dashboard")

    for path in ("/legal-notice", "/privacy", "/dashboard", "/login"):
        response = client.get(path)
        assert response.headers["cache-control"] == "no-store, max-age=0", path

    assert "no-store" not in client.get("/css/training-hub.css").headers.get("cache-control", "")


def test_every_layout_says_that_claude_code_was_used(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    hub.login(client, hub.add_user("alice"))

    for path in ("/", "/privacy", "/dashboard"):
        assert client.get(path).text.count("Made with ❤️ using Claude Code.") == 1, path


def test_privacy_page_names_every_cookie(hub: Hub) -> None:
    sources = (SITES.parent / "app" / "training_hub").rglob("*.py")
    cookies = {name for path in sources for name in re.findall(r'COOKIE_NAME = "(\w+)"', path.read_text(encoding="utf-8"))}
    assert "training_hub_sign_in" in cookies

    page = TestClient(hub.create_app()).get("/privacy").text

    assert [name for name in sorted(cookies) if f"<code>{name}</code>" not in page] == []


def test_templates_have_no_inline_handlers_that_the_policy_blocks() -> None:
    for template in SITES.glob("*.html"):
        assert not re.search(r"\son[a-z]+\s*=\s*[\"']", template.read_text(encoding="utf-8")), template.name


def test_deleting_a_case_asks_for_confirmation(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    case_id = 'case-"><script>alert(1)</script>'
    anonymous_upload(client, "123e4567-e89b-12d3-a456-426614174000", encode_cases(case_payload(case_id)))
    hub.login(client, hub.add_user("owner", admin=True))
    delete = f"/admin/cases/{hub.scalar('SELECT id FROM training_cases')}/delete"

    page = client.get(delete.removesuffix("/delete")).text

    questions = re.findall(r"<details class=\"ask.*?</details>", page, re.S)
    assert [question for question in questions if f'action="{delete}"' in question and "Delete this case" in question]
    assert page.count(f'action="{delete}"') == 1
    assert "<script>alert(1)" not in page


@pytest.mark.parametrize("change", ["session", "role"])
def test_metrics_stream_ends_when_access_is_gone(hub: Hub, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    client = TestClient(hub.create_app())
    admin = hub.add_user("owner", admin=True)
    hub.login(client, admin)
    snapshots = []

    async def _snapshot(*_: Any) -> dict[str, int]:
        snapshots.append(1)
        assert len(snapshots) < 10, "The stream did not end."
        if len(snapshots) == 2:
            if change == "session":
                hub.execute("UPDATE sessions SET revoked_at = '2026-01-01T00:00:00Z'")
            else:
                hub.execute("UPDATE users SET is_admin = 0 WHERE id = ?", (admin,))
        return {"number": len(snapshots)}

    async def _no_wait(_: float) -> None:
        return None

    monkeypatch.setattr(admin_analytics, "_combined_live_api_metrics_snapshot", _snapshot)
    monkeypatch.setattr(admin_analytics, "_STREAM_ACCESS_CHECK_SECONDS", 0)
    monkeypatch.setattr(admin_analytics.asyncio, "sleep", _no_wait)

    response = client.get("/admin/analytics/metrics/stream")

    assert response.status_code == 200
    assert response.text == 'event: snapshot\ndata: {"number":1}\n\nevent: snapshot\ndata: {"number":2}\n\n'


class _RefusingServer:
    def __init__(self, *_: Any, **__: Any) -> None:
        pass

    def __enter__(self) -> _RefusingServer:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def ehlo(self) -> None:
        return None

    def starttls(self, **_: Any) -> None:
        return None

    def send_message(self, message: Any) -> None:
        raise smtplib.SMTPRecipientsRefused({message["To"]: (550, b"no such user alice@example.com")})


def test_failed_deletion_email_keeps_the_address_out_of_the_log(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    site = hub.with_settings(smtp_host="mail.invalid", smtp_from_email="hub@example.com")
    monkeypatch.setattr(mailer.smtplib, "SMTP", _RefusingServer)
    client = TestClient(site.create_app())
    alice = hub.add_user("alice")
    hub.login(client, hub.add_user("owner", admin=True))

    response = client.post(
        f"/admin/users/{alice}/delete",
        data={"csrf_token": csrf_token(client), "confirm_delete": "yes", "notify_user_email": "yes"},
    )

    assert "notification email could not be sent" in response.text
    assert hub.scalar("SELECT COUNT(*) FROM users WHERE username = 'alice'") == 0
    assert "SMTPRecipientsRefused, SMTP code 550" in caplog.text
    assert "alice@example.com" not in caplog.text
    details = hub.scalar("SELECT details FROM audit_logs WHERE action = 'user.delete.email.failed'")
    assert "SMTPRecipientsRefused" in details and "alice@example.com" not in details


@pytest.mark.parametrize("error", [ConnectionRefusedError("refused"), smtplib.SMTPServerDisconnected("closed"), TimeoutError()])
def test_every_delivery_problem_becomes_one_error(hub: Hub, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def _fail(*_: Any, **__: Any) -> None:
        raise error

    monkeypatch.setattr(mailer.smtplib, "SMTP", _fail)
    site = hub.with_settings(smtp_host="mail.invalid", smtp_from_email="hub@example.com")

    with pytest.raises(mailer.EmailDeliveryError, match=type(error).__name__):
        mailer.send_account_deletion_email(site.settings, "alice@example.com", "alice", "2026-01-01T00:00:00Z")


def test_admin_actions_log_the_visitor_and_not_the_proxy(hub: Hub) -> None:
    site = hub.with_settings(trusted_proxies={"172.18.0.0/16"})
    client = TestClient(site.create_app(), client=("172.18.0.5", 50000))
    alice = hub.add_user("alice")
    hub.login(client, hub.add_user("owner", admin=True))

    client.post(
        f"/admin/users/{alice}/delete",
        data={"csrf_token": csrf_token(client), "confirm_delete": "yes"},
        headers={"x-forwarded-for": "203.0.113.77"},
    )

    assert hub.scalar("SELECT source_ip FROM audit_logs WHERE action = 'user.delete'") == "203.0.113.77"


def test_ids_that_do_not_fit_into_the_database_are_refused(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    hub.login(client, hub.add_user("owner", admin=True))
    form = {"csrf_token": csrf_token(client)}

    for row_id in (2**63, -1, 0):
        assert client.get(f"/admin/cases/{row_id}").status_code == 422
        assert client.get(f"/admin/runs/{row_id}/bundle").status_code == 422
        assert client.get(f"/dashboard/uploads/{row_id}/download").status_code == 422
        for path in (
            f"/admin/cases/{row_id}/delete",
            f"/admin/users/{row_id}/delete",
            f"/admin/scrub-rules/{row_id}/delete",
            f"/dashboard/uploads/{row_id}/delete",
            f"/account/sessions/{row_id}/revoke",
            f"/account/clients/{row_id}/unlink",
        ):
            assert client.post(path, data=form).status_code == 422, path
    assert client.get(f"/admin/cases/{2**63 - 1}").status_code == 404


def test_a_scrub_rule_that_another_admin_just_added_is_reported(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = hub.add_user("owner", admin=True)
    rule = {"actor_user_id": owner, "pattern_text": "secret", "match_mode": "contains", "use_regex": False}
    original = sqlite3._ConnectionWrapper.execute

    def _execute(self: Any, sql: str, *args: Any) -> Any:
        if "INSERT INTO content_scrub_rules" in sql:
            monkeypatch.undo()
            self.rollback()
            content_scrubbing._create_content_scrub_rule(hub.settings.database_path, **rule)
        return original(self, sql, *args)

    monkeypatch.setattr(sqlite3._ConnectionWrapper, "execute", _execute)

    with pytest.raises(ValueError, match="already looks for this"):
        content_scrubbing._create_content_scrub_rule(hub.settings.database_path, **rule)
    assert hub.scalar("SELECT COUNT(*) FROM content_scrub_rules") == 1
