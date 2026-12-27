"""Sign-in with an external provider, confirmation of account actions, and sessions."""

from __future__ import annotations

import html
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.training_hub.core import external_auth
from app.training_hub.core.access_policies import (
    ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN,
    ACCESS_POLICY_DISABLE_SIGNUP,
    _set_access_policy,
)
from app.training_hub.core.external_auth import ExternalAuthProfile, _upsert_external_identity_user

from tests.training_hub_support import Hub, csrf_token, hub  # noqa: F401

SAME_ORIGIN = {"Origin": "http://testserver"}
_NO_LONGER_VALID = "This sign-in is no longer valid. Please start again."


class Provider:
    """Answers the hub's requests to GitHub with the person who is signed in there."""

    def __init__(self) -> None:
        self.github = {"id": 1001, "login": "Owner", "name": "Owner"}

    def person(self, name: str, number: int) -> None:
        self.github = {"id": number, "login": name, "name": name}

    def get_json(self, url: str, *, headers: dict[str, str] | None = None) -> Any:
        assert url == "https://api.github.com/user"
        return self.github

    def post_form_json(self, url: str, *, data: dict[str, str], headers=None) -> dict[str, Any]:
        assert data["code"] == "code"
        return {"access_token": "token", "token_type": "bearer"}


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Provider:
    fake = Provider()
    monkeypatch.setattr(external_auth, "_http_get_json", fake.get_json)
    monkeypatch.setattr(external_auth, "_http_post_form_json", fake.post_form_json)
    return fake


def next_page(response) -> str:
    match = re.search(r'http-equiv="refresh" content="0;url=([^"]*)"', response.text)
    assert match is not None, (response.status_code, response.headers.get("location"))
    return html.unescape(match.group(1))


def begin(client: TestClient, name: str = "github", *, next_path: str | None = None) -> str:
    """Start a sign-in and return its state."""
    response = client.get(
        f"/auth/external/{name}", params={} if next_path is None else {"next": next_path}, follow_redirects=False
    )
    assert response.status_code == 303, response.text
    return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]


def finish(client: TestClient, state: str, name: str = "github", *, code: str = "code"):
    return client.get(f"/auth/external/{name}/callback", params={"state": state, "code": code}, follow_redirects=False)


def sign_in(client: TestClient, name: str = "github"):
    return finish(client, begin(client, name), name)


def login_error(response) -> str:
    assert response.status_code == 303, response.text
    target = urlsplit(response.headers["location"])
    assert target.path == "/login"
    return parse_qs(target.query)["error"][0]


def audit_actions(hub: Hub) -> list[str]:
    return [row["action"] for row in hub.rows("SELECT action FROM audit_logs ORDER BY id")]


def set_signup(hub: Hub, *, open_to_all: bool) -> None:
    _set_access_policy(
        hub.settings.database_path, policy_key=ACCESS_POLICY_DISABLE_SIGNUP, enabled=not open_to_all, actor_user_id=None
    )


