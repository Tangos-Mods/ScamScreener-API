from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from app.training_hub.core import common, rendering
from app.training_hub.core.access_policies import _access_policies
from app.training_hub.core.admin_ops import _admin_audit_logs
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.session_auth import _create_session
from app.training_hub.infra import db as sqlite3
from app.training_hub.main import create_training_hub_app

SITES = Path(__file__).resolve().parents[1] / "sites"
PAGE_TEMPLATES = sorted(SITES.glob("*.html"))


@pytest.fixture
def settings(tmp_path: Path) -> TrainingHubSettings:
    return TrainingHubSettings(
        host="127.0.0.1",
        port=18080,
        database_url="",
        secret_key="test-secret-key-for-security-check-123456",
        session_ttl_minutes=240,
        max_upload_bytes=1024 * 1024,
        storage_dir=tmp_path / "data",
        pipeline_command="",
        project_root=tmp_path,
        admin_emails=set(),
        admin_usernames=set(),
        trusted_proxies=set(),
        enforce_origin_check=False,
    )


@pytest.fixture
def visitor(settings: TrainingHubSettings) -> TestClient:
    return TestClient(create_training_hub_app(settings), follow_redirects=False)


@pytest.fixture
def member(settings: TrainingHubSettings) -> TestClient:
    return _signed_in(settings, username="mia", is_admin=False)


@pytest.fixture
def admin(settings: TrainingHubSettings) -> TestClient:
    return _signed_in(settings, username="boss", is_admin=True)


def _signed_in(settings: TrainingHubSettings, *, username: str, is_admin: bool) -> TestClient:
    client = TestClient(create_training_hub_app(settings), follow_redirects=False)
    created_at = "2026-01-01T00:00:00Z"
    with sqlite3.connect(settings.database_path) as connection:
        user_id = connection.execute(
            "INSERT INTO users (created_at, username, email, password_hash, is_admin) VALUES (?, ?, ?, ?, ?)",
            (created_at, username, f"{username}@example.com", "unused", int(is_admin)),
        ).lastrowid
        connection.execute(
            """
            INSERT INTO external_identities (
                created_at, updated_at, user_id, provider, issuer, subject, email, username, last_login_at
            ) VALUES (?, ?, ?, 'github', 'https://github.com', ?, ?, ?, ?)
            """,
            (created_at, created_at, user_id, username, f"{username}@example.com", username, created_at),
        )
        connection.commit()
    token = _create_session(
        settings.database_path,
        user_id=int(user_id),
        ttl_minutes=settings.session_ttl_minutes,
        remote_addr="testclient",
        user_agent="testclient",
        secret_key=settings.secret_key,
    )
    client.cookies.set(SESSION_COOKIE_NAME, token)
    client.get("/dashboard")
    return client


def _case(case_id: str, text: str, label: str = "risk") -> dict[str, object]:
    return {
        "format": "training_case_v2",
        "schemaVersion": 2,
        "caseId": case_id,
        "caseData": {"label": label, "messages": [{"text": text}], "caseSignalTagIds": ["signal"]},
        "observedPipeline": {"outcomeAtCapture": "review"},
    }


def _upload(client: TestClient, *cases: dict[str, object], payload: bytes | None = None):
    content = payload if payload is not None else "\n".join(json.dumps(case) for case in cases).encode()
    return client.post(
        "/dashboard/upload",
        data={"csrf_token": client.cookies[CSRF_COOKIE_NAME]},
        files={"training_file": ("training-cases-v2.jsonl", content)},
    )


def _listed_cases(html: str) -> list[str]:
    return re.findall(r'<a href="/admin/cases/\d+">([^<]+)</a>', html)


def test_visitors_see_the_landing_page_with_real_numbers(visitor: TestClient, member: TestClient) -> None:
    assert _upload(member, _case("case-a", "hello")).status_code == 201

    response = visitor.get("/")

    assert response.status_code == 200
    assert "Teach ScamScreener to spot scams" in response.text
    assert "<strong>1</strong> accounts" in response.text
    assert "<strong>1</strong> uploads so far" in response.text


def test_signed_in_users_skip_the_landing_page(member: TestClient) -> None:
    response = member.get("/")

    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"


def test_upload_page_shows_how_many_cases_were_accepted(member: TestClient) -> None:
    response = _upload(member, _case("case-a", "hello"), _case("case-b", "hi"))

    assert response.status_code == 201
    assert 'data-state="done"' in response.text
    assert "2 of 2 cases accepted" in response.text
    assert "Upload 1: 2 new cases" in response.text


