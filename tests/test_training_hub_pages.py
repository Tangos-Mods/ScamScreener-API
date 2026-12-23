from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from app.training_hub.core import common, rendering
from app.training_hub.core.access_policies import ACCESS_POLICY_DISABLE_SIGNUP, _access_policies, _set_access_policy
from app.training_hub.core.account_ops import _delete_user_account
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


def test_landing_page_offers_an_export_only_if_it_can_be_emailed(settings: TrainingHubSettings, visitor: TestClient) -> None:
    assert "Once signed in you can delete uploads and your account." in visitor.get("/").text

    with_email = _restarted(visitor, replace(settings, smtp_host="smtp.example.com", smtp_from_email="hub@example.com"))
    assert "export your data by email, or delete uploads and your account." in with_email.get("/").text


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
    assert "0 of 1 case accepted" in response.text


def test_upload_page_does_not_count_cases_a_moderator_rejected_before(
    settings: TrainingHubSettings, member: TestClient, admin: TestClient
) -> None:
    _upload(member, _case("case-a", "hello"))
    _set_case_status(settings, "case-a", "rejected")
    _post(admin, "/admin/cases/rejected/delete")

    mixed = _upload(member, _case("case-a", "hello again"), _case("case-b", "hi")).text
    assert 'data-state="held"' in mixed
    assert "1 of 2 cases accepted" in mixed
    assert "1 skipped because a moderator rejected it before" in mixed
    assert "Thank you!" in mixed

    nothing_new = _upload(member, _case("case-a", "hello once more")).text
    assert 'data-state="held"' in nothing_new
    assert "0 of 1 case accepted" in nothing_new
    assert "Thank you!" not in nothing_new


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
        (b"x" * (1024 * 1024 + 1), 413, "The file is bigger than the limit of 1 MB."),
    ],
    ids=["empty", "broken", "too-big"],
)
def test_upload_page_explains_why_a_file_was_refused(
    member: TestClient, payload: bytes, status_code: int, message: str
) -> None:
    response = _upload(member, payload=payload)

    assert response.status_code == status_code
    assert 'data-state="error"' in response.text
    assert message in response.text
    assert ("This is not a case file from the mod." in response.text) == (status_code == 400)


def test_upload_box_names_the_exact_limit(settings: TrainingHubSettings, member: TestClient) -> None:
    page = _restarted(member, replace(settings, max_upload_bytes=1_500_000)).get("/dashboard").text

    assert 'data-max-bytes="1500000"' in page
    assert "Up to 1.4 MB per file." in page


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard/uploads"])
def test_upload_lists_mark_files_that_were_held_back(
    settings: TrainingHubSettings, member: TestClient, path: str
) -> None:
    _upload(member, _case("case-a", "hello"))
    assert "/dashboard/uploads/1/download" in member.get(path).text
    assert "Held back</span>" not in member.get(path).text

    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )
    _upload(member, _case("case-b", "join discord.gg/x"))
    assert member.get(path).text.count("Held back</span>") == 1


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard/uploads"])
def test_upload_lists_name_unusual_files_on_phones_too(member: TestClient, path: str) -> None:
    csrf_token = member.cookies[CSRF_COOKIE_NAME]
    for number, name in enumerate(["training-cases-v2.jsonl", "from-my-laptop.jsonl"]):
        content = json.dumps(_case(f"case-{number}", "hello")).encode()
        member.post("/dashboard/upload", data={"csrf_token": csrf_token}, files={"training_file": (name, content)})

    page = member.get(path).text
    # Once in the column of wide screens and once below the date, but the usual name only in the column
    assert page.count(">from-my-laptop.jsonl<") == 2
    assert page.count(">training-cases-v2.jsonl<") == 1


def test_a_new_case_shows_its_messages_and_can_be_reviewed(admin: TestClient, member: TestClient) -> None:
    _upload(member, _case("case-a", "free coins", label="safe"))

    page = admin.get("/admin/cases/1").text

    assert "<p>free coins</p>" in page
    chips = [_text(chip).strip() for chip in re.findall(r'<span class="chip .*?</span>', page, re.S)]
    assert chips[:2] == ["Submitted", "Safe"]
    assert [_hidden_fields(form)["action"] for form in _forms(page, "/admin/cases/1/status")] == ["approve", "reject"]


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


