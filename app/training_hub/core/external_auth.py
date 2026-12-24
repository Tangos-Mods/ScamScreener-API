from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .access_policies import (
    ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN,
    _access_policies,
    _effective_registration_mode,
)
from .common import _now_utc_iso

logger = logging.getLogger(__name__)

EXTERNAL_AUTH_STATE_TTL_MINUTES = 10
EXTERNAL_AUTH_PROVIDER_GITHUB = "github"
EXTERNAL_AUTH_PROVIDER_AUTHELIA = "authelia"
# In the GitHub user name allowlist: everybody with a GitHub account may sign in.
ANY_GITHUB_ACCOUNT = "*"
_GITHUB_ISSUER = "https://github.com"
_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_OIDC_DISCOVERY_TTL_SECONDS = 600.0
_OIDC_DISCOVERY_RETRY_SECONDS = 15.0
_MAX_USERNAME_LENGTH = 64
_BROWSER_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,128}")
# Marks a state that confirms an account action instead of signing somebody in. A redirect path always
# starts with "/", so no ?next= value can look like this.
_CONFIRMATION_PREFIX = "confirm-flow:"
_SIGN_IN_LOCK = threading.Lock()
_AMBIGUOUS = object()


@dataclass(frozen=True)
class ExternalAuthProfile:
    provider: str
    issuer: str
    subject: str
    username: str


def external_auth_provider_options(settings: TrainingHubSettings) -> list[dict[str, str]]:
    providers: list[dict[str, str]] = []
    if settings.github_oauth_enabled:
        providers.append(
            {
                "name": EXTERNAL_AUTH_PROVIDER_GITHUB,
                "label": "Continue with GitHub",
                "description": (
                    "Use your GitHub account to sign in."
                    if _open_to_all_github_accounts(settings)
                    else "Use your approved GitHub account to sign in."
                ),
            }
        )
    if settings.authelia_oidc_enabled:
        providers.append(
            {
                "name": EXTERNAL_AUTH_PROVIDER_AUTHELIA,
                "label": "Continue with Authelia",
                "description": "Use your approved Authelia identity to sign in.",
            }
        )
    return providers


def _open_to_all_github_accounts(settings: TrainingHubSettings) -> bool:
    return ANY_GITHUB_ACCOUNT in settings.github_oauth_allowed_logins


def external_auth_provider_enabled(settings: TrainingHubSettings, provider: str) -> bool:
    normalized = str(provider or "").strip().lower()
    if normalized == EXTERNAL_AUTH_PROVIDER_GITHUB:
        return settings.github_oauth_enabled
    if normalized == EXTERNAL_AUTH_PROVIDER_AUTHELIA:
        return settings.authelia_oidc_enabled
    return False


def external_auth_provider_display_name(provider: str) -> str:
    normalized = str(provider or "").strip().lower()
    if normalized == EXTERNAL_AUTH_PROVIDER_GITHUB:
        return "GitHub"
    if normalized == EXTERNAL_AUTH_PROVIDER_AUTHELIA:
        return "Authelia"
    return "External provider"


def external_auth_browser_key(cookie_value: str) -> str:
    """Return the key that ties a sign-in to one browser: the one it already has, or a new one."""
    candidate = str(cookie_value or "").strip()
    return candidate if _BROWSER_KEY_PATTERN.fullmatch(candidate) else secrets.token_urlsafe(32)


def create_external_auth_redirect(
    settings: TrainingHubSettings,
    *,
    provider: str,
    browser_key: str,
    next_path: str = "/dashboard",
    confirm_flow_id: int | None = None,
) -> dict[str, Any]:
    """Prepare a visit to the provider, either to sign in or to confirm the account action ``confirm_flow_id``."""
    normalized_provider = str(provider or "").strip().lower()
    if not external_auth_provider_enabled(settings, normalized_provider):
        return {"ok": False, "error": "External provider is not configured.", "status_code": 404}

    state = secrets.token_urlsafe(24)
    code_verifier = secrets.token_urlsafe(48)
    nonce = secrets.token_urlsafe(24)
    # The address comes first: while the provider cannot be reached, nothing is stored.
    authorization_url = _authorization_url_for_provider(
        settings,
        provider=normalized_provider,
        state=state,
        code_verifier=code_verifier,
        nonce=nonce,
    )
    _store_external_auth_state(
        settings,
        provider=normalized_provider,
        state=state,
        browser_key=browser_key,
        code_verifier=code_verifier,
        nonce=nonce,
        redirect_path=(
            _sanitize_redirect_path(next_path)
            if confirm_flow_id is None
            else f"{_CONFIRMATION_PREFIX}{int(confirm_flow_id)}"
        ),
    )
    return {"ok": True, "redirect_url": authorization_url}