def test_upload_page_says_when_the_content_filter_held_cases_back(
    settings: TrainingHubSettings, member: TestClient
) -> None:
    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )

    response = _upload(member, _case("case-a", "hello"), _case("case-b", "join discord.gg/x"))
    assert response.status_code == 201
    assert 'data-state="held"' in response.text
    assert "1 of 2 cases accepted" in response.text
    assert "1 case was held back by the content filter" in response.text

    response = _upload(member, _case("case-c", "join discord.gg/y"))
    assert response.status_code == 202
    assert 'data-state="held"' in response.text
    assert "0 of 1 cases accepted" in response.text


def test_upload_page_recognises_a_file_sent_twice(member: TestClient) -> None:
    _upload(member, _case("case-a", "hello"))

    response = _upload(member, _case("case-a", "hello"))

    assert response.status_code == 200
    assert "You already uploaded this file" in response.text


@pytest.mark.parametrize(
    ("payload", "status_code", "message"),
    [
        (b"", 400, "Uploaded file is empty."),
        (b"no json", 400, "Invalid JSON on line 1"),
        (b"x" * (1024 * 1024 + 1), 413, "File exceeds limit (1048576 bytes)."),
    ],
)
def test_upload_page_explains_why_a_file_was_refused(
    member: TestClient, payload: bytes, status_code: int, message: str
) -> None:
    response = _upload(member, payload=payload)

    assert response.status_code == status_code
    assert 'data-state="error"' in response.text
    assert message in response.text


def test_case_list_filters_by_status_label_and_text(settings: TrainingHubSettings, admin: TestClient) -> None:
    _upload(admin, _case("case-a", "free coins"), _case("case-b", "free coins", "safe"), _case("case-c", "hello"))
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE training_cases SET status = 'approved' WHERE case_id = 'case-c'")
        connection.commit()

    def shown(query: str) -> list[str]:
        response = admin.get(f"/admin/cases?{query}")
        assert response.status_code == 200
        return sorted(_listed_cases(response.text))

    assert shown("") == ["case-a", "case-b", "case-c"]
    assert shown("status=approved") == ["case-c"]
    assert shown("status=submitted&label=safe") == ["case-b"]
    assert shown("label=risk&filter=coins") == ["case-a"]
    assert shown("filter=status:submitted+coins") == ["case-a", "case-b"]


def test_case_list_keeps_the_filter_in_its_links(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "free <coins>"))

    page = admin.get("/admin/cases?status=submitted&filter=<coins>&sort_by=status&sort_dir=asc").text

    assert 'value="&lt;coins&gt;"' in page
    links = [link.replace("&amp;", "&") for link in re.findall(r'href="(/admin/cases\?[^"]+)"', page)]
    assert "/admin/cases?status=approved&label=&filter=%3Ccoins%3E&sort_by=status&sort_dir=asc" in links
    assert "/admin/cases?status=submitted&label=&filter=%3Ccoins%3E&sort_by=status&sort_dir=desc" in links
    assert "/admin/cases?status=submitted&label=&filter=%3Ccoins%3E&sort_by=updated&sort_dir=desc" in links


def test_wrong_address_shows_a_page_and_the_api_keeps_json(visitor: TestClient) -> None:
    page = visitor.get("/nothing-here")
    assert page.status_code == 404
    assert page.headers["content-type"].startswith("text/html")
    assert 'href="/"' in page.text

    api = visitor.get("/api/v1/nothing-here")
    assert api.status_code == 404
    assert api.json() == {"detail": "Not Found"}


def test_forbidden_and_malformed_requests_show_a_page(member: TestClient) -> None:
    forbidden = member.get("/admin/cases")
    assert forbidden.status_code == 403
    assert "Admin access required." in forbidden.text
    assert 'href="/dashboard"' in forbidden.text

    malformed = member.get("/dashboard/uploads/not-a-number/download")
    assert malformed.status_code == 422
    assert malformed.headers["content-type"].startswith("text/html")


def test_blocked_requests_show_a_page(settings: TrainingHubSettings) -> None:
    strict = replace(settings, enforce_origin_check=True)
    client = TestClient(create_training_hub_app(strict), follow_redirects=False)

    response = client.post("/logout", headers={"origin": "https://elsewhere.example"})

    assert response.status_code == 403
    assert "Invalid request origin." in response.text
    assert response.headers["content-type"].startswith("text/html")


