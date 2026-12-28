"""Local human authentication. Only password verifiers and public keys persist.

Routers must authenticate administrative actions and use set_auth_mode for mode
changes. A successful strict-mode proof authorizes only the current action.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time

import webauthn
from webauthn.helpers import bytes_to_base64url, options_to_json_dict, parse_client_data_json
from webauthn.helpers.structs import (
    AuthenticatorAttachment, AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
    PublicKeyCredentialHint, UserVerificationRequirement,
)

from .. import config, db

_lock = threading.RLock()
_CHALLENGE_TTL = 120
_challenges: dict[bytes, tuple[str, str, float]] = {}


def validate_local_request(*, host: str, origin: str, client_ip: str) -> None:
    """Use the transport peer, never X-Forwarded-For. No IP literals as RP hosts."""
    if not all(isinstance(v, str) for v in (host, origin, client_ip)):
        raise PermissionError("Missing local request context")
    if client_ip.startswith("[") and client_ip.endswith("]"):
        client_ip = client_ip[1:-1]
    try:
        peer = ipaddress.ip_address(client_ip)
    except ValueError:
        raise PermissionError("Invalid peer") from None
    match = re.fullmatch(r"localhost(?::([1-9][0-9]{0,4}))?", host, re.I | re.ASCII)
    if (not peer.is_loopback or "%" in client_ip or not match
            or int(match[1] or 0) > 65535
            or origin not in ("http://" + host.lower(), "https://" + host.lower())):
        raise PermissionError("Localhost request required")


class UnlockSessionManager:
    """One process-wide, bounded set of non-sliding grants. No cookie transport."""

    _tokens: dict[str, tuple[str, float]] = {}

    def _settings(self) -> dict:
        settings = config.load_settings()
        if settings["auth_mode"] != "session_unlock":
            self.revoke_all()
            raise PermissionError("Unlock sessions disabled")
        now = time.monotonic()
        for key, (_, deadline) in list(self._tokens.items()):
            if deadline <= now:
                del self._tokens[key]
        return settings

    def issue(self, *, host: str, origin: str, client_ip: str) -> str:
        """Trusted internal operation after successful proof under _lock."""
        with _lock:
            validate_local_request(host=host, origin=origin, client_ip=client_ip)
            minutes = self._settings()["unlock_ttl_minutes"]
            if minutes <= 0:
                raise PermissionError("Unlock sessions disabled")
            if len(self._tokens) >= 8:
                del self._tokens[next(iter(self._tokens))]
            token = secrets.token_urlsafe(32)
            self._tokens[token] = (origin, time.monotonic() + 60 * minutes)
            return token

    def validate(self, token: str, *, host: str, origin: str, client_ip: str) -> bool:
        with _lock:
            try:
                self._settings()
                validate_local_request(host=host, origin=origin, client_ip=client_ip)
            except PermissionError:
                return False
            grant = self._tokens.get(token) if isinstance(token, str) else None
            return bool(grant and grant[0] == origin and time.monotonic() < grant[1])

    def revoke_all(self) -> None:
        with _lock:
            self._tokens.clear()


unlock_sessions = UnlockSessionManager()


def lock() -> None:
    with _lock:
        unlock_sessions.revoke_all()
        _challenges.clear()


def set_auth_mode(mode: str) -> dict:
    if mode not in ("strict", "session_unlock"):
        raise ValueError("Unknown auth mode")
    with _lock:
        settings = config.save_settings({"auth_mode": mode})
        if mode == "strict":
            lock()
        return settings


def _verifier(password: str, salt: bytes) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("Password required")
    return hashlib.scrypt(password.encode(encoding="utf-8"), salt=salt, n=2**17,
                          r=8, p=1, maxmem=256 * 1024**2, dklen=32).hex()


def setup_password(password: str) -> None:
    with _lock:
        salt = secrets.token_bytes(16)
        verifier = _verifier(password, salt)
        with db.db_session(write=True) as conn:
            result = conn.execute(
                "INSERT INTO auth_config(id,password_hash,password_salt,user_id) VALUES(1,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash, "
                "password_salt=excluded.password_salt, user_id=COALESCE(user_id,excluded.user_id), "
                "updated_at=? WHERE password_hash IS NULL",
                (verifier, salt.hex(), secrets.token_hex(32), db.now_iso()),
            )
            if not result.rowcount:
                raise ValueError("Password already configured")
        lock()


def verify_password(password: str) -> bool:
    with _lock:
        with db.db_session() as conn:
            row = conn.execute("SELECT password_hash,password_salt FROM auth_config WHERE id=1").fetchone()
        if not row or not row["password_hash"] or not password:
            return False
        actual = _verifier(password, bytes.fromhex(row["password_salt"]))
        return hmac.compare_digest(actual, row["password_hash"])


def change_password(old_password: str, new_password: str) -> None:
    with _lock:
        if not verify_password(old_password):
            raise PermissionError("Authentication failed")
        salt = secrets.token_bytes(16)
        verifier = _verifier(new_password, salt)
        with db.db_session(write=True) as conn:
            conn.execute("UPDATE auth_config SET password_hash=?,password_salt=?,updated_at=? WHERE id=1",
                         (verifier, salt.hex(), db.now_iso()))
        lock()


def unlock_with_password(password: str, *, host: str, origin: str, client_ip: str) -> str:
    with _lock:
        validate_local_request(host=host, origin=origin, client_ip=client_ip)
        if not verify_password(password):
            raise PermissionError("Authentication failed")
        return unlock_sessions.issue(host=host, origin=origin, client_ip=client_ip)


def _remember(options, purpose: str, origin: str) -> dict:
    if len(_challenges) >= 32:
        del _challenges[next(iter(_challenges))]
    _challenges[options.challenge] = (purpose, origin, time.monotonic() + _CHALLENGE_TTL)
    return options_to_json_dict(options)


def _consume(credential: dict, purpose: str, origin: str) -> bytes:
    data = parse_client_data_json(webauthn.base64url_to_bytes(credential["response"]["clientDataJSON"]))
    pending = _challenges.pop(data.challenge, None)
    if (not pending or pending[:2] != (purpose, origin) or pending[2] <= time.monotonic()
            or data.origin != origin or data.cross_origin):
        raise PermissionError("Invalid or expired challenge")
    return data.challenge


def _credentials(conn) -> list[PublicKeyCredentialDescriptor]:
    return [PublicKeyCredentialDescriptor(id=webauthn.base64url_to_bytes(row[0]))
            for row in conn.execute("SELECT credential_id FROM webauthn_credentials")]


def begin_registration(password: str, *, host: str, origin: str, client_ip: str) -> dict:
    validate_local_request(host=host, origin=origin, client_ip=client_ip)
    with _lock:
        if not verify_password(password):
            raise PermissionError("Authentication failed")
        with db.db_session() as conn:
            user_id = conn.execute("SELECT user_id FROM auth_config WHERE id=1").fetchone()[0]
            existing = _credentials(conn)
        options = webauthn.generate_registration_options(
            rp_id="localhost", rp_name="AgentDeck", user_name=config.HUMAN_HANDLE,
            user_id=bytes.fromhex(user_id), exclude_credentials=existing,
            timeout=_CHALLENGE_TTL * 1000, hints=[PublicKeyCredentialHint.CLIENT_DEVICE],
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.PLATFORM,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
        )
        return _remember(options, "register", origin)


def finish_registration(credential: dict, *, host: str, origin: str, client_ip: str,
                        label: str = "Windows Hello") -> str:
    validate_local_request(host=host, origin=origin, client_ip=client_ip)
    with _lock:
        result = webauthn.verify_registration_response(
            credential=credential, expected_challenge=_consume(credential, "register", origin),
            expected_origin=origin, expected_rp_id="localhost", require_user_verification=True,
        )
        credential_id = bytes_to_base64url(result.credential_id)
        transports = [t for t in credential["response"].get("transports", [])
                      if t in ("internal", "usb", "nfc", "ble", "hybrid")]
        with db.db_session(write=True) as conn:
            conn.execute(
                "INSERT INTO webauthn_credentials(credential_id,public_key,sign_count,transports,label) "
                "VALUES(?,?,?,?,?)",
                (credential_id, result.credential_public_key, result.sign_count,
                 json.dumps(transports), label),
            )
        return credential_id


def begin_authentication(*, host: str, origin: str, client_ip: str) -> dict:
    validate_local_request(host=host, origin=origin, client_ip=client_ip)
    with _lock:
        with db.db_session() as conn:
            existing = _credentials(conn)
        if not existing:
            raise PermissionError("No registered authenticator")
        options = webauthn.generate_authentication_options(
            rp_id="localhost", allow_credentials=existing, timeout=_CHALLENGE_TTL * 1000,
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        return _remember(options, "authenticate", origin)


def finish_authentication(credential: dict, *, host: str, origin: str, client_ip: str,
                          unlock: bool = False) -> str | None:
    """Success returns None for a single action, or an explicitly requested unlock grant."""
    validate_local_request(host=host, origin=origin, client_ip=client_ip)
    with _lock:
        challenge = _consume(credential, "authenticate", origin)
        with db.db_session(write=True) as conn:
            row = conn.execute("SELECT * FROM webauthn_credentials WHERE credential_id=?",
                               (credential["id"],)).fetchone()
            if not row:
                raise PermissionError("Unknown authenticator")
            # The library permits 0 -> 0 for counterless Windows Hello devices.
            result = webauthn.verify_authentication_response(
                credential=credential, expected_challenge=challenge, expected_origin=origin,
                expected_rp_id="localhost", credential_public_key=row["public_key"],
                credential_current_sign_count=row["sign_count"], require_user_verification=True,
            )
            conn.execute("UPDATE webauthn_credentials SET sign_count=?,last_used_at=? "
                         "WHERE credential_id=?", (result.new_sign_count, db.now_iso(), credential["id"]))
        if unlock:
            return unlock_sessions.issue(host=host, origin=origin, client_ip=client_ip)
        return None


def delete_credential(credential_id: str) -> bool:
    with _lock:
        with db.db_session(write=True) as conn:
            deleted = conn.execute("DELETE FROM webauthn_credentials WHERE credential_id=?",
                                   (credential_id,)).rowcount
        lock()
        return bool(deleted)
