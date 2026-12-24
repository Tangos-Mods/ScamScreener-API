"""Sign-in with an external provider, confirmation of account actions, and sessions."""

from __future__ import annotations

import html
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from app.training_hub.core import external_auth
from app.training_hub.core.access_policies import ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN, _set_access_policy
from app.training_hub.core.external_auth import ExternalAuthProfile, _upsert_external_identity_user
from app.training_hub.core.mfa import _create_auth_flow, _load_auth_flow

from tests.training_hub_support import Hub, csrf_token, hub  # noqa: F401

ISSUER = "https://auth.example.com"
SAME_ORIGIN = {"Origin": "http://testserver"}
_NO_LONGER_VALID = "This sign-in is no longer valid. Please start again."


class Provider:
    """Answers the hub's requests to GitHub and Authelia with the person who is signed in there."""

    def __init__(self) -> None:
        self.github = {"id": 1001, "login": "Owner", "name": "Owner"}
        self.github_emails: list[dict[str, Any]] = [{"email": "owner@example.com", "verified": True, "primary": True}]
        self.authelia: dict[str, Any] = {
            "sub": "sub-owner",
            "preferred_username": "owner",
            "name": "Owner",
            "email": "owner@example.com",
            "email_verified": True,
        }
        self.discovery_requests = 0
        self.unavailable = False

    def person(self, name: str, number: int) -> None:
        self.github = {"id": number, "login": name, "name": name}
        self.github_emails = [{"email": f"{name.lower()}@example.com", "verified": True, "primary": True}]

    def get_json(self, url: str, *, headers: dict[str, str] | None = None) -> Any:
        if url.endswith("/.well-known/openid-configuration"):
            self.discovery_requests += 1
            if self.unavailable:
                raise ValueError("Provider request failed.")
            return {
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/token",
                "userinfo_endpoint": f"{ISSUER}/userinfo",
            }
        return {
            "https://api.github.com/user": self.github,
            "https://api.github.com/user/emails": self.github_emails,
            f"{ISSUER}/userinfo": self.authelia,
        }[url]

    def post_form_json(self, url: str, *, data: dict[str, str], headers=None, auth=None) -> dict[str, Any]:
        assert data["code"] == "code"
        return {"access_token": "token", "token_type": "bearer"}


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Provider:
    fake = Provider()
    monkeypatch.setattr(external_auth, "_http_get_json", fake.get_json)
    monkeypatch.setattr(external_auth, "_http_post_form_json", fake.post_form_json)
    external_auth._OIDC_DISCOVERY.clear()
    return fake


def with_authelia(hub: Hub, **overrides: Any) -> Hub:
    return hub.with_settings(
        authelia_oidc_issuer_url=ISSUER,
        authelia_oidc_client_id="hub",
        authelia_oidc_client_secret="secret",
        **{"authelia_oidc_allowed_usernames": ("owner",), **overrides},
    )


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