def test_fonts_and_pictures_are_served(visitor: TestClient) -> None:
    assert visitor.get("/css/fonts/nunito.woff2").headers["content-type"] == "font/woff2"
    assert visitor.get("/css/img/mark-training.svg").headers["content-type"].startswith("image/svg+xml")


def test_styles_and_scripts_carry_a_version(visitor: TestClient) -> None:
    page = visitor.get("/login").text

    links = re.findall(r'(?:href|src)="(/(?:css|js)/[^"]+\.(?:css|js)[^"]*)"', page)

    assert links
    assert all(re.search(r"\?v=[0-9a-f]{10}$", link) for link in links)


@pytest.mark.parametrize("template", PAGE_TEMPLATES, ids=lambda path: path.name)
def test_templates_follow_the_content_security_policy(template: Path) -> None:
    text = template.read_text(encoding="utf-8")

    assert not re.search(r"<[^>]*\sstyle\s*=", text)
    assert not re.search(r"<[^>]*\son[a-z]+\s*=", text)
    assert not re.search(r"<script(?![^>]*\ssrc=)", text)
    assert "<style" not in text


def test_numbers_dates_and_sizes_are_easy_to_read() -> None:
    assert common._format_integer_grouped(1286) == "1,286"
    assert common._format_integer_grouped(-1234567) == "-1,234,567"
    assert common._format_integer_grouped(None) == ""
    assert common._format_day_time("2026-12-09T16:03:59Z") == "9 Dec 2026, 16:03"
    assert common._format_day_time("2026-12-21T19:42:00+01:00") == "21 Dec 2026, 18:42"
    assert common._format_day_time(None) == ""
    assert common._format_day_time("unknown") == "unknown"
    assert common._format_file_size(512) == "512 B"
    assert common._format_file_size(829_440) == "810 KB"
    assert common._format_file_size(1_258_291) == "1.2 MB"


def _forms(html: str, action: str) -> list[str]:
    return [form for form in re.findall(r"<form.*?</form>", html, re.S) if f'action="{action}"' in form]


def _hidden_fields(form: str) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form))


def _access_switch(html: str, policy_key: str) -> tuple[str, dict[str, str]]:
    """What the switch shows and what it sends."""
    for form in _forms(html, "/admin/users/access-policy"):
        fields = _hidden_fields(form)
        if fields["policy_key"] == policy_key:
            return re.search(r'role="switch" aria-checked="(\w+)"', form)[1], fields
    raise AssertionError(f"No switch for {policy_key}")


@pytest.mark.parametrize(
    ("policy_key", "blocked", "allowed"),
    [
        ("disable_login_non_admin", "Members can no longer sign in.", "Members can sign in again."),
        ("disable_signup", "New accounts can no longer be created.", "New accounts can be created again."),
    ],
)
def test_access_switches_are_on_while_something_is_allowed(
    settings: TrainingHubSettings, admin: TestClient, policy_key: str, blocked: str, allowed: str
) -> None:
    page = admin.get("/admin/users").text

    for shown, sent, message in [("true", "1", blocked), ("false", "0", allowed)]:
        checked, fields = _access_switch(page, policy_key)
        assert (checked, fields["enabled"]) == (shown, sent)

        response = admin.post("/admin/users/access-policy", data=fields)

        assert response.status_code == 200
        page = response.text
        assert message in page
        assert _admin_audit_logs(settings.database_path)[0]["details"] == message
        policies = _access_policies(settings.database_path)
        assert policies.pop(policy_key) is (sent == "1")
        assert not any(policies.values())

    assert _access_switch(page, policy_key)[0] == "true"


def _user_ids(settings: TrainingHubSettings) -> dict[str, int]:
    with sqlite3.connect(settings.database_path) as connection:
        rows = connection.execute("SELECT username, id FROM users").fetchall()
    return {row[0]: row[1] for row in rows}


def test_admins_cannot_change_their_own_role_or_delete_themselves(
    settings: TrainingHubSettings, admin: TestClient
) -> None:
    own_id = _user_ids(settings)["boss"]
    page = admin.get("/admin/users").text

    assert "This is you." in page
    assert not _forms(page, f"/admin/users/{own_id}/admin")
    assert not _forms(page, f"/admin/users/{own_id}/delete")

    token = {"csrf_token": admin.cookies[CSRF_COOKIE_NAME]}
    assert admin.post(f"/admin/users/{own_id}/admin", data={**token, "action": "revoke"}).status_code == 400
    assert admin.post(f"/admin/users/{own_id}/delete", data={**token, "confirm_delete": "yes"}).status_code == 400
    assert _user_ids(settings) == {"boss": own_id}