def test_first_sign_in_creates_the_account_and_a_session(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    response = sign_in(client)
    # A redirect would arrive without the SameSite=Strict cookie, because the visit began at the provider.
    assert response.status_code == 200
    assert next_page(response) == "/dashboard"
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert client.get("/dashboard", follow_redirects=False).status_code == 200
    assert audit_actions(hub) == ["auth.external.login.success"]


def test_an_account_consists_of_the_number_and_the_name(hub: Hub, provider: Provider) -> None:
    provider.github |= {"email": "owner@example.com", "bio": "secret bio", "avatar_url": "https://avatars.example/1"}
    client = TestClient(hub.create_app(), headers={"User-Agent": "Secret Browser"})
    target = client.get("/auth/external/github", follow_redirects=False).headers["location"]
    asked = parse_qs(urlsplit(target).query)
    # Without a scope GitHub only shows the public profile, and the consent page asks for nothing more.
    assert "scope" not in asked
    finish(client, asked["state"][0])

    (user,) = hub.rows("SELECT * FROM users")
    assert {key: value for key, value in user.items() if value} == {
        "id": user["id"], "created_at": user["created_at"], "username": "owner", "is_admin": 1
    }
    (identity,) = hub.rows("SELECT * FROM external_identities")
    assert (identity["subject"], identity["username"]) == ("1001", "owner")
    stored = {table: str(hub.rows(f"SELECT * FROM {table}")) for table in ("external_identities", "sessions", "external_auth_states")}
    for table, content in stored.items():
        assert not re.search("example|secret|testclient", content, re.I), table


def test_everybody_with_a_github_account_gets_in_once_signup_is_open(hub: Hub, provider: Provider) -> None:
    boss = hub.add_user("boss", admin=True)
    app = hub.with_settings(github_oauth_allowed_logins=("*",)).create_app()
    assert "Use your GitHub account to sign in." in TestClient(app).get("/login").text
    provider.person("somebody", 2002)
    # Nobody has touched the switch yet.
    assert login_error(sign_in(TestClient(app))) == "New accounts cannot be created at the moment."
    admin = TestClient(app)
    hub.login(admin, boss)
    assert 'name="enabled" value="0"' in admin.get("/admin/users").text

    set_signup(hub, open_to_all=True)
    assert next_page(sign_in(TestClient(app))) == "/dashboard"
    assert hub.rows("SELECT username, is_admin FROM users ORDER BY id") == [
        {"username": "boss", "is_admin": 1},
        {"username": "somebody", "is_admin": 0},
    ]

    set_signup(hub, open_to_all=False)
    assert next_page(sign_in(TestClient(app))) == "/dashboard"
    provider.person("late", 3003)
    assert login_error(sign_in(TestClient(app))) == "New accounts cannot be created at the moment."
    assert hub.scalar("SELECT COUNT(*) FROM users") == 2


def test_cancelled_sign_in_says_so(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    response = finish(client, begin(client), code="")
    assert "The sign-in was not completed." in client.get(response.headers["location"]).text
    assert hub.scalar("SELECT COUNT(*) FROM users") == 0


def test_sign_in_returns_to_the_requested_page(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    assert next_page(finish(client, begin(client, next_path="/admin/cases?status=review&x=\"'><b>"))) == (
        "/admin/cases?status=review&x=%22'%3E%3Cb%3E"
    )


@pytest.mark.parametrize(
    "target", ["https://evil.example", "//evil.example", "/\\evil.example", "/\t/evil.example", "javascript:alert(1)", ""]
)
def test_sign_in_never_leaves_the_site(hub: Hub, provider: Provider, target: str) -> None:
    client = TestClient(hub.create_app())
    assert next_page(finish(client, begin(client, next_path=target))) == "/dashboard"


def test_callback_belongs_to_the_browser_that_started_it(hub: Hub, provider: Provider) -> None:
    app = hub.create_app()
    first, second = TestClient(app), TestClient(app)
    state = begin(first)

    response = finish(second, state)
    assert login_error(response) == _NO_LONGER_VALID
    assert SESSION_COOKIE_NAME not in second.cookies
    begin(second)
    assert login_error(finish(second, state)) == _NO_LONGER_VALID
    # Somebody else's attempt does not use up the state.
    assert next_page(finish(first, state)) == "/dashboard"


def test_two_tabs_can_sign_in_side_by_side(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    first, second = begin(client), begin(client)
    assert next_page(finish(client, first)) == "/dashboard"
    assert next_page(finish(client, second)) == "/dashboard"


def test_state_works_once_even_in_parallel(hub: Hub, provider: Provider) -> None:
    app = hub.create_app()
    client = TestClient(app)
    state = begin(client)
    cookies = dict(client.cookies)
    barrier = threading.Barrier(6)

    def _finish(_: int) -> int:
        other = TestClient(app, cookies=cookies)
        barrier.wait()
        return finish(other, state).status_code

    with ThreadPoolExecutor(6) as pool:
        statuses = sorted(pool.map(_finish, range(6)))
    assert statuses == [200, 303, 303, 303, 303, 303]
    assert hub.scalar("SELECT COUNT(*) FROM sessions") == 1


def test_expired_state_is_refused(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    state = begin(client)
    hub.execute("UPDATE external_auth_states SET expires_at = '2020-01-01T00:00:00Z'")
    assert login_error(finish(client, state)) == "This sign-in took longer than 10 minutes. Please start again."
    assert login_error(finish(client, state)) == _NO_LONGER_VALID


# --- who may sign in ----------------------------------------------------------------------------------------------


def test_failed_sign_ins_are_recorded_and_the_overview_warns_about_many(hub: Hub, provider: Provider) -> None:
    app = hub.with_settings(security_alert_failed_login_threshold=3).create_app()
    admin, stranger = TestClient(app), TestClient(app)
    hub.login(admin, hub.add_user("boss", admin=True))

    provider.person("stranger", 2002)
    refused = sign_in(stranger)

    assert "This GitHub account is not allowed to sign in." in stranger.get(refused.headers["location"]).text
    assert hub.rows("SELECT action, actor_user_id, target_type, details, source_ip FROM audit_logs") == [
        {
            "action": "auth.login.failed",
            "actor_user_id": None,
            "target_type": "user",
            "details": "Refused GitHub sign-in: This GitHub account is not allowed to sign in.",
            "source_ip": "testclient",
        }
    ]
    assert "All quiet" in admin.get("/admin").text

    for _ in range(5):
        finish(stranger, "unknown")
    # Anybody can cause these entries, so one address gets no more than the warning needs.
    assert audit_actions(hub) == ["auth.login.failed"] * 3 + ["security.alert.raised"]
    assert "Many failed sign-ins" in admin.get("/admin").text


def test_blocked_members_read_who_can_sign_in(hub: Hub, provider: Provider) -> None:
    hub.add_user("boss", admin=True)
    _set_access_policy(
        hub.settings.database_path, policy_key=ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN, enabled=True, actor_user_id=None
    )
    client = TestClient(hub.with_settings(github_oauth_allowed_logins=("member",)).create_app())
    provider.person("member", 2002)

    refused = sign_in(client)

    assert "Only admins can sign in at the moment." in client.get(refused.headers["location"]).text


@pytest.mark.parametrize("setting", ["switch", "closed", "invite"])
def test_closed_signup_keeps_new_people_out(hub: Hub, provider: Provider, setting: str) -> None:
    hub.add_user("member")
    if setting == "switch":
        set_signup(hub, open_to_all=False)
        site = hub.with_settings(github_oauth_allowed_logins=("owner", "member", "newcomer"))
    else:
        site = hub.with_settings(github_oauth_allowed_logins=("owner", "member", "newcomer"), registration_mode=setting)
    client = TestClient(site.create_app())

    provider.person("newcomer", 3003)
    assert login_error(sign_in(client)) == "New accounts cannot be created at the moment."
    assert hub.scalar("SELECT COUNT(*) FROM users") == 1

    provider.github = {"id": "subject-member", "login": "member"}
    assert next_page(sign_in(client)) == "/dashboard"
    # The operator named this person, so a closed signup must not lock out the first admin.
    other = TestClient(site.create_app())
    provider.person("owner", 1001)
    assert next_page(sign_in(other)) == "/dashboard"
    # A switch could not open what the server settings keep closed.
    assert ('value="disable_signup"' in other.get("/admin/users").text) == (setting == "switch")


def test_disabled_login_ends_sessions_and_creates_no_accounts(hub: Hub, provider: Provider) -> None:
    site = hub.with_settings(github_oauth_allowed_logins=("owner", "member", "newcomer"))
    app = site.create_app()
    owner_id, member_id = hub.add_user("owner", admin=True), hub.add_user("member")
    owner, member = TestClient(app), TestClient(app)
    hub.login(owner, owner_id)
    hub.login(member, member_id)

    response = owner.post(
        "/admin/users/access-policy",
        data={"policy_key": "disable_login_non_admin", "enabled": "1", "csrf_token": csrf_token(owner)},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 200
    assert member.get("/dashboard", follow_redirects=False).headers["location"] == "/login"
    assert owner.get("/dashboard", follow_redirects=False).status_code == 200

    visitor = TestClient(app)
    provider.github = {"id": "subject-member", "login": "member"}
    assert login_error(sign_in(visitor)) == "Only admins can sign in at the moment."
    provider.person("newcomer", 3003)
    assert login_error(sign_in(visitor)) == "Only admins can sign in at the moment."
    assert hub.scalar("SELECT COUNT(*) FROM users") == 2


def test_the_admin_is_recognised_by_the_number_and_not_by_the_name(hub: Hub, provider: Provider) -> None:
    set_signup(hub, open_to_all=True)
    app = hub.with_settings(github_oauth_allowed_logins=("*",)).create_app()
    provider.person("owner", 6006)  # Took the name after the admin had renamed the account.
    assert next_page(sign_in(TestClient(app))) == "/dashboard"
    provider.person("renamed", 1001)
    assert next_page(sign_in(TestClient(app))) == "/dashboard"
    provider.person("owner", 6006)
    assert next_page(sign_in(TestClient(app))) == "/dashboard"

    assert hub.rows("SELECT username, is_admin FROM users ORDER BY id") == [
        {"username": "owner", "is_admin": 0},
        {"username": "renamed", "is_admin": 1},
    ]


def test_admins_are_exactly_the_people_in_the_server_settings(hub: Hub, provider: Provider) -> None:
    def _site(*admin_subjects: str) -> TestClient:
        site = hub.with_settings(github_oauth_allowed_logins=("owner", "friend"), admin_subjects=set(admin_subjects))
        return TestClient(site.create_app())

    def _admins() -> list[str]:
        return [row["username"] for row in hub.rows("SELECT username FROM users WHERE is_admin = 1 ORDER BY id")]

    with _site("1001") as owner:
        sign_in(owner)
        assert owner.get("/admin", follow_redirects=False).status_code == 200
    provider.person("friend", 2002)
    with _site("1001") as friend:
        sign_in(friend)
        assert _admins() == ["owner"]

    # The change counts from the start on, and older sessions do not carry the old role on.
    with _site("2002"):
        assert _admins() == ["friend"]
        assert hub.scalar("SELECT COUNT(*) FROM sessions WHERE revoked_at IS NULL") == 0

    # Whoever becomes admin in the database is none after the next sign-in.
    hub.execute("UPDATE users SET is_admin = 1")
    provider.person("owner", 1001)
    sign_in(_site("2002"))
    assert _admins() == ["friend"]


def test_sign_ins_leave_no_time_with_the_account(hub: Hub, provider: Provider) -> None:
    app = hub.with_settings(github_oauth_allowed_logins=("owner",)).create_app()
    sign_in(TestClient(app))
    hub.execute("UPDATE external_identities SET created_at = '2026-01-01', updated_at = '2026-01-01'")
    before = hub.rows("SELECT * FROM users") + hub.rows("SELECT * FROM external_identities")

    assert next_page(sign_in(TestClient(app))) == "/dashboard"

    assert hub.rows("SELECT * FROM users") + hub.rows("SELECT * FROM external_identities") == before


def test_parallel_first_sign_ins_create_one_admin(hub: Hub) -> None:
    settings = hub.with_settings(admin_subjects=set()).settings
    profiles = [
        ExternalAuthProfile("github", "https://github.com", str(i // 2), f"user{i // 2}")
        for i in range(8)
    ]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda profile: _upsert_external_identity_user(settings, profile), profiles))
    assert all(result["ok"] for result in results)
    assert hub.scalar("SELECT COUNT(*) FROM users") == 4
    assert hub.scalar("SELECT COUNT(*) FROM users WHERE is_admin = 1") == 1


def test_account_created_by_another_process_is_used(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock only covers one process. The unique index covers the rest."""
    profile = ExternalAuthProfile("github", "https://github.com", "1001", "owner")
    original = external_auth._should_be_admin

    def _should_be_admin(*args: Any) -> bool:
        monkeypatch.setattr(external_auth, "_should_be_admin", original)
        external_auth._sign_in_external_identity(hub.settings, profile)
        return original(*args)

    if hub.driver == "sqlite":
        # SQLite would let the second writer wait for the first one.
        hub.execute("PRAGMA journal_mode=WAL")
    monkeypatch.setattr(external_auth, "_should_be_admin", _should_be_admin)
    assert _upsert_external_identity_user(hub.settings, profile)["ok"]
    assert hub.scalar("SELECT COUNT(*) FROM users") == 1
    assert hub.scalar("SELECT COUNT(*) FROM external_identities") == 1


def test_released_user_name_does_not_pass_on_the_permission(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    assert next_page(sign_in(client)) == "/dashboard"

    provider.person("owner", 6006)
    assert login_error(sign_in(TestClient(hub.create_app()))) == "This GitHub account is not allowed to sign in."
    assert hub.scalar("SELECT COUNT(*) FROM users") == 1
    allowed_by_id = TestClient(hub.with_settings(github_oauth_allowed_subjects=("6006",)).create_app())
    assert next_page(sign_in(allowed_by_id)) == "/dashboard"


def test_first_admin_does_not_need_a_free_name(hub: Hub, provider: Provider) -> None:
    hub.add_user("owner")
    site = hub.with_settings(github_oauth_allowed_subjects=("1001",))
    assert next_page(sign_in(TestClient(site.create_app()))) == "/dashboard"
    assert hub.scalar("SELECT is_admin FROM users WHERE username = 'owner-1'") == 1


def test_people_with_similar_or_very_short_names_get_an_account_each(hub: Hub, provider: Provider) -> None:
    set_signup(hub, open_to_all=True)
    app = hub.with_settings(github_oauth_allowed_logins=("*",)).create_app()
    for number, name in enumerate(["n" * 39, "n" * 38, "ab", "cd"], start=2002):
        provider.person(name, number)
        for _ in range(2):
            assert next_page(sign_in(TestClient(app))) == "/dashboard"
    assert [row["username"] for row in hub.rows("SELECT username FROM users ORDER BY id")] == [
        "n" * 32, "n" * 24 + "-1", "github-user", "github-user-1"
    ]


def test_sessions_end_when_the_allowlist_no_longer_covers_the_account(hub: Hub) -> None:
    owner, member, local = hub.add_user("owner", admin=True), hub.add_user("member"), hub.add_user("local")
    hub.execute("DELETE FROM external_identities WHERE user_id = ?", (local,))
    clients = {}
    for user_id in (owner, member, local):
        clients[user_id] = TestClient(hub.create_app())
        hub.login(clients[user_id], user_id)

    with TestClient(hub.with_settings(github_oauth_allowed_logins=("*",)).create_app()):
        pass
    active = "SELECT user_id FROM sessions WHERE revoked_at IS NULL ORDER BY user_id"
    assert [row["user_id"] for row in hub.rows(active)] == [owner, member]
    with TestClient(hub.create_app()):
        pass
    assert [row["user_id"] for row in hub.rows(active)] == [owner]
    assert clients[owner].get("/dashboard", follow_redirects=False).status_code == 200


# --- messages, forms and sessions ---------------------------------------------------------------------------------


def test_login_page_only_shows_its_own_messages(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    assert "Signed out" in client.get("/login?notice=Signed+out").text
    assert "Call+0800" not in client.get("/login?error=Call+0800").text
    assert "Call 0800" not in client.get("/login?error=Call+0800&notice=Call+0800").text


def test_open_forms_survive_a_visit_without_cookies(hub: Hub) -> None:
    """A link on another site opens the hub without the SameSite=Strict cookies and stores a new form cookie."""
    app = hub.create_app()
    user_id = hub.add_user("owner", admin=True)
    client = TestClient(app)
    session = hub.login(client, user_id)
    form_token = csrf_token(client)

    from_other_site = TestClient(app).get("/login")
    client.cookies.set(CSRF_COOKIE_NAME, from_other_site.cookies[CSRF_COOKIE_NAME], domain="testserver.local", path="/")
    response = client.post(
        "/account/sessions/revoke-others", data={"csrf_token": form_token}, headers=SAME_ORIGIN
    )
    assert response.status_code == 200
    assert client.cookies.get(SESSION_COOKIE_NAME) == session


def test_form_token_of_another_session_is_refused(hub: Hub) -> None:
    app = hub.create_app()
    first, second = TestClient(app), TestClient(app)
    hub.login(first, hub.add_user("owner", admin=True))
    hub.login(second, hub.add_user("member"))
    foreign = csrf_token(first)
    second.cookies.set(CSRF_COOKIE_NAME, foreign)
    for token in (foreign, " ", "ü" * 30):
        response = second.post("/account/sessions/revoke-others", data={"csrf_token": token}, headers=SAME_ORIGIN)
        assert response.status_code == 403


def test_logout_works_after_the_session_expired(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    response = client.post(
        "/logout", data={"csrf_token": csrf_token(client)}, headers=SAME_ORIGIN, follow_redirects=False
    )
    assert response.headers["location"] == "/login?notice=Signed+out"


def test_stored_token_hashes_are_keyed(hub: Hub) -> None:
    """Somebody who can write to the database, but does not know the secret key, cannot create a session."""
    import hashlib

    user_id = hub.add_user("owner", admin=True)
    client = TestClient(hub.create_app())
    token = hub.login(client, user_id)
    hub.execute("UPDATE sessions SET token_sha256 = ?", (hashlib.sha256(token.encode()).hexdigest(),))
    assert client.get("/dashboard", follow_redirects=False).headers["location"] == "/login"


# --- confirmation of account actions ------------------------------------------------------------------------------


def request_purge(client: TestClient) -> None:
    response = client.post(
        "/account/privacy/data/purge",
        data={"csrf_token": csrf_token(client), "confirmation": "ERASE MY DATA"},
        headers=SAME_ORIGIN,
        follow_redirects=False,
    )
    assert response.headers.get("location") == "/account/confirm", response.text


def begin_confirmation(client: TestClient) -> str:
    # A redirect here would be part of the form submission, and form-action 'self' stops it at the provider.
    page = client.get("/account/confirm")
    assert page.status_code == 200
    (link,) = re.findall(r'href="(/account/confirm/external/[^"]*)"', page.text)
    return parse_qs(urlsplit(next_page(client.get(link))).query)["state"][0]


def test_confirmed_action_runs_once(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    sign_in(client)
    sessions = hub.scalar("SELECT COUNT(*) FROM sessions")
    request_purge(client)
    state = begin_confirmation(client)
    assert [row["redirect_path"] for row in hub.rows("SELECT redirect_path FROM external_auth_states ORDER BY id DESC")][
        0
    ].startswith("confirm-flow:")
    assert next_page(finish(client, state)) == "/account/confirm/complete"
    assert "Deleted 0 uploads." in client.get("/account/confirm/complete").text
    response = client.get("/account/confirm/complete", follow_redirects=False)
    assert "This confirmation is no longer valid." in client.get(response.headers["location"]).text
    assert audit_actions(hub).count("account.data.purged") == 1
    # Confirming an action is no way to renew a session.
    assert hub.scalar("SELECT COUNT(*) FROM sessions") == sessions


def test_confirmed_download_works_once_and_only_in_this_browser(hub: Hub, provider: Provider) -> None:
    set_signup(hub, open_to_all=True)
    app = hub.with_settings(github_oauth_allowed_logins=("*",)).create_app()
    client, other_browser, somebody = TestClient(app), TestClient(app), TestClient(app)
    sign_in(client)
    sign_in(other_browser)
    provider.person("somebody", 2002)
    sign_in(somebody)
    provider.person("owner", 1001)

    def _post(browser: TestClient, action: str):
        return browser.post(
            f"/account/privacy/data-export/{action}",
            data={"csrf_token": csrf_token(browser)},
            headers=SAME_ORIGIN,
            follow_redirects=False,
        )

    refused = "This download is no longer available. Please confirm it again."
    assert refused in client.get(_post(client, "download").headers["location"]).text

    assert _post(client, "request").headers["location"] == "/account/confirm"
    client.get(next_page(finish(client, begin_confirmation(client))))
    assert "Download ZIP file" in client.get("/account/privacy").text
    assert "Download ZIP file" not in other_browser.get("/account/privacy").text
    assert refused in other_browser.get(_post(other_browser, "download").headers["location"]).text
    # The cookie alone does not help another account.
    somebody.cookies.set("training_hub_data_export", client.cookies["training_hub_data_export"])
    assert "Download ZIP file" not in somebody.get("/account/privacy").text
    assert refused in somebody.get(_post(somebody, "download").headers["location"]).text

    archive = _post(client, "download")
    assert archive.headers["content-type"] == "application/zip"
    assert archive.headers["content-disposition"].startswith("attachment;")
    assert "no-store" in archive.headers["cache-control"]
    assert archive.content[:2] == b"PK"
    assert refused in client.get(_post(client, "download").headers["location"]).text
    assert audit_actions(hub).count("account.data_export.downloaded") == 1


def test_cancelled_confirmation_changes_nothing_and_can_be_tried_again(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    sign_in(client)
    request_purge(client)

    # The session cookie only comes along if the way back leads over a page of this site.
    page = client.get(next_page(finish(client, begin_confirmation(client), code="")))

    assert "<h1>Delete your uploads and cases</h1>" in page.text
    assert "The sign-in was not completed. Nothing was changed." in page.text
    # Changing your mind is not a failed sign-in.
    assert audit_actions(hub) == ["auth.external.login.success"]
    assert next_page(finish(client, begin_confirmation(client))) == "/account/confirm/complete"


def test_confirmation_needs_a_provider_that_still_works(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    sign_in(client)
    request_purge(client)

    without_github = TestClient(hub.with_settings(github_oauth_client_id="").create_app(), cookies=client.cookies)
    page = without_github.get("/account/confirm")

    assert "<h1>Privacy</h1>" in page.text
    assert "None of your linked sign-ins can confirm this at the moment." in page.text


def test_page_on_the_way_to_the_provider_belongs_to_the_hub(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    page = sign_in(client).text
    assert re.search(r'<link rel="stylesheet" href="/css/hub\.css\?v=\w+">', page)
    assert '<a class="btn btn-gold passing" href="/dashboard">Continue</a>' in page


def test_confirmation_by_another_identity_is_refused(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.with_settings(github_oauth_allowed_logins=("owner", "member")).create_app())
    sign_in(client)
    request_purge(client)
    state = begin_confirmation(client)
    provider.person("member", 2002)
    page = client.get(next_page(finish(client, state))).text
    assert "You confirmed with a different GitHub account. Nothing was changed." in page
    assert "account.data.purged" not in audit_actions(hub)
    assert audit_actions(hub)[-1] == "auth.external.step_up.blocked"


def test_sign_in_link_cannot_confirm_an_action(hub: Hub, provider: Provider) -> None:
    app = hub.create_app()
    owner = TestClient(app)
    sign_in(owner)
    request_purge(owner)
    flow_id = hub.scalar("SELECT MAX(id) FROM auth_flow_tokens")
    visitor = TestClient(app)
    for target in (f"confirm-flow:{flow_id}", f"/account/confirm/complete?flow={flow_id}"):
        finish(visitor, begin(visitor, next_path=target))
        visitor.cookies.clear()
    assert hub.scalar("SELECT consumed_at FROM auth_flow_tokens WHERE id = ?", (flow_id,)) is None


@pytest.mark.parametrize("expired", [["auth_flow_tokens"], ["auth_flow_tokens", "external_auth_states"]])
def test_expired_confirmation_is_refused(hub: Hub, provider: Provider, expired: list[str]) -> None:
    client = TestClient(hub.create_app())
    sign_in(client)
    request_purge(client)
    state = begin_confirmation(client)
    for table in expired:
        hub.execute(f"UPDATE {table} SET expires_at = '2020-01-01T00:00:00Z'")
    assert "This confirmation is no longer valid." in client.get(next_page(finish(client, state))).text


def test_confirming_twice_at_the_provider_does_not_look_like_being_signed_out(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    sign_in(client)
    request_purge(client)
    state = begin_confirmation(client)
    finish(client, state)

    page = client.get(next_page(finish(client, state))).text

    assert "<h1>Delete your uploads and cases</h1>" in page
    assert "This sign-in is no longer valid. Please start again. Nothing was changed." in page
    assert "account.data.purged" not in audit_actions(hub)


# --- admins -------------------------------------------------------------------------------------------------------


def test_sensitive_admin_actions_need_a_fresh_confirmation(hub: Hub, provider: Provider) -> None:
    app = hub.create_app()
    admin, other_session = TestClient(app), TestClient(app)
    sign_in(admin)
    sign_in(other_session)
    member = hub.add_user("member")

    def _delete(client: TestClient):
        return client.post(
            f"/admin/users/{member}/delete",
            data={"csrf_token": csrf_token(client), "confirm_delete": "yes"},
            headers=SAME_ORIGIN,
            follow_redirects=False,
        )

    def _policy(client: TestClient, enabled: str) -> str:
        data = {"csrf_token": csrf_token(client), "policy_key": "disable_signup", "enabled": enabled}
        return client.post(
            "/admin/users/access-policy", data=data, headers=SAME_ORIGIN, follow_redirects=False
        ).headers["location"]

    def _create_backup(client: TestClient):
        return client.post(
            "/admin/backups/create", data={"csrf_token": csrf_token(client)}, headers=SAME_ORIGIN, follow_redirects=False
        )

    def _restore(client: TestClient):
        return client.post(
            "/admin/backups/restore",
            data={"csrf_token": csrf_token(client)},
            files={"backup_file": ("backup.tar.gz", b"x")},
            headers=SAME_ORIGIN,
            follow_redirects=False,
        )

    for path in ("/admin/quarantine/bundle", "/admin/runs/1/bundle"):
        assert admin.get(path, follow_redirects=False).headers["location"] == "/account/confirm"
    assert _create_backup(admin).headers["location"] == "/account/confirm"
    assert _restore(admin).headers["location"] == "/account/confirm"
    assert _policy(admin, "0") == "/account/confirm"
    # Locking people out must not wait for GitHub.
    assert _policy(admin, "1").startswith("/admin/users?")
    assert _delete(admin).headers["location"] == "/account/confirm"
    assert hub.scalar("SELECT COUNT(*) FROM users") == 2

    page = admin.get(next_page(finish(admin, begin_confirmation(admin))))
    assert page.url.path == "/admin/users"
    assert "Confirmed for 10 minutes. Please repeat the action." in page.text
    assert "admin.confirmed" in audit_actions(hub)

    other_session.cookies.set("training_hub_admin_confirm", admin.cookies["training_hub_admin_confirm"])
    assert _delete(other_session).headers["location"] == "/account/confirm"
    assert _delete(admin).headers["location"].startswith("/admin/users?")
    assert hub.scalar("SELECT COUNT(*) FROM users") == 1
    assert _create_backup(admin).status_code == 200

    hub.execute("UPDATE auth_flow_tokens SET expires_at = '2020-01-01T00:00:00Z'")
    assert _create_backup(admin).headers["location"] == "/account/confirm"


def test_admin_sessions_are_shorter(hub: Hub, provider: Provider) -> None:
    site = hub.with_settings(session_ttl_minutes=720, github_oauth_allowed_logins=("owner", "member"))
    app = site.create_app()
    admin = sign_in(TestClient(app))
    provider.person("member", 2002)
    member = sign_in(TestClient(app))

    assert "Max-Age=3600" in admin.headers["set-cookie"]
    assert "Max-Age=43200" in member.headers["set-cookie"]
    hours = [
        round((datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["created_at"])).total_seconds() / 3600)
        for row in hub.rows("SELECT created_at, expires_at FROM sessions ORDER BY id")
    ]
    assert hours == [1, 12]


def test_older_and_longer_sessions_of_admins_end_after_an_hour_too(hub: Hub) -> None:
    app = hub.create_app()
    admin, member = TestClient(app), TestClient(app)
    hub.login(admin, hub.add_user("owner", admin=True))
    hub.login(member, hub.add_user("member"))
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat().replace("+00:00", "Z")
    hub.execute("UPDATE sessions SET created_at = ?, expires_at = '2099-01-01T00:00:00Z'", (created_at,))

    assert admin.get("/dashboard", follow_redirects=False).headers["location"] == "/login"
    assert member.get("/dashboard", follow_redirects=False).status_code == 200


def test_only_admins_see_the_latest_admin_sign_ins(hub: Hub, provider: Provider) -> None:
    app = hub.with_settings(github_oauth_allowed_logins=("owner", "member")).create_app()
    admin, member = TestClient(app), TestClient(app)
    sign_in(TestClient(app))
    sign_in(admin)
    provider.person("member", 2002)
    sign_in(member)

    listed = admin.get("/dashboard").text.split("Latest admin sign-ins")[1]
    assert listed.count("UTC, owner") == 2
    assert "UTC, member" not in listed
    assert "Latest admin sign-ins" not in member.get("/dashboard").text
