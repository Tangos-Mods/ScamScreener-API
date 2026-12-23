from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from app.training_hub.core import common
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


@pytest.mark.parametrize("path", ["/legal-notice", "/privacy"])
def test_legal_pages_keep_the_outside_look_when_signed_in(path: str, visitor: TestClient, member: TestClient) -> None:
    for client in (visitor, member):
        page = client.get(path)
        assert page.status_code == 200
        assert '<div class="outside">' in page.text
        assert page.text.count("<h1") == 1


def test_legal_pages_warn_while_operator_details_are_missing(settings: TrainingHubSettings, visitor: TestClient) -> None:
    filled_in = replace(
        settings,
        site_operator_name="Example Operator",
        site_postal_address="Example Street 1",
        site_contact_channel="contact@example.com",
    )
    complete = TestClient(create_training_hub_app(filled_in))

    for path in ("/legal-notice", "/privacy"):
        assert "No operator name is configured." in visitor.get(path).text
        assert "Compliance Warning" not in complete.get(path).text
        assert "Example Operator" in complete.get(path).text


def test_privacy_notice_lists_every_section_in_its_contents(visitor: TestClient) -> None:
    page = visitor.get("/privacy").text

    contents = re.findall(r'<li><a href="#([^"]+)">([^<]+)</a></li>', page)

    assert contents
    assert contents == re.findall(r'<h2(?: id="([^"]+)")?>([^<]+)</h2>', page)


def test_privacy_notice_says_whether_emails_are_sent(settings: TrainingHubSettings, visitor: TestClient) -> None:
    with_mail = replace(settings, smtp_host="smtp.example.com", smtp_from_email="hub@example.com")
    page = TestClient(create_training_hub_app(with_mail)).get("/privacy").text

    assert "smtp.example.com" in page
    assert "Authenticated users can request an email export of their account data from the dashboard." in page
    assert "Transactional email delivery is not enabled in this configuration." not in page
    assert "Transactional email delivery is not enabled in this configuration." in visitor.get("/privacy").text
