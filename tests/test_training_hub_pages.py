from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from app.training_hub.core import common
from app.training_hub.core.access_policies import ACCESS_POLICY_DISABLE_SIGNUP, _set_access_policy
from app.training_hub.core.account_ops import _delete_user_account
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


def test_devices_get_a_friendly_name() -> None:
    webkit = "AppleWebKit/537.36 (KHTML, like Gecko)"
    names = {
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) Gecko/20100101 Firefox/146.0": "Firefox on Windows",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) {webkit} Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0": "Edge on Windows",
        f"Mozilla/5.0 (Linux; Android 10; K) {webkit} Chrome/143.0.0.0 Mobile Safari/537.36": "Chrome on Android",
        f"Mozilla/5.0 (X11; Linux x86_64) {webkit} Chrome/143.0.0.0 Safari/537.36 OPR/125.0.0.0": "Opera on Linux",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Safari/605.1.15": "Safari on Mac",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/143.0.7499.92 Mobile/15E148 Safari/604.1": "Chrome on iPhone",
        "Mozilla/5.0 (Windows NT 10.0)": "Windows",
        "curl/8.5.0": "Unknown device",
        "-": "Unknown device",
        None: "Unknown device",
    }

    assert {agent: common._format_device_name(agent) for agent in names} == names


def test_deleted_accounts_leave_no_row_that_points_to_them(settings: TrainingHubSettings, admin: TestClient) -> None:
    # MariaDB refuses to delete a user while such a row exists, SQLite only lists it
    _signed_in(settings, username="second-boss", is_admin=True)
    _upload(admin, _case("case-a", "hello"))
    with sqlite3.connect(settings.database_path) as connection:
        user_id = connection.execute("SELECT id FROM users WHERE username = 'boss'").fetchone()[0]
    _create_content_scrub_rule(
        settings.database_path, actor_user_id=user_id, pattern_text="spam", match_mode="contains", use_regex=False
    )
    _set_access_policy(
        settings.database_path, policy_key=ACCESS_POLICY_DISABLE_SIGNUP, enabled=True, actor_user_id=user_id
    )

    assert _delete_user_account(settings, user_id)["ok"]

    with sqlite3.connect(settings.database_path) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM content_scrub_rules").fetchone()[0] == 1


def _restarted(client: TestClient, settings: TrainingHubSettings) -> TestClient:
    again = TestClient(create_training_hub_app(settings), follow_redirects=False)
    again.cookies.update(client.cookies)
    return again


def _post(client: TestClient, path: str, **fields: str):
    return client.post(path, data={"csrf_token": client.cookies[CSRF_COOKIE_NAME], **fields})


def _link_client(settings: TrainingHubSettings, client_id: str) -> None:
    now = "2026-01-02T03:04:05Z"
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            "INSERT INTO client_identities (created_at, normalized_client_id, linked_user_id, linked_at, last_seen_at) VALUES (?, ?, 1, ?, ?)",
            (now, client_id, now, now),
        )
        connection.commit()


def _question(html: str, action: str) -> str:
    return next(part for part in re.findall(r"<details.*?</details>", html, re.S) if f'action="{action}"' in part)


def test_session_list_tells_the_devices_apart(settings: TrainingHubSettings, member: TestClient) -> None:
    alone = member.get("/account/sessions").text
    assert alone.count("This device") == 1
    assert "/revoke" not in alone

    _create_session(
        settings.database_path,
        user_id=1,
        ttl_minutes=60,
        remote_addr="198.51.100.23",
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) Gecko/20100101 Firefox/146.0",
        secret_key=settings.secret_key,
    )
    both = member.get("/account/sessions").text
    assert both.count("This device") == 1
    assert 'aria-label="Sign out Firefox on Windows, session 2"' in both
    assert 'action="/account/sessions/1/revoke"' not in both

    assert "Signed out session 2." in _post(member, "/account/sessions/2/revoke").text
    assert "That session has already ended." in _post(member, "/account/sessions/2/revoke").text
    everywhere = _post(member, "/account/sessions/revoke-others").text
    assert "Signed out everywhere else. Sessions ended: 0." in everywhere


def test_security_page_says_why_the_admin_pages_are_locked(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "admin-mfa-setup" not in admin.get("/account/security").text

    page = _restarted(admin, replace(settings, admin_mfa_required=True)).get("/account/security").text

    assert '/account/security?notice=Complete+MFA+setup#admin-mfa-setup"' in page
    assert 'id="admin-mfa-setup"' in page


def test_confirm_page_names_the_client(settings: TrainingHubSettings, member: TestClient) -> None:
    _link_client(settings, "7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1e")
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            """
            INSERT INTO external_identities (created_at, updated_at, user_id, provider, issuer, subject, email, username)
            VALUES ('', '', 1, 'authelia', 'https://auth.example.com', 'mia', 'mia@example.com', 'mia')
            """
        )
        connection.commit()
    two_providers = replace(
        settings,
        github_oauth_client_id="id",
        github_oauth_client_secret="secret",
        authelia_oidc_issuer_url="https://auth.example.com",
        authelia_oidc_client_id="id",
        authelia_oidc_client_secret="secret",
    )
    member = _restarted(member, two_providers)

    question = _question(member.get("/account/clients").text, "/account/clients/1/unlink")
    assert "Unlink client 7d0f8e2b?" in question
    assert ">Unlink</button>" in question

    assert _post(member, "/account/clients/1/unlink").headers["location"] == "/account/confirm"
    page = member.get("/account/confirm").text
    assert "<h1>Unlink this client</h1>" in page
    assert "Client ID: 7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1e" in page
    assert 'href="/account/clients"' in page


@pytest.mark.parametrize(
    ("path", "other_path"),
    [
        ("/account/privacy/data/purge", "/account/privacy/account/delete"),
        ("/account/privacy/account/delete", "/account/privacy/data/purge"),
    ],
)
def test_wrong_confirmation_keeps_only_that_question_open(member: TestClient, path: str, other_path: str) -> None:
    response = _post(member, path, confirmation="yes please")

    assert response.status_code == 400
    question = _question(response.text, path)
    assert re.match(r"<details[^>]* open[ >]", question)
    assert 'value="yes please"' in question
    assert 'role="alert"' in question
    other = _question(response.text, other_path)
    assert not re.match(r"<details[^>]* open[ >]", other)
    assert "yes please" not in other
    assert 'role="alert"' not in other


def test_exports_need_email_and_show_their_state(settings: TrainingHubSettings, member: TestClient) -> None:
    request_form = 'action="/account/privacy/data-export/request"'
    without_email = member.get("/account/privacy").text
    assert request_form not in without_email
    assert "exports are switched off" in without_email

    member = _restarted(member, replace(settings, smtp_host="smtp.example.com", smtp_from_email="hub@example.com"))
    ready = member.get("/account/privacy").text
    assert request_form in ready
    assert " disabled>Request export" not in ready

    with sqlite3.connect(settings.database_path) as connection:
        for status, size, error in [("sent", 184320, ""), ("failed", 0, "Mailbox full"), ("pending", 0, "")]:
            connection.execute(
                """
                INSERT INTO data_export_requests (user_id, created_at, requested_email, status, size_bytes, delivery_error)
                VALUES (1, '2026-01-02T03:04:05Z', 'mia@example.com', ?, ?, ?)
                """,
                (status, size, error),
            )
        connection.commit()
    waiting = member.get("/account/privacy").text
    assert " disabled>Request export" in waiting
    assert all(text in waiting for text in ("Sent</span>", "180 KB", "Failed</span>", "Mailbox full", "Pending</span>"))
