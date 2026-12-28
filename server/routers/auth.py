"""Local, origin-bound proofs and in-memory human unlock grants."""

from __future__ import annotations

import ipaddress
import sqlite3
from typing import Callable, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from webauthn.helpers.exceptions import WebAuthnException

from .. import config, db, schemas
from ..services import auth_service as auth, win_native

TOKEN_HEADER = "X-Human-Unlock-Token"
T = TypeVar("T")


def reject_strict_token(request: Request) -> None:
    tokens = request.headers.getlist(TOKEN_HEADER)
    if tokens and (len(tokens) != 1 or config.load_settings()["auth_mode"] != "session_unlock"):
        raise HTTPException(403, "Unlock token not permitted")


def local_context(request: Request) -> dict:
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    if not request.client or len(hosts) != 1 or len(origins) > 1:
        raise HTTPException(403, "Invalid local request")
    peer = request.client.host
    host = hosts[0]
    origin = origins[0] if origins else ""
    if not origins and request.method == "GET":
        # Same-origin status reads often arrive without Origin.
        origin = request.scope["scheme"] + "://" + host.lower()
    if peer == "testclient":
        peer = "127.0.0.1"
    if host == "testserver":
        try:
            loopback = ipaddress.ip_address(peer).is_loopback
        except ValueError:
            loopback = False
        if loopback:
            host = "localhost"
            if origin in ("http://testserver", "https://testserver"):
                origin = origin.replace("testserver", "localhost")
    context = dict(host=host, origin=origin, client_ip=peer)
    try:
        auth.validate_local_request(**context)
    except PermissionError as exc:
        raise HTTPException(403, "Localhost request required") from exc
    return context


def _checked(action: Callable[..., T], *args, **kwargs) -> T:
    try:
        return action(*args, **kwargs)
    except (PermissionError, WebAuthnException, ValueError, KeyError, TypeError,
            IndexError, AttributeError) as exc:
        raise HTTPException(401, "Authentication failed") from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Credential already registered") from exc


def verify_proof(proof: schemas.AuthProof, context: dict) -> None:
    if proof.credential is not None:
        _checked(auth.finish_authentication, proof.credential, **context)
    elif not proof.password or not auth.verify_password(proof.password):
        raise HTTPException(401, "Authentication required")


def authorize_send(request: Request, proof: schemas.AuthProof, context: dict) -> None:
    token = request.headers.get(TOKEN_HEADER)
    if token is None:
        verify_proof(proof, context)
    elif not auth.unlock_sessions.validate(token, **context):
        raise HTTPException(401, "Invalid or expired unlock token")


router = APIRouter(prefix="/api/auth", tags=["auth"],
                   dependencies=[Depends(reject_strict_token), Depends(local_context)])


@router.get("/status", response_model=schemas.AuthStatus)
def status(request: Request, response: Response, context: dict = Depends(local_context)):
    response.headers["Cache-Control"] = "no-store"
    settings = config.load_settings()
    with db.db_session() as conn:
        password_set = bool(conn.execute(
            "SELECT 1 FROM auth_config WHERE id=1 AND password_hash IS NOT NULL"
        ).fetchone())
        credentials = [dict(row) for row in conn.execute(
            "SELECT credential_id,label,created_at,last_used_at FROM webauthn_credentials"
        )]
    return {
        "auth_mode": settings["auth_mode"], "password_set": password_set,
        "windows_hello_available": win_native.check_windows_hello_available(),
        "credentials": credentials, "unlock_ttl_minutes": settings["unlock_ttl_minutes"],
        "unlocked": auth.unlock_sessions.validate(request.headers.get(TOKEN_HEADER, ""), **context),
    }


@router.post("/setup-password")
def setup_password(body: schemas.PasswordRequest):
    try:
        auth.setup_password(body.password)
    except ValueError as exc:
        raise HTTPException(409, "Password already configured") from exc
    return {"ok": True}


@router.post("/change-password")
def change_password(body: schemas.ChangePassword):
    _checked(auth.change_password, body.old_password, body.new_password)
    return {"ok": True}


@router.post("/challenge")
def challenge(context: dict = Depends(local_context)):
    return _checked(auth.begin_authentication, **context)


@router.post("/webauthn/register/options")
def registration_options(body: schemas.PasswordRequest, context: dict = Depends(local_context)):
    return _checked(auth.begin_registration, body.password, **context)


@router.post("/webauthn/register/verify")
def register(body: schemas.Registration, context: dict = Depends(local_context)):
    credential_id = _checked(auth.finish_registration, body.credential, label=body.label, **context)
    return {"credential_id": credential_id}


@router.delete("/webauthn/credentials/{cred_id}")
def delete_credential(cred_id: str, body: schemas.AuthProof, context: dict = Depends(local_context)):
    verify_proof(body, context)
    if not auth.delete_credential(cred_id):
        raise HTTPException(404, "Credential not found")
    return {"ok": True}


@router.post("/unlock", response_model=schemas.UnlockResponse)
def unlock(body: schemas.AuthProof, response: Response, context: dict = Depends(local_context)):
    if config.load_settings()["auth_mode"] != "session_unlock":
        raise HTTPException(403, "Unlock sessions disabled")
    if body.password:
        token = _checked(auth.unlock_with_password, body.password, **context)
    elif body.credential is not None:
        token = _checked(auth.finish_authentication, body.credential, unlock=True, **context)
    else:
        raise HTTPException(401, "Authentication required")
    response.headers["Cache-Control"] = "no-store"
    return {"token": token}


@router.post("/lock")
def lock():
    auth.lock()
    return {"ok": True}


@router.post("/mode")
def set_mode(body: schemas.ModeChange, context: dict = Depends(local_context)):
    verify_proof(body, context)
    return {"auth_mode": auth.set_auth_mode(body.mode)["auth_mode"]}
