"""Sign-in with an external provider and confirmation of account actions, as a browser sees them."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core import external_auth

from tests.training_hub_support import Hub, csrf_token, hub  # noqa: F401

ISSUER = "https://auth.example.com"
SAME_ORIGIN = {"Origin": "http://testserver"}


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

    def person(self, name: str, number: int) -> None:
        self.github = {"id": number, "login": name, "name": name}
        self.github_emails = [{"email": f"{name.lower()}@example.com", "verified": True, "primary": True}]

    def get_json(self, url: str, *, headers: dict[str, str] | None = None) -> Any:
        if url.endswith("/.well-known/openid-configuration"):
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
    return fake


def with_authelia(hub: Hub) -> Hub:
    return hub.with_settings(
        authelia_oidc_issuer_url=ISSUER,
        authelia_oidc_client_id="hub",
        authelia_oidc_client_secret="secret",
        authelia_oidc_allowed_usernames=("owner",),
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


def audit_actions(hub: Hub) -> list[str]:
    return [row["action"] for row in hub.rows("SELECT action FROM audit_logs ORDER BY id")]


@pytest.mark.parametrize("name", ["github", "authelia"])
def test_first_sign_in_creates_the_account_and_a_session(hub: Hub, provider: Provider, name: str) -> None:
    client = TestClient(with_authelia(hub).create_app())
    response = sign_in(client, name)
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
    request_purge(client)
    state = begin_confirmation(client)
    assert next_page(finish(client, state)) == "/account/confirm/complete"
    assert "Deleted 0 uploads." in client.get("/account/confirm/complete").text
    response = client.get("/account/confirm/complete", follow_redirects=False)
    assert "This confirmation is no longer valid." in client.get(response.headers["location"]).text
    assert audit_actions(hub).count("account.data.purged") == 1


def test_cancelled_confirmation_changes_nothing_and_can_be_tried_again(hub: Hub, provider: Provider) -> None:
    client = TestClient(hub.create_app())
    sign_in(client)
    request_purge(client)

    # The session cookie only comes along if the way back leads over a page of this site.
    page = client.get(next_page(finish(client, begin_confirmation(client), code="")))

    assert "<h1>Delete your uploads and cases</h1>" in page.text
    assert "The sign-in was not completed. Nothing was changed." in page.text
    assert "account.data.purged" not in audit_actions(hub)
    assert next_page(finish(client, begin_confirmation(client))) == "/account/confirm/complete"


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
    assert next_page(finish(client, state)).endswith("?error=External+confirmation+did+not+match+this+account")
    assert "account.data.purged" not in audit_actions(hub)
    assert audit_actions(hub)[-1] == "auth.external.step_up.blocked"