def test_the_admin_role_is_given_and_taken_away(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient
) -> None:
    action = f"/admin/users/{_user_ids(settings)['mia']}/admin"
    page = admin.get("/admin/users").text

    for sent, message in [("grant", "Granted admin to mia."), ("revoke", "Revoked admin from mia.")]:
        (form,) = _forms(page, action)
        assert _hidden_fields(form)["action"] == sent
        page = admin.post(action, data=_hidden_fields(form)).text
        assert message in page

    assert member.get("/dashboard").headers["location"] == "/login"


def test_deleting_an_account_needs_the_tick(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient
) -> None:
    assert _upload(member, _case("case-a", "hello"), _case("case-b", "hi")).status_code == 201
    action = f"/admin/users/{_user_ids(settings)['mia']}/delete"

    (form,) = _forms(admin.get("/admin/users").text, action)

    assert "mia@example.com and has 1 upload and 2 cases." in form
    assert '<input type="checkbox" name="confirm_delete" value="yes" required>' in form
    assert admin.post(action, data=_hidden_fields(form)).status_code == 400
    assert "mia" in _user_ids(settings)

    response = admin.post(action, data={**_hidden_fields(form), "confirm_delete": "yes"})

    assert response.status_code == 200
    assert "Deleted user mia." in response.text
    assert "mia" not in _user_ids(settings)


@pytest.mark.parametrize("smtp_host", ["", "smtp.example.com"])
def test_deleting_an_account_offers_an_email_only_if_it_can_be_sent(
    settings: TrainingHubSettings, smtp_host: str
) -> None:
    settings = replace(settings, smtp_host=smtp_host, smtp_from_email="hub@example.com")
    admin = _signed_in(settings, username="boss", is_admin=True)
    _signed_in(settings, username="mia", is_admin=False)

    (form,) = _forms(admin.get("/admin/users").text, f"/admin/users/{_user_ids(settings)['mia']}/delete")

    box = re.search(r'<input type="checkbox" name="notify_user_email" value="yes"[^>]*>', form)[0]
    assert ("disabled" in box) is not bool(smtp_host)
    assert ("Email is not set up on this server" in form) is not bool(smtp_host)


def test_user_list_says_when_it_is_not_complete(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "accounts are listed" not in admin.get("/admin/users").text

    all_users = rendering._admin_users
    monkeypatch.setattr(rendering, "_admin_users", lambda database_path: all_users(database_path)[:1])

    assert "Only 1 of 2 accounts are listed." in admin.get("/admin/users").text


def test_user_list_shows_names_and_addresses_as_text(settings: TrainingHubSettings, admin: TestClient) -> None:
    _signed_in(settings, username="<b>mia</b>", is_admin=False)

    page = admin.get("/admin/users").text

    assert "<b>mia" not in page
    assert "&lt;b&gt;mia&lt;/b&gt;@<wbr>example.com" in page


def test_content_filter_rules_are_added_and_deleted(admin: TestClient) -> None:
    page = admin.get("/admin/scrub-rules").text
    (form,) = _forms(page, "/admin/scrub-rules")

    assert re.findall(r'<option value="(\w+)"', form) == ["exact", "starts_with", "contains", "ends_with"]
    assert '<option value="contains" selected>' in form
    assert 'name="pattern_text" maxlength="256"' in form
    assert "No rules yet" in page
    assert "0 of 200 rules" in page

    rule = {"pattern_text": "  <b>free</b> coins", "match_mode": "starts_with", "use_regex": "1"}
    response = admin.post("/admin/scrub-rules", data={**_hidden_fields(form), **rule}, follow_redirects=True)

    page = response.text
    assert "<code>  &lt;b&gt;free&lt;/b&gt; coins</code>" in page
    assert "Starts with" in page
    assert "1 of 200 rules" in page

    (form,) = _forms(page, "/admin/scrub-rules/1/delete")
    assert "Delete rule 1?" in form
    page = admin.post("/admin/scrub-rules/1/delete", data=_hidden_fields(form), follow_redirects=True).text
    assert "No rules yet" in page


def test_content_filter_shows_what_was_held_back(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "/admin/quarantine/bundle" not in admin.get("/admin/scrub-rules").text

    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )
    _upload(admin, _case("case-a", "join discord.gg/x"), _case("case-b", "discord.gg"), _case("case-c", "hello"))

    page = admin.get("/admin/scrub-rules").text
    assert "<dt>cases</dt><dd>2</dd>" in page
    assert "<dt>file</dt><dd>1</dd>" in page
    assert 'href="/admin/quarantine/bundle"' in page


def test_content_filter_does_not_offer_more_rules_than_allowed(
    settings: TrainingHubSettings, admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rendering, "CONTENT_SCRUB_MAX_RULES", 1)
    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )

    page = admin.get("/admin/scrub-rules").text

    assert not _forms(page, "/admin/scrub-rules")
    assert "You have reached the limit of 1 rules." in page
    assert _forms(page, "/admin/scrub-rules/1/delete")


