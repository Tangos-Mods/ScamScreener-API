"""Anybody with a GitHub account may get in, so an account must not reach what belongs to others."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core.account_ops import _unlink_client_identity_from_user
from app.training_hub.core.pipeline import _run_training_pipeline
from app.training_hub.core.upload_workflow import _accept_training_upload

from tests.training_hub_support import Hub, case_payload, confirm_admin, csrf_token, encode_cases, hub  # noqa: F401

SAME_ORIGIN = {"Origin": "http://testserver"}
SECRET = "only alice and the admins may read this"


@pytest.fixture
def filled(hub: Hub) -> Hub:  # noqa: F811
    """One upload, case, client, session, rule and training run that do not belong to the member mallory."""
    owner, alice = hub.add_user("owner", admin=True), hub.add_user("alice")
    for client_id, user_id in (("", alice), ("client-1", None)):
        _accept_training_upload(
            hub.settings,
            payload=encode_cases(case_payload(f"case{client_id}", SECRET)),
            original_name="cases.jsonl",
            source_ip="192.0.2.1",
            user_agent="test",
            user_id=user_id,
            client_id=client_id or None,
        )
    hub.execute("UPDATE client_identities SET linked_user_id = ?", (alice,))
    hub.execute("UPDATE training_cases SET status = 'approved'")
    assert _run_training_pipeline(hub.settings, owner)["status"] == "prepared"
    hub.login(TestClient(hub.create_app()), alice)
    return hub


def _rows(hub: Hub) -> dict[str, list]:  # noqa: F811
    tables = ("users", "uploads", "training_cases", "client_identities", "training_runs", "content_scrub_rules", "access_policies")
    return {table: hub.rows(f"SELECT * FROM {table}") for table in tables}


def test_admins_confirm_before_they_download_what_others_sent(filled: Hub) -> None:
    client = TestClient(filled.create_app(), follow_redirects=False)
    filled.login(client, filled.scalar("SELECT id FROM users WHERE username = 'owner'"))
    path = f"/dashboard/uploads/{filled.scalar('SELECT MIN(id) FROM uploads')}/download"

    assert client.get(path).headers["location"] == "/account/confirm"
    confirm_admin(filled.settings, client)
    assert SECRET in client.get(path).text


@pytest.mark.parametrize("signed_in", [True, False])
def test_admin_pages_and_actions_are_closed_to_everybody_else(filled: Hub, signed_in: bool) -> None:
    app = filled.create_app()
    client = TestClient(app, follow_redirects=False)
    if signed_in:
        filled.login(client, filled.add_user("mallory"))
    form = {
        "csrf_token": csrf_token(client),
        "policy_key": "disable_signup",
        "enabled": "1",
        "confirm_delete": "yes",
        "status": "rejected",
        "label": "safe",
        "case_ids": "1",
        "pattern_text": "x",
        "match_mode": "contains",
    }
    before = _rows(filled)
    routes = [route for route in app.routes if str(getattr(route, "path", "")).startswith("/admin")]
    assert len(routes) >= 20

    for route in routes:
        path = re.sub(r"[{][a-z_]+[}]", "1", route.path)
        for method in route.methods:
            files = {"backup_file": ("backup.tar.gz", b"x")} if path.endswith("/restore") else None
            options = {} if method in ("GET", "HEAD") else {"data": form, "files": files, "headers": SAME_ORIGIN}
            response = client.request(method, path, **options)
            assert response.status_code in (303, 403), (method, path, response.status_code)
            if response.status_code == 303:
                assert response.headers["location"].startswith("/login"), (method, path)
            assert SECRET not in response.text

    assert _rows(filled) == before


def test_members_only_reach_their_own_uploads_sessions_and_clients(filled: Hub) -> None:
    client = TestClient(filled.create_app(), follow_redirects=False)
    mallory = filled.add_user("mallory")
    filled.login(client, mallory)
    before = _rows(filled)
    form = {"csrf_token": csrf_token(client)}

    for upload in filled.rows("SELECT id FROM uploads"):
        path = f"/dashboard/uploads/{upload['id']}"
        assert client.get(f"{path}/download").status_code == 403
        assert client.post(f"{path}/delete", data=form, headers=SAME_ORIGIN).status_code == 404
    (alices_session,) = filled.rows("SELECT id FROM sessions WHERE user_id = 2")
    client.post(f"/account/sessions/{alices_session['id']}/revoke", data=form, headers=SAME_ORIGIN)
    client.post("/account/sessions/revoke-others", data=form, headers=SAME_ORIGIN)
    assert filled.scalar("SELECT revoked_at FROM sessions WHERE id = ?", (alices_session["id"],)) is None
    # The owner is checked after the confirmation, and until then the page does not name the client.
    client.post("/account/clients/1/unlink", data=form, headers=SAME_ORIGIN)
    assert "client-1" not in client.get("/account/confirm").text
    assert _unlink_client_identity_from_user(filled.settings.database_path, mallory, 1)["status_code"] == 404

    for path in ("/dashboard", "/dashboard/uploads", "/account/sessions", "/account/clients", "/account/privacy", "/account/security"):
        page = client.get(path)
        assert page.status_code == 200
        assert not re.search(f"{SECRET}|alice|client-1", page.text), path
    assert _rows(filled) == before