def test_first_sign_in_creates_the_account_and_a_session(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    response = sign_in(client)
    # A redirect would arrive without the SameSite=Strict cookie, because the visit began at the provider.
    assert response.status_code == 200
    assert next_page(response) == "/dashboard"
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert client.get("/dashboard", follow_redirects=False).status_code == 200
    assert hub.rows("SELECT username, email, is_admin FROM users") == [
        {"username": "owner", "email": "owner@example.com", "is_admin": 1}
    ]
    assert audit_actions(hub) == ["auth.external.login.success"]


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


def test_state_of_another_provider_is_refused(hub: Hub, provider: Provider) -> None:
    client = TestClient(with_authelia(hub).create_app())
    assert login_error(finish(client, begin(client, "github"), "authelia")) == _NO_LONGER_VALID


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
            "details": "Refused GitHub sign-in subject=2002: This GitHub account is not allowed to sign in.",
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
        _set_access_policy(hub.settings.database_path, policy_key="disable_signup", enabled=True, actor_user_id=None)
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
    last_login = hub.scalar("SELECT last_login_at FROM users WHERE id = ?", (member_id,))
    provider.github = {"id": "subject-member", "login": "member"}
    assert login_error(sign_in(visitor)) == "Only admins can sign in at the moment."
    assert hub.scalar("SELECT last_login_at FROM users WHERE id = ?", (member_id,)) == last_login
    provider.person("newcomer", 3003)
    assert login_error(sign_in(visitor)) == "Only admins can sign in at the moment."
    assert hub.scalar("SELECT COUNT(*) FROM users") == 2


def test_only_named_people_become_admin(hub: Hub, provider: Provider) -> None:
    site = hub.with_settings(github_oauth_allowed_subjects=("5005", "5006", "5007"), admin_usernames={"ow-ner", "owner"})
    app = site.create_app()
    people = [
        ("first", "first@example.com"),  # the first account of all
        ("ow.ner", "second@example.com"),  # becomes "ow-ner" locally
        ("x", "owner@example.com"),  # too short, so the local name comes from the address
    ]
    for number, (name, email) in enumerate(people, start=5005):
        provider.github = {"id": number, "login": name}
        provider.github_emails = [{"email": email, "verified": True, "primary": True}]
        assert next_page(sign_in(TestClient(app))) == "/dashboard"
    assert hub.rows("SELECT username, is_admin FROM users ORDER BY id") == [
        {"username": "first", "is_admin": 0},
        {"username": "ow-ner", "is_admin": 0},
        {"username": "owner", "is_admin": 0},
    ]


def test_a_corrected_admin_setting_reaches_an_account_while_there_is_no_admin(
    hub: Hub, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    def _sign_in_with(admin_names: set[str]) -> int:
        site = hub.with_settings(github_oauth_allowed_logins=("owner", "friend"), admin_usernames=admin_names)
        with TestClient(site.create_app()) as client:
            assert next_page(sign_in(client)) == "/dashboard"
        return int(hub.scalar("SELECT is_admin FROM users WHERE email = ?", (provider.github_emails[0]["email"],)))

    assert _sign_in_with({"ownre"}) == 0
    assert "has no admin" not in caplog.text
    assert _sign_in_with({"ownre"}) == 0
    assert "has no admin" in caplog.text

    assert _sign_in_with({"owner"}) == 1

    provider.person("friend", 2002)
    assert _sign_in_with({"owner"}) == 0
    assert _sign_in_with({"owner", "friend"}) == 0  # The admin decides from now on.


@pytest.mark.parametrize("members_can_sign_in", [True, False])
def test_named_person_becomes_admin_with_an_account_that_was_not_linked_yet(
    hub: Hub, provider: Provider, members_can_sign_in: bool
) -> None:
    hub.execute(
        """
        INSERT INTO users (created_at, username, email, password_hash, is_admin, mfa_enabled)
        VALUES ('2026-01-01T00:00:00Z', 'old-name', 'owner@example.com', 'unused', 0, 0)
        """
    )
    _set_access_policy(
        hub.settings.database_path,
        policy_key="disable_login_non_admin",
        enabled=not members_can_sign_in,
        actor_user_id=None,
    )
    site = hub.with_settings(github_oauth_allowed_logins=("owner",), admin_usernames={"owner"})

    assert next_page(sign_in(TestClient(site.create_app()))) == "/dashboard"

    assert hub.rows("SELECT username, is_admin FROM users") == [{"username": "old-name", "is_admin": 1}]


def test_parallel_first_sign_ins_create_one_admin(hub: Hub) -> None:
    settings = hub.with_settings(admin_usernames=set()).settings
    profiles = [
        ExternalAuthProfile("github", "https://github.com", str(i // 2), f"u{i // 2}@example.com", f"user{i // 2}", "")
        for i in range(8)
    ]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda profile: _upsert_external_identity_user(settings, profile), profiles))
    assert all(result["ok"] for result in results)
    assert hub.scalar("SELECT COUNT(*) FROM users") == 4
    assert hub.scalar("SELECT COUNT(*) FROM users WHERE is_admin = 1") == 1


def test_account_created_by_another_process_is_used(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock only covers one process. The unique index covers the rest."""
    profile = ExternalAuthProfile("github", "https://github.com", "1001", "owner@example.com", "owner", "Owner")
    original = external_auth._hash_password

    def _hash_password(password: str) -> str:
        monkeypatch.setattr(external_auth, "_hash_password", original)
        external_auth._sign_in_external_identity(hub.settings, profile)
        return original(password)

    if hub.driver == "sqlite":
        # SQLite would let the second writer wait for the first one.
        hub.execute("PRAGMA journal_mode=WAL")
    monkeypatch.setattr(external_auth, "_hash_password", _hash_password)
    assert _upsert_external_identity_user(hub.settings, profile)["ok"]
    assert hub.scalar("SELECT COUNT(*) FROM users") == 1
    assert hub.scalar("SELECT COUNT(*) FROM external_identities") == 1


@pytest.mark.parametrize(
    ("subject", "email"),
    [("SUB-OWNER", "other@example.com"), ("sub-öwner", "other@example.com"), ("sub-2", "ówner@example.com")],
)
def test_similar_identity_does_not_open_another_account(hub: Hub, provider: Provider, subject: str, email: str) -> None:
    owner = hub.add_user("owner", admin=True)
    hub.execute(
        "UPDATE external_identities SET provider = 'authelia', issuer = ?, subject = 'sub-owner' WHERE user_id = ?",
        (ISSUER, owner),
    )
    client = TestClient(with_authelia(hub, authelia_oidc_allowed_subjects=(subject,)).create_app())
    provider.authelia = {"sub": subject, "preferred_username": "guest", "email": email, "email_verified": True}
    response = sign_in(client, "authelia")
    if hub.driver == "mariadb":
        assert login_error(response) == "This identity is too similar to one that belongs to another account."
        assert hub.scalar("SELECT COUNT(*) FROM users") == 1
    else:
        assert next_page(response) == "/dashboard"
        assert hub.scalar("SELECT is_admin FROM users WHERE email = ?", (email,)) == 0
    assert hub.scalar("SELECT COUNT(*) FROM external_identities WHERE user_id = ?", (owner,)) == 1


def test_unverified_address_does_not_open_an_existing_account(hub: Hub, provider: Provider) -> None:
    hub.add_user("owner", admin=True)
    client = TestClient(with_authelia(hub).create_app())
    provider.authelia["email_verified"] = False
    assert login_error(sign_in(client, "authelia")) == (
        "The external identity did not provide a verified email address for first sign-in."
    )
    provider.authelia["email_verified"] = True
    assert next_page(sign_in(client, "authelia")) == "/dashboard"
    assert "Linked this identity to the existing account." in hub.scalar("SELECT MAX(details) FROM audit_logs WHERE action = 'auth.external.login.success'")


def test_display_name_is_no_user_name(hub: Hub, provider: Provider) -> None:
    client = TestClient(with_authelia(hub).create_app())
    provider.authelia = {"sub": "sub-9", "name": "owner", "email": "guest@example.com", "email_verified": True}
    assert login_error(sign_in(client, "authelia")) == "This Authelia account is not allowed to sign in."


def test_released_user_name_does_not_pass_on_the_permission(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    assert next_page(sign_in(client)) == "/dashboard"

    provider.person("owner", 6006)
    provider.github_emails = [{"email": "someone@example.com", "verified": True, "primary": True}]
    assert login_error(sign_in(TestClient(hub.create_app()))) == "This GitHub account is not allowed to sign in."
    assert hub.scalar("SELECT COUNT(*) FROM users") == 1
    allowed_by_id = TestClient(hub.with_settings(github_oauth_allowed_subjects=("6006",)).create_app())
    assert next_page(sign_in(allowed_by_id)) == "/dashboard"


def test_admin_name_of_somebody_else_makes_nobody_admin(hub: Hub, provider: Provider) -> None:
    site = hub.with_settings(github_oauth_allowed_subjects=("1001", "6006"))
    app = site.create_app()
    assert next_page(sign_in(TestClient(app))) == "/dashboard"
    provider.github = {"id": 1001, "login": "renamed"}
    assert next_page(sign_in(TestClient(app))) == "/dashboard"

    provider.person("owner", 6006)
    provider.github_emails = [{"email": "someone@example.com", "verified": True, "primary": True}]
    assert next_page(sign_in(TestClient(app))) == "/dashboard"
    assert hub.rows("SELECT username, email, is_admin FROM users ORDER BY id") == [
        {"username": "owner", "email": "owner@example.com", "is_admin": 1},
        {"username": "owner-1", "email": "someone@example.com", "is_admin": 0},
    ]


def test_first_admin_does_not_need_a_free_name(hub: Hub, provider: Provider) -> None:
    hub.add_user("owner")
    provider.github_emails = [{"email": "boss@example.com", "verified": True, "primary": True}]
    site = hub.with_settings(github_oauth_allowed_subjects=("1001",))
    assert next_page(sign_in(TestClient(site.create_app()))) == "/dashboard"
    assert hub.scalar("SELECT is_admin FROM users WHERE email = 'boss@example.com'") == 1


def test_admin_name_can_be_too_short_for_a_local_name(hub: Hub, provider: Provider) -> None:
    provider.person("ab", 1001)
    site = hub.with_settings(github_oauth_allowed_logins=("ab",), admin_usernames={"ab"})
    assert next_page(sign_in(TestClient(site.create_app()))) == "/dashboard"
    assert hub.scalar("SELECT is_admin FROM users") == 1


def test_people_get_in_again_after_authelia_lost_its_storage(hub: Hub, provider: Provider) -> None:
    app = with_authelia(hub).create_app()
    assert next_page(sign_in(TestClient(app), "authelia")) == "/dashboard"

    provider.authelia["sub"] = "sub-from-the-new-storage"
    assert next_page(sign_in(TestClient(app), "authelia")) == "/dashboard"
    assert hub.scalar("SELECT COUNT(*) FROM users") == 1


def test_long_user_name_is_shortened(hub: Hub, provider: Provider) -> None:
    provider.authelia.update(preferred_username="n" * 100)
    client = TestClient(with_authelia(hub, authelia_oidc_allowed_subjects=("sub-owner",)).create_app())
    assert next_page(sign_in(client, "authelia")) == "/dashboard"
    assert next_page(sign_in(TestClient(client.app), "authelia")) == "/dashboard"
    assert hub.scalar("SELECT username FROM external_identities") == "n" * 64


def test_sessions_end_when_the_allowlist_no_longer_covers_the_account(hub: Hub) -> None:
    owner, member, local = hub.add_user("owner", admin=True), hub.add_user("member"), hub.add_user("local")
    hub.execute("DELETE FROM external_identities WHERE user_id = ?", (local,))
    clients = {}
    for user_id in (owner, member, local):
        clients[user_id] = TestClient(hub.create_app())
        hub.login(clients[user_id], user_id)

    with TestClient(hub.with_settings(github_oauth_allowed_logins=("owner", "member")).create_app()):
        pass
    active = "SELECT user_id FROM sessions WHERE revoked_at IS NULL ORDER BY user_id"
    assert [row["user_id"] for row in hub.rows(active)] == [owner, member]
    with TestClient(hub.create_app()):
        pass
    assert [row["user_id"] for row in hub.rows(active)] == [owner]
    assert clients[owner].get("/dashboard", follow_redirects=False).status_code == 200


# --- provider requests --------------------------------------------------------------------------------------------


def test_discovery_is_cached(hub: Hub, provider: Provider) -> None:
    client = TestClient(with_authelia(hub).create_app())
    for _ in range(3):
        begin(client, "authelia")
    assert next_page(sign_in(client, "authelia")) == "/dashboard"
    assert provider.discovery_requests == 1


def test_unreachable_provider_is_not_asked_by_every_visitor(
    hub: Hub, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider.unavailable = True
    client = TestClient(with_authelia(hub).create_app())
    for _ in range(3):
        response = client.get("/auth/external/authelia", follow_redirects=False)
        assert login_error(response) == "The sign-in could not be started. Please try again."
    assert provider.discovery_requests == 1
    assert hub.scalar("SELECT COUNT(*) FROM external_auth_states") == 0

    provider.unavailable = False
    later = external_auth.time.monotonic() + 16
    monkeypatch.setattr(external_auth.time, "monotonic", lambda: later)
    begin(client, "authelia")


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


@pytest.mark.parametrize("agent", ["another browser", ""])
def test_session_is_bound_to_the_browser(hub: Hub, agent: str) -> None:
    client = TestClient(hub.with_settings(session_bind_user_agent=True).create_app())
    hub.login(client, hub.add_user("owner"), user_agent="Firefox")
    assert client.get("/dashboard", headers={"User-Agent": "Firefox"}, follow_redirects=False).status_code == 200
    response = client.get("/dashboard", headers={"User-Agent": agent}, follow_redirects=False)
    assert response.headers["location"] == "/login"
    assert hub.scalar("SELECT revoke_reason FROM sessions") == "session-ua-mismatch"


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
    client = TestClient(with_authelia(hub).create_app())
    sign_in(client)
    request_purge(client)

    without_github = TestClient(with_authelia(hub).with_settings(github_oauth_client_id="").create_app(), cookies=client.cookies)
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


def test_confirmation_survives_a_new_address(hub: Hub) -> None:
    user_id = hub.add_user("owner")
    options = {"flow_type": "account-confirm", "source_ip": "192.0.2.1", "user_agent": "Firefox"}
    flow = _create_auth_flow(hub.settings, user_id=user_id, payload={}, ttl_minutes=5, **options)
    moved = {**options, "source_ip": "192.0.2.2"}
    assert _load_auth_flow(hub.settings, token=flow["token"], **moved)["ok"]
    bound = hub.with_settings(session_bind_ip=True).settings
    assert not _load_auth_flow(bound, token=flow["token"], **moved)["ok"]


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


# --- admin roles --------------------------------------------------------------------------------------------------


def test_admins_cannot_revoke_each_other_at_the_same_time(hub: Hub) -> None:
    app = hub.create_app()
    ids = [hub.add_user("first", admin=True), hub.add_user("second", admin=True)]
    clients = [TestClient(app), TestClient(app)]
    tokens = []
    for client, user_id in zip(clients, ids, strict=True):
        hub.login(client, user_id)
        tokens.append(csrf_token(client))
    barrier = threading.Barrier(2)

    def _revoke(index: int) -> int:
        barrier.wait()
        return (
            clients[index]
            .post(
                f"/admin/users/{ids[1 - index]}/admin",
                data={"action": "revoke", "csrf_token": tokens[index]},
                headers=SAME_ORIGIN,
                follow_redirects=False,
            )
            .status_code
        )

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(_revoke, range(2)))
    assert hub.scalar("SELECT COUNT(*) FROM users WHERE is_admin = 1") == 1
