"""Every page loads the data it shows, all of it, and nothing for other pages."""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jinja2 import StrictUndefined

from app.training_hub.core.admin_ops import _admin_users
from app.training_hub.core.training_data import _user_upload_summary, _user_uploads
from app.training_hub.infra import db as sqlite3

from tests.training_hub_support import Hub, hub  # noqa: F401

NOW = "2026-01-02T03:04:05Z"
USER_PAGES = (
    "/dashboard",
    "/dashboard/uploads",
    "/account/security",
    "/account/sessions",
    "/account/clients",
    "/account/privacy",
)
ADMIN_PAGES = (
    "/admin",
    "/admin/users",
    "/admin/cases",
    "/admin/cases?filter=status:submitted&sort_by=case_id&sort_dir=asc",
    "/admin/runs",
    "/admin/system",
    "/admin/scrub-rules",
    "/admin/analytics",
    "/admin/analytics/statistics",
    "/admin/analytics/metrics",
)


def _add_upload(hub: Hub, user_id: int | None, client_id: int | None, case_count: int, status: str = "accepted") -> int:
    number = hub.scalar("SELECT COUNT(*) FROM uploads")
    hub.execute(
        """
        INSERT INTO uploads (
            created_at, user_id, client_identity_id, original_file_name, stored_path, payload_sha256, case_count,
            size_bytes, status, source_ip, user_agent
        ) VALUES (?, ?, ?, ?, '', ?, ?, 1, ?, '192.0.2.1', 'agent')
        """,
        (f"2026-01-02T03:04:{number:02d}Z", user_id, client_id, f"upload-{number}.jsonl", f"{number:064d}", case_count, status),
    )
    return int(hub.scalar("SELECT MAX(id) FROM uploads"))


