"""OpenAI ChatGPT/Codex OAuth helper for local hosted-model runs."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse, parse_qs

import httpx
from pydantic import BaseModel, ConfigDict

from app.shared.config import Settings

OPENAI_AUTH_ISSUER = "https://auth.openai.com"
OPENAI_AUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
OPENAI_CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
OPENAI_CODEX_RESPONSES_URL = f"{OPENAI_CODEX_BASE_URL}/responses"
OPENAI_OAUTH_CALLBACK_HOST = "127.0.0.1"
OPENAI_OAUTH_CALLBACK_PORT = 1455


class OpenAICodexAuthError(RuntimeError):
    """Raised when OpenAI ChatGPT/Codex OAuth setup or refresh fails."""


class OpenAICodexOAuthCredentials(BaseModel):
    """Stored OAuth credentials for ChatGPT/Codex hosted access."""

    model_config = ConfigDict(extra="ignore")

    access_token: str
    refresh_token: str
    expires_at: int
    account_id: str | None = None
    id_token: str | None = None


@dataclass
class _PendingOAuthResult:
    event: threading.Event
    payload: dict[str, str | None]


class OpenAICodexOAuthAuthenticator:
    """Persist and refresh ChatGPT/Codex OAuth credentials locally."""

    def __init__(self, *, settings: Settings, token_path_override: Path | None = None) -> None:
        self.settings = settings
        self.token_path_override = token_path_override

    def authenticate_interactively(self, *, open_browser: bool = True) -> Path:
        if self.settings.openai_auth_mode.strip().lower() != "chatgpt_oauth":
            raise OpenAICodexAuthError(
                "Set SAI_OPENAI_AUTH_MODE=chatgpt_oauth before running OpenAI provider authentication."
            )
        callback = _PendingOAuthResult(event=threading.Event(), payload={})
        pkce = _generate_pkce_codes()
        state = _generate_state()
        redirect_uri = self._redirect_uri()
        server = self._start_callback_server(callback=callback, expected_state=state)
        try:
            auth_url = _build_authorize_url(redirect_uri=redirect_uri, pkce=pkce, state=state)
            if open_browser:
                webbrowser.open(auth_url)
            if not callback.event.wait(timeout=300):
                raise OpenAICodexAuthError("OpenAI OAuth callback timed out after 5 minutes.")
            error = _optional_str(callback.payload.get("error"))
            if error:
                raise OpenAICodexAuthError(error)
            code = _optional_str(callback.payload.get("code"))
            if not code:
                raise OpenAICodexAuthError("OpenAI OAuth callback did not include an authorization code.")
            tokens = self._exchange_code_for_tokens(code=code, redirect_uri=redirect_uri, pkce=pkce)
            self._persist_credentials(tokens)
            return self._token_path()
        finally:
            server.shutdown()
            server.server_close()

    def import_codex_cli_auth(self) -> Path:
        credentials = self._load_codex_cli_credentials()
        self._persist_credentials(credentials)
        return self._token_path()

    def auth_summary(self) -> dict[str, str]:
        summary = {
            "auth_mode": self.settings.openai_auth_mode,
            "token_path": str(self._token_path()),
            "base_url": OPENAI_CODEX_BASE_URL,
        }
        if self._token_path().exists():
            credentials = self._load_credentials()
            summary["account_id"] = credentials.account_id or ""
            summary["expires_at"] = str(credentials.expires_at)
        return summary

    def get_valid_access_token(self) -> str:
        credentials = self._load_credentials()
        if credentials.expires_at <= int(time.time()) + 60:
            credentials = self._refresh_credentials(credentials)
        return credentials.access_token

    def get_account_id(self) -> str | None:
        credentials = self._load_credentials()
        return credentials.account_id

    def _refresh_credentials(
        self,
        credentials: OpenAICodexOAuthCredentials,
    ) -> OpenAICodexOAuthCredentials:
        response = httpx.post(
            f"{OPENAI_AUTH_ISSUER}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": credentials.refresh_token,
                "client_id": OPENAI_AUTH_CLIENT_ID,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=45,
        )
        if response.status_code >= 400:
            raise OpenAICodexAuthError(
                f"OpenAI OAuth token refresh failed: {response.status_code} {response.text}"
            )
        payload = response.json()
        refreshed = OpenAICodexOAuthCredentials(
            access_token=str(payload["access_token"]),
            refresh_token=str(payload.get("refresh_token") or credentials.refresh_token),
            expires_at=int(time.time()) + int(payload.get("expires_in", 3600)),
            account_id=_extract_account_id(payload) or credentials.account_id,
            id_token=_optional_str(payload.get("id_token")) or credentials.id_token,
        )
        self._persist_credentials(refreshed)
        return refreshed

    def _exchange_code_for_tokens(
        self,
        *,
        code: str,
        redirect_uri: str,
        pkce: tuple[str, str],
    ) -> OpenAICodexOAuthCredentials:
        verifier, _challenge = pkce
        response = httpx.post(
            f"{OPENAI_AUTH_ISSUER}/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": OPENAI_AUTH_CLIENT_ID,
                "code_verifier": verifier,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=45,
        )
        if response.status_code >= 400:
            raise OpenAICodexAuthError(
                f"OpenAI OAuth token exchange failed: {response.status_code} {response.text}"
            )
        payload = response.json()
        return OpenAICodexOAuthCredentials(
            access_token=str(payload["access_token"]),
            refresh_token=str(payload["refresh_token"]),
            expires_at=int(time.time()) + int(payload.get("expires_in", 3600)),
            account_id=_extract_account_id(payload),
            id_token=_optional_str(payload.get("id_token")),
        )

    def _start_callback_server(
        self,
        *,
        callback: _PendingOAuthResult,
        expected_state: str,
    ) -> HTTPServer:
        expected_redirect_path = "/auth/callback"

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path != expected_redirect_path:
                    self.send_response(404)
                    self.end_headers()
                    return
                query = parse_qs(parsed.query)
                state = _optional_str((query.get("state") or [None])[0])
                code = _optional_str((query.get("code") or [None])[0])
                error = _optional_str((query.get("error_description") or query.get("error") or [None])[0])
                if state != expected_state:
                    callback.payload.update({"error": "OpenAI OAuth state mismatch."})
                elif error:
                    callback.payload.update({"error": error})
                else:
                    callback.payload.update({"code": code})
                callback.event.set()
                body = (
                    "SAI OpenAI authentication complete. You can close this window."
                    if not callback.payload.get("error")
                    else f"SAI OpenAI authentication failed: {callback.payload['error']}"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode("utf-8"))

            def log_message(self, format: str, *args: object) -> None:  # noqa: A003
                del format, args
                return None

        server = HTTPServer((OPENAI_OAUTH_CALLBACK_HOST, OPENAI_OAUTH_CALLBACK_PORT), CallbackHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def _load_credentials(self) -> OpenAICodexOAuthCredentials:
        token_path = self._token_path()
        if not token_path.exists():
            raise OpenAICodexAuthError(
                "No OpenAI ChatGPT OAuth credentials were found. Authenticate first at /api/providers/openai/authenticate."
            )
        try:
            payload = json.loads(token_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise OpenAICodexAuthError(
                f"OpenAI OAuth credential file could not be read: {token_path}"
            ) from exc
        return OpenAICodexOAuthCredentials.model_validate(payload)

    def _load_codex_cli_credentials(self) -> OpenAICodexOAuthCredentials:
        codex_auth_path = Path.home() / ".codex" / "auth.json"
        if not codex_auth_path.exists():
            raise OpenAICodexAuthError(
                f"Codex CLI auth file was not found at {codex_auth_path}."
            )
        try:
            payload = json.loads(codex_auth_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise OpenAICodexAuthError(
                f"Codex CLI auth file could not be read: {codex_auth_path}"
            ) from exc
        if _optional_str(payload.get("auth_mode")) != "chatgpt":
            raise OpenAICodexAuthError(
                "Codex CLI is not configured for ChatGPT auth mode."
            )
        tokens = payload.get("tokens")
        if not isinstance(tokens, dict):
            raise OpenAICodexAuthError("Codex CLI auth file does not contain an OAuth token payload.")
        access_token = _optional_str(tokens.get("access_token"))
        refresh_token = _optional_str(tokens.get("refresh_token"))
        if not access_token or not refresh_token:
            raise OpenAICodexAuthError("Codex CLI auth file is missing required OAuth tokens.")
        expires_at = _extract_token_expiry(access_token)
        if expires_at is None:
            expires_at = int(time.time()) + 1800
        return OpenAICodexOAuthCredentials(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            account_id=_optional_str(tokens.get("account_id")) or _extract_account_id(tokens),
            id_token=_optional_str(tokens.get("id_token")),
        )

    def _persist_credentials(self, credentials: OpenAICodexOAuthCredentials) -> None:
        token_path = self._token_path()
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(credentials.model_dump_json(indent=2), encoding="utf-8")

    def _token_path(self) -> Path:
        if self.token_path_override is not None:
            return self.token_path_override.expanduser()
        return self.settings.openai_oauth_token_path.expanduser()

    @staticmethod
    def _redirect_uri() -> str:
        return f"http://{OPENAI_OAUTH_CALLBACK_HOST}:{OPENAI_OAUTH_CALLBACK_PORT}/auth/callback"


def _generate_pkce_codes() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("utf-8")).digest()
    ).decode("utf-8").rstrip("=")
    return verifier, challenge


def _generate_state() -> str:
    return secrets.token_urlsafe(32)


def _build_authorize_url(*, redirect_uri: str, pkce: tuple[str, str], state: str) -> str:
    _verifier, challenge = pkce
    return (
        f"{OPENAI_AUTH_ISSUER}/oauth/authorize?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": OPENAI_AUTH_CLIENT_ID,
                "redirect_uri": redirect_uri,
                "scope": "openid profile email offline_access",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "id_token_add_organizations": "true",
                "codex_cli_simplified_flow": "true",
                "state": state,
                "originator": "sai-baseversion",
            }
        )
    )


def _extract_account_id(payload: dict[str, Any]) -> str | None:
    for token_key in ("id_token", "access_token"):
        token = _optional_str(payload.get(token_key))
        if not token:
            continue
        claims = _parse_jwt_claims(token)
        account_id = _extract_account_id_from_claims(claims)
        if account_id:
            return account_id
    return None


def _extract_token_expiry(token: str) -> int | None:
    claims = _parse_jwt_claims(token)
    exp = claims.get("exp") if isinstance(claims, dict) else None
    if isinstance(exp, int):
        return exp
    if isinstance(exp, float):
        return int(exp)
    return None


def _parse_jwt_claims(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return {}


def _extract_account_id_from_claims(claims: dict[str, Any]) -> str | None:
    if not isinstance(claims, dict):
        return None
    direct = _optional_str(claims.get("chatgpt_account_id"))
    if direct:
        return direct
    api_auth = claims.get("https://api.openai.com/auth")
    if isinstance(api_auth, dict):
        nested = _optional_str(api_auth.get("chatgpt_account_id"))
        if nested:
            return nested
    organizations = claims.get("organizations")
    if isinstance(organizations, list) and organizations:
        first = organizations[0]
        if isinstance(first, dict):
            return _optional_str(first.get("id"))
    return None


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