def test_backup_from_the_system_page_can_be_restored_there(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient
) -> None:
    page = admin.get("/admin/system").text
    (create,) = _forms(page, "/admin/backups/create")
    (restore,) = _forms(page, "/admin/backups/restore")
    assert 'enctype="multipart/form-data"' in restore
    assert 'name="backup_file" accept=".tar,.tar.gz,.tgz,application/gzip"' in restore

    backup = admin.post("/admin/backups/create", data=_hidden_fields(create)).content
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE users SET username = 'renamed' WHERE username = 'mia'")
        connection.commit()

    response = admin.post(
        "/admin/backups/restore", data=_hidden_fields(restore), files={"backup_file": ("backup.tar.gz", backup)}
    )

    assert "Backup restore completed successfully." in response.text
    assert "mia" in _user_ids(settings)


def test_retention_names_the_limits_before_it_deletes(settings: TrainingHubSettings) -> None:
    settings = replace(
        settings,
        retention_uploads_days=1,
        retention_bundles_days=22,
        retention_audit_logs_days=33,
        retention_sessions_days=44,
        retention_backups_days=55,
        retention_password_reset_days=66,
        retention_rate_limit_days=77,
    )
    admin = _signed_in(settings, username="boss", is_admin=True)

    (form,) = _forms(admin.get("/admin/system").text, "/admin/retention/run")

    limits = re.findall(r"<dd>(\d+ days?)</dd>", form)
    assert limits == ["1 day", "22 days", "33 days", "44 days", "55 days", "66 days", "77 days"]
    assert admin.post("/admin/retention/run", data=_hidden_fields(form)).status_code == 200
    assert _admin_audit_logs(settings.database_path)[0]["action"] == "retention.cleanup.completed"


def test_audit_log_shows_text_as_text_and_leaves_no_gaps(settings: TrainingHubSettings, admin: TestClient) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        for entry in [
            ("2026-01-02T03:04:05Z", 1, "user.admin.grant", "data_export_request", 7, "<b>x</b>", "2001:db8::1", "<i>"),
            ("2026-01-01T03:04:05Z", None, "security.alert.raised", "", None, "", "", ""),
        ]:
            connection.execute(
                """
                INSERT INTO audit_logs (
                    created_at, actor_user_id, action, target_type, target_id, details, source_ip, user_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                entry,
            )
        connection.commit()

    page = admin.get("/admin/system").text

    full, empty = (" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in re.findall(r"<tr>.*?</tr>", page, re.S)[1:])
    assert full == (
        "1 2 Jan 2026 03:04:05 boss User admin grant 2 Jan 2026, 03:04:05 UTC, boss &lt;b&gt;x&lt;/b&gt; "
        "No. 1, target: data export request 7, IP: 2001:db8::1 &lt;i&gt; Data export request 7 2001:db8::1"
    )
    assert empty == "2 1 Jan 2026 03:04:05 Unknown Security alert raised 1 Jan 2026, 03:04:05 UTC, Unknown No. 2 - -"


def test_audit_log_says_when_it_is_empty_or_not_complete(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "No entries yet." in admin.get("/admin/system").text

    _upload(admin, _case("case-a", "hello"))
    _upload(admin, _case("case-b", "hello"))
    page = admin.get("/admin/system").text
    assert "2 in total" in page
    assert "entries are listed" not in page

    all_entries = rendering._admin_audit_logs
    monkeypatch.setattr(rendering, "_admin_audit_logs", lambda database_path: all_entries(database_path, limit=1))
    assert "Only the newest 1 entries are listed." in admin.get("/admin/system").text
