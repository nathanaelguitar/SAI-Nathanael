from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from app.connectors.openai_auth import (
    OpenAICodexOAuthAuthenticator,
    OpenAICodexOAuthCredentials,
    _extract_account_id_from_claims,
    _extract_token_expiry,
)
from app.shared.config import Settings


def test_extract_account_id_from_claims_supports_nested_openai_shape() -> None:
    claims = {
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct_123"},
    }
    assert _extract_account_id_from_claims(claims) == "acct_123"


def test_refreshes_expired_codex_oauth_token(
    starter_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_path = starter_settings.logs_dir / "openai_oauth.json"
    authenticator = OpenAICodexOAuthAuthenticator(
        settings=starter_settings.model_copy(update={"openai_auth_mode": "chatgpt_oauth"}),
        token_path_override=token_path,
    )
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(
        OpenAICodexOAuthCredentials(
            access_token="expired-token",
            refresh_token="refresh-token",
            expires_at=int(time.time()) - 10,
            account_id="acct_123",
        ).model_dump_json(),
        encoding="utf-8",
    )

    def fake_post(*args: object, **kwargs: object) -> httpx.Response:
        request = httpx.Request("POST", "https://auth.openai.com/oauth/token")
        return httpx.Response(
            200,
            json={
                "access_token": "fresh-token",
                "refresh_token": "fresh-refresh-token",
                "expires_in": 3600,
            },
            request=request,
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    assert authenticator.get_valid_access_token() == "fresh-token"
    persisted = json.loads(token_path.read_text(encoding="utf-8"))
    assert persisted["refresh_token"] == "fresh-refresh-token"


def test_imports_codex_cli_auth_file(
    starter_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    codex_dir = fake_home / ".codex"
    codex_dir.mkdir(parents=True)
    access_token = (
        "eyJhbGciOiJub25lIn0."
        "eyJleHAiOjQxMDI0NDQ4MDAsImh0dHBzOi8vYXBpLm9wZW5haS5jb20vYXV0aCI6eyJjaGF0Z3B0X2FjY291bnRfaWQiOiJhY2N0XzEyMyJ9fQ."
        "signature"
    )
    (codex_dir / "auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "access_token": access_token,
                    "refresh_token": "refresh-token",
                    "account_id": "acct_123",
                },
            }
        ),
        encoding="utf-8",
    )
    token_path = starter_settings.logs_dir / "openai_oauth.json"
    authenticator = OpenAICodexOAuthAuthenticator(
        settings=starter_settings.model_copy(update={"openai_auth_mode": "chatgpt_oauth"}),
        token_path_override=token_path,
    )
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    imported_path = authenticator.import_codex_cli_auth()

    assert imported_path == token_path
    persisted = json.loads(token_path.read_text(encoding="utf-8"))
    assert persisted["account_id"] == "acct_123"
    assert persisted["refresh_token"] == "refresh-token"
    assert persisted["expires_at"] == 4102444800


def test_extract_token_expiry_from_jwt_claims() -> None:
    token = "eyJhbGciOiJub25lIn0.eyJleHAiOjE3Nzc3Nzc3Nzd9.signature"
    assert _extract_token_expiry(token) == 1777777777
