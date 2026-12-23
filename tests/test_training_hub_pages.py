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