def complete_external_auth_exchange(
    settings: TrainingHubSettings,
    *,
    provider: str,
    state: str,
    code: str,
    browser_key: str,
) -> dict[str, Any]:
    normalized_provider = str(provider or "").strip().lower()
    flow = _consume_external_auth_state(
        settings,
        provider=normalized_provider,
        state=state,
        browser_key=browser_key,
    )
    redirect_path = str(flow.get("redirect_path", ""))
    confirm_flow_id = None
    if redirect_path.startswith(_CONFIRMATION_PREFIX):
        confirm_flow_id = int(redirect_path.removeprefix(_CONFIRMATION_PREFIX))
        redirect_path = ""
    if not bool(flow.get("ok")):
        return {**flow, "confirm_flow_id": confirm_flow_id}
    if not code.strip():
        # That is how a provider sends back somebody who cancelled
        return {
            "ok": False,
            "error": "The sign-in was not completed.",
            "status_code": 400,
            "confirm_flow_id": confirm_flow_id,
        }

    if normalized_provider == EXTERNAL_AUTH_PROVIDER_GITHUB:
        profile = _github_profile_from_code(
            settings,
            code=code,
            code_verifier=str(flow["code_verifier"]),
        )
    elif normalized_provider == EXTERNAL_AUTH_PROVIDER_AUTHELIA:
        profile = _authelia_profile_from_code(
            settings,
            code=code,
            code_verifier=str(flow["code_verifier"]),
            expected_nonce=str(flow["nonce"]),
        )
    else:
        return {"ok": False, "error": "External provider is not supported.", "status_code": 404}

    allowed_result = _authorize_external_profile(settings, profile)
    if bool(allowed_result.get("ok")) and bool(allowed_result.get("by_username_only")):
        if _username_belongs_to_another_identity(settings, profile):
            allowed_result = _refused_profile(profile.provider)
    if not bool(allowed_result.get("ok")):
        return {**allowed_result, "confirm_flow_id": confirm_flow_id, "profile": profile}

    return {
        "ok": True,
        "redirect_path": redirect_path,
        "confirm_flow_id": confirm_flow_id,
        "profile": profile,
    }