def test_error_pages_say_what_to_do(member: TestClient) -> None:
    too_old = member.post("/logout", data={"csrf_token": "from-yesterday"})
    assert too_old.status_code == 403
    assert "This page was open too long" in too_old.text
    assert "Nothing was changed." in too_old.text
    assert "CSRF" not in _text(too_old.text)

    typed_by_hand = member.get("/dashboard/upload")
    assert typed_by_hand.status_code == 405
    assert typed_by_hand.headers["allow"] == "POST"
    assert "This address only works through a button on its page." in typed_by_hand.text


def test_too_many_requests_say_when_it_goes_on(settings: TrainingHubSettings, visitor: TestClient) -> None:
    client = _restarted(visitor, replace(settings, enable_rate_limit=True))
    for _ in range(20):
        assert client.get("/auth/external/github").status_code == 303

    limited = client.get("/auth/external/github")

    assert limited.status_code == 429
    minutes = -(-int(limited.headers["retry-after"]) // 60)
    assert f"It works again in {minutes} minute" in limited.text


def test_unexpected_errors_show_a_page_without_details(settings: TrainingHubSettings) -> None:
    app = create_training_hub_app(settings)

    def broken() -> None:
        raise RuntimeError("secret detail")

    app.add_api_route("/broken", broken)
    app.add_api_route("/api/v1/broken", broken)
    client = TestClient(app, raise_server_exceptions=False)

    page = client.get("/broken")
    assert page.status_code == 500
    assert "Something broke on our side" in page.text
    assert "secret detail" not in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store, max-age=0"

    api = client.get("/api/v1/broken")
    assert (api.status_code, api.text) == (500, "Internal Server Error")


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
    assert common._format_file_size(5 * 1024 * 1024) == "5 MB"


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


def test_every_signed_in_page_names_the_account(member: TestClient) -> None:
    menu = member.get("/account/sessions").text.partition('class="side-user"')[2]

    assert ">mia</strong>" in menu
    assert ">mia@example.com<" in menu


def test_security_page_says_why_the_admin_pages_are_locked(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "admin-mfa-setup" not in admin.get("/account/security").text

    page = _restarted(admin, replace(settings, admin_mfa_required=True)).get("/account/security").text

    assert '/account/security?notice=Complete+MFA+setup#admin-mfa-setup"' in page
    assert 'id="admin-mfa-setup"' in page


def test_confirm_page_comes_before_the_provider(settings: TrainingHubSettings, member: TestClient) -> None:
    _link_client(settings, "7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1e")
    member = _restarted(member, replace(settings, github_oauth_client_id="id", github_oauth_client_secret="secret"))

    question = _question(member.get("/account/clients").text, "/account/clients/1/unlink")
    assert "Unlink client 7d0f8e2b?" in question
    assert ">Unlink</button>" in question

    # A form may not lead on to another site, form-action 'self' counts for its redirects too
    assert _post(member, "/account/clients/1/unlink").headers["location"] == "/account/confirm"
    page = member.get("/account/confirm")
    assert page.status_code == 200
    assert "<h1>Unlink this client</h1>" in page.text
    assert "Client ID: 7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1e" in page.text
    assert 'href="/account/confirm/external/github"' in page.text
    assert '<a class="btn btn-soft" href="/account/clients">' in page.text


def test_a_client_that_cannot_be_linked_is_named_before_the_provider(
    settings: TrainingHubSettings, member: TestClient, admin: TestClient
) -> None:
    mine, theirs, unknown = (f"7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1{end}" for end in "abc")
    _link_client(settings, mine)
    _link_client(settings, theirs)
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE client_identities SET linked_user_id = 2 WHERE normalized_client_id = ?", (theirs,))
        connection.commit()

    refused = _post(member, "/account/clients/link", client_id=unknown)
    assert refused.status_code == 404
    assert "Client ID is unknown. Upload once from the mod before linking it here." in refused.text
    assert f'value="{unknown}"' in refused.text

    taken = _post(member, "/account/clients/link", client_id=theirs)
    assert taken.status_code == 409
    assert "Client ID is already linked to another account." in taken.text

    known = _post(member, "/account/clients/link", client_id=mine.upper())
    assert known.status_code == 409
    assert "Client ID is already linked to your account." in known.text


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


def test_questions_have_a_name_and_errors_belong_to_their_field(member: TestClient) -> None:
    _upload(member, _case("case-a", "hello"))

    assert 'role="group" aria-label="Delete upload 1?"' in member.get("/dashboard/uploads").text
    assert 'role="group" aria-label="Delete your account?"' in member.get("/account/privacy").text

    refused = _post(member, "/account/privacy/data/purge", confirmation="erase it").text
    assert refused.count('aria-invalid="true" aria-describedby="question-error"') == 1
    assert refused.count('id="question-error"') == 1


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


def _set_case_status(settings: TrainingHubSettings, case_id: str, status: str) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE training_cases SET status = ? WHERE case_id = ?", (status, case_id))
        connection.commit()


def _log_action(settings: TrainingHubSettings, action: str, times: int) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        for _ in range(times):
            connection.execute(
                "INSERT INTO audit_logs (created_at, action, details) VALUES (?, ?, '')",
                (common._now_utc_iso(), action),
            )
        connection.commit()


def _add_run(settings: TrainingHubSettings, status: str) -> int:
    with sqlite3.connect(settings.database_path) as connection:
        run_id = connection.execute(
            """
            INSERT INTO training_runs (
                created_at, started_by_user_id, upload_count, case_count, status, command, bundle_path, output_log
            ) VALUES ('2026-12-21T04:10:00Z', 1, 9, 1597, ?, '', 'bundle.jsonl', '')
            """,
            (status,),
        ).lastrowid
        connection.commit()
    return int(run_id)


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def test_admin_overview_starts_with_the_cases_that_wait(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "Nothing is waiting for review" in admin.get("/admin").text

    _upload(admin, _case("case-a", "one"), _case("case-b", "two"), _case("case-c", "three"), _case("case-d", "four"))
    _set_case_status(settings, "case-a", "approved")
    _set_case_status(settings, "case-b", "rejected")
    page = admin.get("/admin").text

    assert "2 cases are waiting for review" in page
    assert 'href="/admin/cases?status=submitted"' in page

    _set_case_status(settings, "case-c", "approved")
    assert "1 case is waiting for review" in admin.get("/admin").text


def test_admin_overview_warns_about_failed_sign_ins(settings: TrainingHubSettings, admin: TestClient) -> None:
    _log_action(settings, "auth.login.failed", settings.security_alert_failed_login_threshold - 1)
    _log_action(settings, "auth.password.reset.requested", 1)
    page = _text(admin.get("/admin").text)
    assert "All quiet" in page
    assert "9 failed sign-ins, 0 failed MFA checks and 1 password reset from the last 15 minutes" in page

    _log_action(settings, "auth.login.locked", 1)
    page = _text(admin.get("/admin").text)
    assert "All quiet" not in page
    assert "Many failed sign-ins" in page
    assert "10 failed sign-ins, 0 failed MFA checks and 1 password reset from the last 15 minutes" in page


def test_admin_overview_offers_the_quarantine_only_when_it_holds_cases(
    settings: TrainingHubSettings, admin: TestClient
) -> None:
    assert "/admin/quarantine/bundle" not in admin.get("/admin").text

    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )
    _upload(admin, _case("case-a", "hello"), _case("case-b", "join discord.gg/x"))
    page = admin.get("/admin").text

    assert 'href="/admin/quarantine/bundle"' in page
    assert "1 case in 1 file" in _text(page)
    assert admin.get("/admin/quarantine/bundle").status_code == 200


def test_admin_overview_says_what_the_retention_run_deletes(settings: TrainingHubSettings) -> None:
    days = {
        "uploads": 361,
        "bundles": 362,
        "audit_logs": 183,
        "backups": 34,
        "sessions": 35,
        "password_reset": 6,
        "rate_limit": 8,
    }
    admin = _signed_in(
        replace(settings, **{f"retention_{name}_days": count for name, count in days.items()}),
        username="boss",
        is_admin=True,
    )

    form = re.search(r'<form method="post" action="/admin/retention/run".*?</form>', admin.get("/admin").text, re.S)

    assert form
    assert re.findall(r"(\d+) days", form.group()) == [str(count) for count in days.values()]


@pytest.mark.parametrize("action", ["/admin/train", "/admin/retention/run", "/admin/cases/rejected/delete"])
def test_admin_overview_actions_answer_with_the_overview(admin: TestClient, action: str) -> None:
    page = admin.get("/admin").text
    token = re.search(rf'action="{action}".*?name="csrf_token" value="([^"]+)"', page, re.S)
    assert token

    response = admin.post(action, data={"csrf_token": token.group(1)})

    assert response.status_code == 200
    assert "<h1>Admin overview</h1>" in response.text
    assert 'class="notice' in response.text


def test_run_list_offers_a_download_only_for_built_bundles(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "No bundles yet" in admin.get("/admin/runs").text

    ready, failed, unknown = (_add_run(settings, status) for status in ["prepared", "failed", "<queued>"])
    page = admin.get("/admin/runs").text

    assert f'href="/admin/runs/{ready}/bundle"' in page
    assert f'href="/admin/runs/{failed}/bundle"' not in page
    assert "&lt;queued&gt;" in page
    assert "<queued>" not in page
    assert f"No. {unknown}" in page
    assert all(text in _text(page) for text in ["Ready", "Failed", "1,597", "21 Dec 2026, 04:10", "boss"])


def test_statistics_split_all_cases_by_review_state(settings: TrainingHubSettings, admin: TestClient) -> None:
    empty = admin.get("/admin/analytics/statistics").text
    assert "No cases yet" in empty
    assert 'class="split-bar"' not in empty

    _upload(admin, _case("case-a", "one"), _case("case-b", "two"), _case("case-c", "three"), _case("case-d", "four"))
    _set_case_status(settings, "case-a", "approved")
    page = admin.get("/admin/analytics/statistics").text

    split = re.search(r'<div class="split-bar".*?</div>', page, re.S)
    assert split
    assert re.findall(r'<svg class="part-(\w+)" width="([\d.]+)%"', split.group()) == [
        ("waiting", "75.0"),
        ("approved", "25.0"),
    ]
    legend = _text(re.search(r'<ul class="facts".*?</ul>', page, re.S).group())
    assert re.findall(r"(Waiting|Approved|Rejected) (\d+)% (\d+)", legend) == [
        ("Waiting", "75", "3"),
        ("Approved", "25", "1"),
        ("Rejected", "0", "0"),
    ]


def test_live_metrics_page_has_everything_the_script_looks_for(admin: TestClient) -> None:
    admin.get("/api/v1/nothing<here>", headers={"user-agent": "curl/8"})
    page = admin.get("/admin/analytics/metrics").text
    script = (SITES.parent / "js" / "admin-live-metrics.js").read_text(encoding="utf-8")

    ids = set(re.findall(r'(?:getElementById|field)\("([^"]+)"\)', script))
    assert {"live-api-metrics", "live-endpoint-rows", "live-total-10s", "players-coalesced-waiters"} <= ids
    assert [name for name in sorted(ids) if page.count(f'id="{name}"') != 1] == []

    roles = set(re.findall(r'data-role="(\w+)"', page))
    assert {"endpoint", "agent", "requestsLast10s", "requestsLast60s", "requestsToday", "totalSinceStart"} <= roles

    rows = re.search(r'<tbody id="live-endpoint-rows">.*?</tbody>', page, re.S).group()
    assert "nothing&lt;here&gt;" in rows
    assert "curl" in rows
    assert re.search(r"<noscript[^>]*>Live updates need JavaScript", page)
    assert re.search(r'<script src="/js/admin-live-metrics\.js\?v=[0-9a-f]{10}" defer></script>', page)


def test_live_metrics_page_shows_failed_sign_ins_and_the_monitoring_addresses(
    settings: TrainingHubSettings, admin: TestClient
) -> None:
    _log_action(settings, "auth.login.failed", 2)
    page = admin.get("/admin/analytics/metrics").text
    assert "Checks No alerts Audit log, last 15 minutes. Failed sign-ins 2" in _text(page)
    assert "Failed MFA checks 0 Password resets 0" in _text(page)
    assert 'href="/api/v1/health"' in page
    assert 'href="/api/v1/metrics"' in page

    _log_action(settings, "auth.mfa.failed", settings.security_alert_mfa_failed_threshold)
    assert "Checks Alert Audit log" in _text(admin.get("/admin/analytics/metrics").text)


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


def test_user_list_names_the_roles(admin: TestClient, member: TestClient) -> None:
    rows = re.findall(r'<th scope="row">(\w+).*?<span class="chip .*?</svg>(\w+)', admin.get("/admin/users").text, re.S)

    assert dict(rows) == {"boss": "Admin", "mia": "Member"}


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

    for page in ("/admin", "/admin/system"):
        (form,) = _forms(admin.get(page).text, "/admin/retention/run")
        assert dict(re.findall(r"<dt>([^<]+)</dt><dd>(\d+ days?)</dd>", form)) == {
            "Uploaded files": "1 day",
            "Training runs and bundles": "22 days",
            "Audit log entries": "33 days",
            "Ended sessions": "44 days",
            "Backup files on the server": "55 days",
            "Codes and links for signing in": "66 days",
            "Counters for rate limits": "77 days",
        }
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