def _add_client(hub: Hub, name: str, user_id: int | None) -> int:
    hub.execute(
        """
        INSERT INTO client_identities (normalized_client_id, created_at, last_seen_at, linked_user_id, linked_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (name, NOW, NOW, user_id, NOW if user_id else None),
    )
    return int(hub.scalar("SELECT id FROM client_identities WHERE normalized_client_id = ?", (name,)))


def _add_cases(hub: Hub, count: int, upload_id: int, content_deleted_at: str | None = None) -> None:
    first = int(hub.scalar("SELECT COUNT(*) FROM training_cases"))
    for number in range(first, first + count):
        hub.execute(
            """
            INSERT INTO training_cases (
                case_id, created_at, updated_at, source_upload_id, status, label, outcome, tag_ids_json, payload_json,
                content_deleted_at
            ) VALUES (?, ?, ?, ?, 'submitted', 'risk', 'REVIEW', '[]', '{}', ?)
            """,
            (f"case-{number}", NOW, NOW, upload_id, content_deleted_at),
        )


def _summary_number(page: str, label: str) -> int:
    match = re.search(rf'<p class="summary-panel-label">{label}[^<]*</p>\s*<strong class="summary-metric">(\d+)</strong>', page)
    assert match, label
    return int(match.group(1))


@pytest.fixture
def filled(hub: Hub) -> Hub:
    owner, alice = hub.add_user("owner", admin=True), hub.add_user("alice")
    linked = _add_client(hub, "11111111-1111-1111-1111-111111111111", alice)
    unlinked = _add_client(hub, "22222222-2222-2222-2222-222222222222", None)
    _add_upload(hub, alice, None, 3)
    _add_upload(hub, None, linked, 5)
    both = _add_upload(hub, alice, linked, 7)
    _add_upload(hub, None, unlinked, 11)
    _add_upload(hub, owner, None, 13, status="rejected")
    _add_cases(hub, 2, both)
    hub.execute(
        """
        INSERT INTO training_runs (
            created_at, started_by_user_id, upload_count, case_count, status, command, bundle_path, output_log
        ) VALUES (?, ?, 1, 2, 'completed', '', '', '')
        """,
        (NOW, owner),
    )
    hub.execute(
        """
        INSERT INTO audit_logs (created_at, actor_user_id, action, target_type, target_id, details, source_ip, user_agent)
        VALUES (?, ?, 'user.role', 'user', ?, 'changed', '', '')
        """,
        (NOW, owner, alice),
    )
    return hub


@pytest.mark.parametrize("pages, name", [(USER_PAGES, "alice"), (USER_PAGES + ADMIN_PAGES, "owner")])
def test_no_page_uses_a_value_that_is_not_loaded(filled: Hub, pages: tuple[str, ...], name: str) -> None:
    app = filled.create_app()
    app.state.templates.env.undefined = StrictUndefined
    client = TestClient(app)
    filled.login(client, filled.scalar("SELECT id FROM users WHERE username = ?", (name,)))

    for page in pages:
        assert client.get(page).status_code == 200, page


def test_user_list_counts_every_upload_once(filled: Hub) -> None:
    filled.add_user("bob")

    counts = {
        row["username"]: (int(row["upload_count"]), int(row["case_count"])) for row in _admin_users(filled.settings.database_path)
    }

    assert counts == {"owner": (1, 13), "alice": (3, 15), "bob": (0, 0)}


def test_dashboard_summary_matches_the_list_of_uploads(filled: Hub) -> None:
    path, alice = filled.settings.database_path, filled.scalar("SELECT id FROM users WHERE username = 'alice'")
    _add_upload(filled, alice, None, 100, status="rejected")
    for _ in range(4):
        _add_upload(filled, alice, None, 1)

    summary, uploads = _user_upload_summary(path, alice), _user_uploads(path, alice)

    assert summary["upload_count"] == len(uploads) == 8
    assert summary["accepted_case_count"] == 3 + 5 + 7 + 4
    assert [row["id"] for row in summary["recent_uploads"]] == [row["id"] for row in uploads[:5]]


def test_dashboard_without_uploads_shows_zeros(hub: Hub) -> None:
    assert _user_upload_summary(hub.settings.database_path, hub.add_user("bob")) == {
        "upload_count": 0,
        "accepted_case_count": 0,
        "recent_uploads": [],
    }


def test_overview_shows_the_length_of_the_other_lists(filled: Hub) -> None:
    client = TestClient(filled.create_app())
    filled.login(client, filled.scalar("SELECT id FROM users WHERE username = 'owner'"))
    upload = filled.scalar("SELECT MIN(id) FROM uploads")
    _add_cases(filled, 3, upload, content_deleted_at=NOW)
    page = client.get("/admin").text
    assert _summary_number(page, "Cases") == 2
    assert _summary_number(page, "Users") == 2

    _add_cases(filled, 205, upload)

    assert _summary_number(client.get("/admin").text, "Cases") == 200
    assert len(re.findall(r'href="/admin/cases/\d+"', client.get("/admin/cases").text)) == 200


def test_pages_do_not_load_the_data_of_other_pages(filled: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(filled.create_app())
    filled.login(client, filled.scalar("SELECT id FROM users WHERE username = 'owner'"))
    statements: list[str] = []
    original = sqlite3._ConnectionWrapper.execute

    def _execute(self: Any, sql: str, *args: Any) -> Any:
        statements.append(sql)
        return original(self, sql, *args)

    monkeypatch.setattr(sqlite3._ConnectionWrapper, "execute", _execute)
    expected = {
        "/admin/runs": {"training_runs"},
        "/admin/system": {"audit_logs"},
        "/admin/scrub-rules": {"content_scrub_rules"},
        "/admin/cases": {"training_cases", "uploads"},
        "/admin/users": {"uploads", "client_identities", "access_policies"},
        "/admin/analytics": set(),
        "/account/sessions": set(),
        "/css/training-hub.css": set(),
    }

    for page, tables in expected.items():
        statements.clear()
        response = client.get(page)
        assert response.status_code == 200
        used = set(re.findall(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+(\w+)", "\n".join(statements)))
        assert used - {"sessions", "users"} == tables, page
    assert statements == [] and "set-cookie" not in response.headers