def _authorization_url_for_provider(
    settings: TrainingHubSettings,
    *,
    provider: str,
    state: str,
    code_verifier: str,
    nonce: str,
) -> str:
    redirect_uri = _callback_url(settings, provider)
    challenge = _pkce_code_challenge(code_verifier)

    if provider == EXTERNAL_AUTH_PROVIDER_GITHUB:
        # Without a scope GitHub only gives access to the public profile.
        params = {
            "client_id": settings.github_oauth_client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "allow_signup": "false",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return "https://github.com/login/oauth/authorize?" + urlencode(params)

    if provider == EXTERNAL_AUTH_PROVIDER_AUTHELIA:
        discovery = _OIDC_DISCOVERY.get(settings.authelia_oidc_issuer_url)
        params = {
            "client_id": settings.authelia_oidc_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(settings.authelia_oidc_scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return str(discovery["authorization_endpoint"]) + "?" + urlencode(params)

    raise ValueError(f"Unsupported external auth provider: {provider}")


def _callback_url(settings: TrainingHubSettings, provider: str) -> str:
    return f"{settings.public_base_url}/auth/external/{provider}/callback"


def _sanitize_redirect_path(candidate: str) -> str:
    path = str(candidate or "").strip()
    # Browsers read a backslash as a slash and drop control characters, so "/\\host" would leave this site.
    if (
        not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in path)
    ):
        return "/dashboard"
    return path[:1024]


def _state_hash(state: str, browser_key: str, secret_key: str) -> str:
    message = f"{state}:{browser_key}".encode("utf-8")
    return hmac.new(secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _state_expiry(ttl_minutes: int = EXTERNAL_AUTH_STATE_TTL_MINUTES) -> str:
    now = datetime.now(timezone.utc)
    return (now + timedelta(minutes=max(1, int(ttl_minutes)))).isoformat().replace("+00:00", "Z")


def _pkce_code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256((code_verifier or "").encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _store_external_auth_state(
    settings: TrainingHubSettings,
    *,
    provider: str,
    state: str,
    browser_key: str,
    code_verifier: str,
    nonce: str,
    redirect_path: str,
) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            """
            INSERT INTO external_auth_states (
                created_at,
                provider,
                state_sha256,
                code_verifier,
                nonce,
                redirect_path,
                expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now_utc_iso(),
                provider,
                _state_hash(state, browser_key, settings.secret_key),
                code_verifier,
                nonce,
                redirect_path,
                _state_expiry(),
            ),
        )
        connection.commit()


def _consume_external_auth_state(
    settings: TrainingHubSettings,
    *,
    provider: str,
    state: str,
    browser_key: str,
) -> dict[str, Any]:
    now_iso = _now_utc_iso()
    invalid = {"ok": False, "error": "This sign-in is no longer valid. Please start again.", "status_code": 400}
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT id, provider, code_verifier, nonce, redirect_path, expires_at
            FROM external_auth_states
            WHERE state_sha256 = ?
            """,
            (_state_hash(state, browser_key, settings.secret_key),),
        ).fetchone()
        if row is None:
            return invalid
        # Of several requests with the same state only the one that changes the row may go on.
        consumed = connection.execute(
            "UPDATE external_auth_states SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
            (now_iso, int(row["id"])),
        ).rowcount
        connection.commit()
    redirect_path = str(row["redirect_path"] or "/dashboard")
    refused = {**invalid, "redirect_path": redirect_path}
    if int(consumed or 0) != 1 or str(row["provider"] or "").strip() != provider:
        return refused
    if str(row["expires_at"] or "") <= now_iso:
        return {**refused, "error": "This sign-in took longer than 10 minutes. Please start again."}
    return {
        "ok": True,
        "id": int(row["id"]),
        "code_verifier": str(row["code_verifier"]),
        "nonce": str(row["nonce"]),
        "redirect_path": redirect_path,
    }


class _OidcDiscoveryCache:
    """Keeps the provider's endpoints for some minutes, and a failure for some seconds.

    Every sign-in needs the document twice. One request at a time fetches it, so a provider that does
    not answer costs one timeout and not one per visitor.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._documents: dict[str, tuple[float, dict[str, Any] | None]] = {}

    def get(self, issuer_url: str) -> dict[str, Any]:
        issuer = str(issuer_url or "").strip().rstrip("/")
        with self._lock:
            valid_until, document = self._documents.get(issuer, (0.0, None))
            if time.monotonic() >= valid_until:
                # Set first: a fetch that fails keeps this entry until the next try.
                self._documents[issuer] = (time.monotonic() + _OIDC_DISCOVERY_RETRY_SECONDS, None)
                document = _oidc_discovery_document(issuer)
                self._documents[issuer] = (time.monotonic() + _OIDC_DISCOVERY_TTL_SECONDS, document)
        if document is None:
            raise ValueError("OIDC discovery failed a moment ago and is not repeated yet.")
        return document

    def clear(self) -> None:
        with self._lock:
            self._documents.clear()


_OIDC_DISCOVERY = _OidcDiscoveryCache()


def _oidc_discovery_document(issuer_url: str) -> dict[str, Any]:
    issuer = str(issuer_url or "").strip().rstrip("/")
    well_known_url = f"{issuer}/.well-known/openid-configuration"
    payload = _http_get_json(well_known_url)
    if not isinstance(payload, dict):
        raise ValueError("OIDC discovery returned an invalid JSON payload.")
    if str(payload.get("issuer", "")).strip().rstrip("/") != issuer:
        raise ValueError("OIDC discovery issuer did not match the configured Authelia issuer.")
    for required_key in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
        if not str(payload.get(required_key, "")).strip():
            raise ValueError(f"OIDC discovery document is missing {required_key}.")
    return payload


def _http_get_json(url: str, *, headers: dict[str, str] | None = None) -> Any:
    with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=False) as client:
        response = client.get(url, headers=headers)
    _raise_for_http_error(response)
    return response.json()


def _http_post_form_json(
    url: str,
    *,
    data: dict[str, str],
    headers: dict[str, str] | None = None,
    auth: httpx.Auth | None = None,
) -> dict[str, Any]:
    with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=False) as client:
        response = client.post(url, data=data, headers=headers, auth=auth)
    _raise_for_http_error(response)
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Provider returned an invalid JSON payload.")
    return payload


def _raise_for_http_error(response: httpx.Response) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exception:
        raise ValueError(f"Provider request failed with HTTP {response.status_code}.") from exception


def _github_profile_from_code(
    settings: TrainingHubSettings,
    *,
    code: str,
    code_verifier: str,
) -> ExternalAuthProfile:
    token_payload = _http_post_form_json(
        "https://github.com/login/oauth/access_token",
        data={
            "client_id": settings.github_oauth_client_id,
            "client_secret": settings.github_oauth_client_secret,
            "code": code,
            "redirect_uri": _callback_url(settings, EXTERNAL_AUTH_PROVIDER_GITHUB),
            "code_verifier": code_verifier,
        },
        headers={"Accept": "application/json"},
    )
    access_token = str(token_payload.get("access_token", "")).strip()
    if not access_token:
        raise ValueError("GitHub did not return an access token.")

    auth_headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {access_token}",
    }
    user_payload = _http_get_json("https://api.github.com/user", headers=auth_headers)
    if not isinstance(user_payload, dict):
        raise ValueError("GitHub returned an invalid profile response.")
    subject = str(user_payload.get("id", "")).strip()
    if not subject:
        raise ValueError("GitHub did not return a stable user identifier.")
    username = str(user_payload.get("login", "") or "").strip().lower()
    return ExternalAuthProfile(
        provider=EXTERNAL_AUTH_PROVIDER_GITHUB,
        issuer=_GITHUB_ISSUER,
        subject=subject,
        username=username,
    )


def _authelia_profile_from_code(
    settings: TrainingHubSettings,
    *,
    code: str,
    code_verifier: str,
    expected_nonce: str,
) -> ExternalAuthProfile:
    discovery = _OIDC_DISCOVERY.get(settings.authelia_oidc_issuer_url)
    token_payload = _http_post_form_json(
        str(discovery["token_endpoint"]),
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _callback_url(settings, EXTERNAL_AUTH_PROVIDER_AUTHELIA),
            "code_verifier": code_verifier,
        },
        auth=httpx.BasicAuth(settings.authelia_oidc_client_id, settings.authelia_oidc_client_secret),
    )
    access_token = str(token_payload.get("access_token", "")).strip()
    if not access_token:
        raise ValueError("Authelia did not return an access token.")
    if str(token_payload.get("token_type", "Bearer")).strip().lower() != "bearer":
        raise ValueError("Authelia returned an unsupported token type.")

    userinfo_payload = _http_get_json(
        str(discovery["userinfo_endpoint"]),
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if not isinstance(userinfo_payload, dict):
        raise ValueError("Authelia returned an invalid userinfo response.")
    subject = str(userinfo_payload.get("sub", "")).strip()
    if not subject:
        raise ValueError("Authelia did not return a stable user identifier.")

    if "nonce" in userinfo_payload and str(userinfo_payload.get("nonce", "")).strip() != expected_nonce:
        raise ValueError("Authelia userinfo nonce did not match the original login request.")

    # "name" is a display name that people can choose themselves, so it never stands in for the user name.
    username = str(userinfo_payload.get("preferred_username", "") or "").strip().lower()
    return ExternalAuthProfile(
        provider=EXTERNAL_AUTH_PROVIDER_AUTHELIA,
        issuer=str(discovery["issuer"]).strip().rstrip("/"),
        subject=subject,
        username=username,
    )


def _refused_profile(provider: str) -> dict[str, Any]:
    label = external_auth_provider_display_name(provider)
    return {"ok": False, "error": f"This {label} account is not allowed to sign in.", "status_code": 403}


def _authorize_external_profile(settings: TrainingHubSettings, profile: ExternalAuthProfile) -> dict[str, Any]:
    if profile.provider == EXTERNAL_AUTH_PROVIDER_GITHUB:
        if _open_to_all_github_accounts(settings):
            return {"ok": True}
        allowed_subjects = settings.github_oauth_allowed_subjects
        allowed_usernames = settings.github_oauth_allowed_logins
    elif profile.provider == EXTERNAL_AUTH_PROVIDER_AUTHELIA:
        allowed_subjects = settings.authelia_oidc_allowed_subjects
        allowed_usernames = settings.authelia_oidc_allowed_usernames
    else:
        return {"ok": False, "error": "External provider is not supported.", "status_code": 404}

    if str(profile.subject or "").strip() in allowed_subjects:
        return {"ok": True}
    if str(profile.username or "").strip().lower() in allowed_usernames:
        return {"ok": True, "by_username_only": True}
    return _refused_profile(profile.provider)


def _username_belongs_to_another_identity(settings: TrainingHubSettings, profile: ExternalAuthProfile) -> bool:
    """Whether the allowed user name was last used by somebody else.

    GitHub hands out a released name again. The person who signs in with it then is not the one the operator
    allowed. Authelia keeps the id of a name, so a new id there only means that its storage is new.
    """
    if profile.provider != EXTERNAL_AUTH_PROVIDER_GITHUB:
        return False
    username = str(profile.username or "").strip().lower()[:_MAX_USERNAME_LENGTH]
    with sqlite3.connect(settings.database_path) as connection:
        rows = connection.execute(
            "SELECT username, subject FROM external_identities WHERE provider = ? AND issuer = ? AND username = ?",
            (profile.provider, profile.issuer, username),
        ).fetchall()
    owners = {str(subject) for name, subject in rows if str(name) == username}
    return bool(owners) and str(profile.subject) not in owners


def _log_access_warnings(settings: TrainingHubSettings) -> None:
    """Point the operator to settings that work but are weaker than they could be."""
    if settings.github_oauth_enabled and settings.github_oauth_allowed_logins and not _open_to_all_github_accounts(settings):
        logger.warning(
            "TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS allows people by GitHub user name. Names can change hands, "
            "TRAINING_HUB_GITHUB_OAUTH_ALLOWED_SUBJECTS with the numeric account id is safer."
        )
    if settings.authelia_oidc_enabled and settings.is_production and not settings.authelia_oidc_issuer_url.lower().startswith("https://"):
        logger.warning("TRAINING_HUB_AUTHELIA_OIDC_ISSUER_URL does not use https, so sign-ins are sent unencrypted.")
    if settings.external_auth_enabled and _effective_registration_mode(settings.registration_mode, {}) != "open":
        logger.warning(
            "TRAINING_HUB_REGISTRATION_MODE is not 'open': only existing accounts and the people in "
            "TRAINING_HUB_ADMIN_SUBJECTS can sign in."
        )
    with sqlite3.connect(settings.database_path) as connection:
        has_accounts = connection.execute("SELECT id FROM users LIMIT 1").fetchone() is not None
        if has_accounts and not _has_admin(connection):
            logger.warning(
                "This hub has no admin. The first person in TRAINING_HUB_ADMIN_SUBJECTS who signs in becomes one."
            )


def _end_sessions_without_allowed_identity(settings: TrainingHubSettings) -> int:
    """End the sessions of everybody who could not sign in any more. Runs at startup, when an allowlist can have changed."""
    if not settings.external_auth_enabled:
        return 0
    now_iso = _now_utc_iso()
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        signed_in = {
            int(row["user_id"])
            for row in connection.execute(
                "SELECT DISTINCT user_id FROM sessions WHERE revoked_at IS NULL AND expires_at > ?", (now_iso,)
            ).fetchall()
        }
        if not signed_in:
            return 0
        allowed = set()
        for row in connection.execute(
            "SELECT user_id, provider, issuer, subject, username FROM external_identities"
        ).fetchall():
            profile = ExternalAuthProfile(
                provider=str(row["provider"]),
                issuer=str(row["issuer"]),
                subject=str(row["subject"]),
                username=str(row["username"] or ""),
            )
            if external_auth_provider_enabled(settings, profile.provider) and bool(
                _authorize_external_profile(settings, profile).get("ok")
            ):
                allowed.add(int(row["user_id"]))
        refused = sorted(signed_in - allowed)
        for user_id in refused:
            connection.execute(
                "UPDATE sessions SET revoked_at = ?, revoke_reason = 'not-allowed' WHERE user_id = ? AND revoked_at IS NULL",
                (now_iso, user_id),
            )
        connection.commit()
    return len(refused)


def _upsert_external_identity_user(settings: TrainingHubSettings, profile: ExternalAuthProfile) -> dict[str, Any]:
    """Find or create the local account of an allowed identity. Refused sign-ins change nothing."""
    # The lock orders first sign-ins, so that only one of them can become the first admin.
    with _SIGN_IN_LOCK:
        try:
            return _sign_in_external_identity(settings, profile)
        except Exception as exc:
            if not sqlite3.is_unique_violation(exc):
                raise
        # Another process has just created the same account.
        return _sign_in_external_identity(settings, profile)


def _sign_in_external_identity(settings: TrainingHubSettings, profile: ExternalAuthProfile) -> dict[str, Any]:
    provider_username = str(profile.username or "").strip().lower()
    policies = _access_policies(settings)
    login_disabled = bool(policies.get(ACCESS_POLICY_DISABLE_LOGIN_NON_ADMIN))
    signup_open = _effective_registration_mode(settings.registration_mode, policies) == "open"
    now_iso = _now_utc_iso()

    def _login_disabled(user_id: int | None) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "Only admins can sign in at the moment.",
            "status_code": 403,
            "blocked_by_policy": True,
            "user_id": user_id,
        }

    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        user = _user_for_identity(connection, profile)
        if user is _AMBIGUOUS:
            return _unclear_identity()
        if user is not None:
            user_id = int(user["id"])
            is_admin = int(user["is_admin"]) == 1
            if not is_admin and profile.subject in settings.admin_subjects and not _has_admin(connection):
                # The setting was wrong when the account was created. Nobody else could correct that.
                connection.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (user_id,))
                is_admin = True
                logger.warning("Account %s became admin, because it is in the admin settings and there was no admin.", user_id)
            if login_disabled and not is_admin:
                return _login_disabled(user_id)
            connection.execute(
                """
                UPDATE external_identities
                SET username = ?
                WHERE provider = ? AND issuer = ? AND subject = ?
                """,
                (
                    provider_username[:_MAX_USERNAME_LENGTH],
                    profile.provider,
                    profile.issuer,
                    profile.subject,
                ),
            )
            connection.commit()
            return {"ok": True, "user_id": user_id}

        username = _unique_external_username(
            connection, preferred_username=provider_username, provider=profile.provider
        )
        is_admin = _should_be_admin(settings, profile, connection)
        if login_disabled and not is_admin:
            return _login_disabled(None)
        if not signup_open and not is_admin:
            return {"ok": False, "error": "New accounts cannot be created at the moment.", "status_code": 403}
        user_id = int(
            connection.execute(
                "INSERT INTO users (created_at, username, password_hash, is_admin) VALUES (?, ?, '', ?)",
                (now_iso, username, 1 if is_admin else 0),
            ).lastrowid
        )
        connection.execute(
            """
            INSERT INTO external_identities (created_at, updated_at, user_id, provider, issuer, subject, username)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso,
                now_iso,
                user_id,
                profile.provider,
                profile.issuer,
                profile.subject,
                provider_username[:_MAX_USERNAME_LENGTH],
            ),
        )
        connection.commit()
    return {"ok": True, "user_id": user_id}


def _user_for_identity(connection, profile: ExternalAuthProfile) -> Any:
    """Return the linked account, ``None`` if there is none, or ``_AMBIGUOUS``.

    MariaDB compares text without regard to case and accents, a provider does not. An identity that only
    almost matches belongs to somebody else, and the unique index does not allow a second one next to it.
    """
    row = connection.execute(
        """
        SELECT u.id, u.is_admin, ei.issuer, ei.subject
        FROM external_identities ei
        JOIN users u ON u.id = ei.user_id
        WHERE ei.provider = ? AND ei.issuer = ? AND ei.subject = ?
        """,
        (profile.provider, profile.issuer, profile.subject),
    ).fetchone()
    if row is None:
        return None
    if str(row["issuer"]) != profile.issuer or str(row["subject"]) != profile.subject:
        return _AMBIGUOUS
    return row


def _unclear_identity() -> dict[str, Any]:
    return {
        "ok": False,
        "error": "This identity is too similar to one that belongs to another account.",
        "status_code": 403,
    }


def lookup_external_identity_user(settings: TrainingHubSettings, profile: ExternalAuthProfile) -> dict[str, Any]:
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        user = _user_for_identity(connection, profile)
    if user is None or user is _AMBIGUOUS:
        return {
            "ok": False,
            "error": "The external identity is not linked to a local account.",
            "status_code": 403,
        }
    return {"ok": True, "user_id": int(user["id"])}


def external_identities_for_user(settings: TrainingHubSettings, user_id: int) -> list[dict[str, Any]]:
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT id, provider, issuer, subject, username
            FROM external_identities
            WHERE user_id = ?
            ORDER BY provider ASC, id ASC
            """,
            (int(user_id),),
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "provider": str(row["provider"]),
            "provider_label": external_auth_provider_display_name(str(row["provider"])),
            "issuer": str(row["issuer"]),
            "subject": str(row["subject"]),
            "username": str(row["username"] or ""),
        }
        for row in rows
    ]


def _should_be_admin(settings: TrainingHubSettings, profile: ExternalAuthProfile, connection) -> bool:
    """Decide with the id. User names can change hands, and with them the hub would."""
    if settings.admin_subjects:
        return profile.subject in settings.admin_subjects
    # Without that setting, which production refuses to start without, the first account runs the hub.
    return not _has_admin(connection)


def _has_admin(connection) -> bool:
    """Admins of older releases who never linked a sign-in do not count, because they cannot get in any more."""
    return (
        connection.execute(
            """
            SELECT 1
            FROM users
            JOIN external_identities ON external_identities.user_id = users.id
            WHERE users.is_admin = 1
            LIMIT 1
            """
        ).fetchone()
        is not None
    )


def _unique_external_username(
    connection,
    *,
    preferred_username: str,
    provider: str,
) -> str:
    bases = [
        preferred_username,
        f"{provider}-user",
    ]
    for base in bases:
        candidate = _sanitize_external_username(base)
        if candidate:
            available = _first_available_username(connection, candidate)
            if available:
                return available
    return _first_available_username(connection, "user") or "user"


def _sanitize_external_username(value: str) -> str:
    lowered = str(value or "").strip().lower()
    if not lowered:
        return ""
    normalized = re.sub(r"[^a-z0-9_-]+", "-", lowered).strip("-_")
    normalized = normalized[:32]
    if len(normalized) < 3:
        return ""
    return normalized if _normalize_username(normalized) else ""


def _normalize_username(value: str) -> str:
    normalized = (value or "").strip().lower()
    return normalized if re.fullmatch(r"[a-z0-9_-]{3,32}", normalized) else ""


def _first_available_username(connection, base_username: str) -> str | None:
    candidate = _normalize_username(base_username)
    if candidate and _username_available(connection, candidate):
        return candidate

    trimmed_base = base_username[:24].rstrip("-_") or "user"
    for suffix in range(1, 1000):
        candidate = _normalize_username(f"{trimmed_base}-{suffix}")
        if candidate and _username_available(connection, candidate):
            return candidate
    return None


def _username_available(connection, username: str) -> bool:
    row = connection.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
    return row is None
