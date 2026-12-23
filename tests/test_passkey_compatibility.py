"""Passkeys have to survive an update of the webauthn package and the way back."""
from __future__ import annotations

import base64
import hashlib
import json
import struct
from pathlib import Path

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

from app.training_hub.core import mfa
from app.training_hub.infra import db as sqlite3
from tests.test_external_auth import _create_user, _settings

ORIGIN = "http://testserver"
RP_ID = "testserver"
CREDENTIAL_ID = b"\x07" * 32
USER_PRESENT_AND_VERIFIED = 0x05
ATTESTED_CREDENTIAL_DATA = 0x40

ES256, EDDSA, ES384, ES512 = -7, -8, -35, -36
_CURVES = {
    ES256: (ec.SECP256R1(), 1, 32, hashes.SHA256()),
    ES384: (ec.SECP384R1(), 2, 48, hashes.SHA384()),
    ES512: (ec.SECP521R1(), 3, 66, hashes.SHA512()),
}


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


class _SoftwareAuthenticator:
    """Smallest authenticator that produces real signatures for one credential."""

    def __init__(self, algorithm: int) -> None:
        self.algorithm = algorithm
        if algorithm == EDDSA:
            self._key = ed25519.Ed25519PrivateKey.from_private_bytes(b"\x05" * 32)
            cose_key = {1: 1, 3: EDDSA, -1: 6, -2: self._key.public_key().public_bytes_raw()}
        else:
            curve, cose_curve, size, _digest = _CURVES[algorithm]
            self._key = ec.derive_private_key(20260101, curve)
            point = self._key.public_key().public_numbers()
            cose_key = {1: 2, 3: algorithm, -1: cose_curve, -2: point.x.to_bytes(size), -3: point.y.to_bytes(size)}
        self.cose_public_key = cbor2.dumps(cose_key)

    def _sign(self, message: bytes) -> bytes:
        if self.algorithm == EDDSA:
            return self._key.sign(message)
        return self._key.sign(message, ec.ECDSA(_CURVES[self.algorithm][3]))

    @staticmethod
    def _client_data(kind: str, options: dict) -> bytes:
        return json.dumps({"type": kind, "challenge": options["challenge"], "origin": ORIGIN}).encode()

    def create(self, options: dict) -> dict:
        client_data = self._client_data("webauthn.create", options)
        auth_data = (
            hashlib.sha256(RP_ID.encode()).digest()
            + bytes([USER_PRESENT_AND_VERIFIED | ATTESTED_CREDENTIAL_DATA])
            + struct.pack(">I", 1)
            + b"\x01" * 16
            + struct.pack(">H", len(CREDENTIAL_ID))
            + CREDENTIAL_ID
            + self.cose_public_key
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": _b64(CREDENTIAL_ID),
            "rawId": _b64(CREDENTIAL_ID),
            "type": "public-key",
            "response": {"clientDataJSON": _b64(client_data), "attestationObject": _b64(attestation)},
        }

    def get(self, options: dict, *, sign_count: int) -> dict:
        client_data = self._client_data("webauthn.get", options)
        auth_data = (
            hashlib.sha256(RP_ID.encode()).digest()
            + bytes([USER_PRESENT_AND_VERIFIED])
            + struct.pack(">I", sign_count)
        )
        return {
            "id": _b64(CREDENTIAL_ID),
            "rawId": _b64(CREDENTIAL_ID),
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64(client_data),
                "authenticatorData": _b64(auth_data),
                "signature": _b64(self._sign(auth_data + hashlib.sha256(client_data).digest())),
            },
        }


def _login(settings, user_id: int, authenticator: _SoftwareAuthenticator, *, sign_count: int) -> dict:
    flow = mfa._generate_passkey_auth_options(settings, user_id=user_id, purpose="login")
    credential = authenticator.get(json.loads(flow["options_json"]), sign_count=sign_count)
    return mfa._verify_passkey_authentication(settings, flow_token=flow["flow_token"], credential=credential)


def test_registration_offers_only_algorithms_every_supported_release_can_verify(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    user_id = _create_user(settings, username="owner", email="owner@example.com")

    flow = mfa._generate_passkey_registration_options(settings, user_id=user_id, label="Key")

    offered = [entry["alg"] for entry in json.loads(flow["options_json"])["pubKeyCredParams"]]
    assert offered == [-7, -8, -257]


def test_new_passkey_can_be_registered_and_used(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    user_id = _create_user(settings, username="owner", email="owner@example.com")
    authenticator = _SoftwareAuthenticator(ES256)

    flow = mfa._generate_passkey_registration_options(settings, user_id=user_id, label="Key")
    credential = authenticator.create(json.loads(flow["options_json"]))
    registered = mfa._verify_passkey_registration(
        settings, user_id=user_id, flow_token=flow["token"], credential=credential
    )

    assert registered == {"ok": True, "label": "Key"}
    result = _login(settings, user_id, authenticator, sign_count=2)
    assert result["ok"] is True
    assert result["user_id"] == user_id


def test_registration_rejects_an_algorithm_that_was_not_offered(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    user_id = _create_user(settings, username="owner", email="owner@example.com")

    flow = mfa._generate_passkey_registration_options(settings, user_id=user_id, label="Key")
    credential = _SoftwareAuthenticator(ES384).create(json.loads(flow["options_json"]))
    result = mfa._verify_passkey_registration(
        settings, user_id=user_id, flow_token=flow["token"], credential=credential
    )

    assert result["ok"] is False
    assert result["status_code"] == 400


@pytest.mark.parametrize("algorithm", [ES256, EDDSA, ES512])
def test_passkey_stored_by_an_earlier_release_still_logs_in(tmp_path: Path, algorithm: int) -> None:
    settings = _settings(tmp_path)
    user_id = _create_user(settings, username="owner", email="owner@example.com")
    authenticator = _SoftwareAuthenticator(algorithm)
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            """
            INSERT INTO user_passkeys (
                created_at, user_id, label, credential_id, public_key, sign_count,
                aaguid, credential_device_type, backed_up, last_used_at
            ) VALUES (?, ?, 'Old key', ?, ?, 4, '', 'single_device', 0, NULL)
            """,
            ("2026-01-01T00:00:00Z", user_id, _b64(CREDENTIAL_ID), _b64(authenticator.cose_public_key)),
        )
        connection.commit()

    assert _login(settings, user_id, authenticator, sign_count=5)["ok"] is True
    # A replayed counter means a cloned authenticator and has to stay an error.
    assert _login(settings, user_id, authenticator, sign_count=5)["status_code"] == 400
