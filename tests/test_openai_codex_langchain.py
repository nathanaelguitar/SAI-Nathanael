from __future__ import annotations

from pathlib import Path

import pytest

from app.connectors.openai_auth import OpenAICodexOAuthCredentials
from app.shared.config import Settings
from app.tools.langchain_client import _build_openai_chat_model


def test_chatgpt_oauth_uses_langchain_chatopenai(
    starter_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_path = starter_settings.logs_dir / "openai_oauth.json"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(
        OpenAICodexOAuthCredentials(
            access_token="oauth-access-token",
            refresh_token="oauth-refresh-token",
            expires_at=4_102_444_800,
            account_id="acct_123",
        ).model_dump_json(),
        encoding="utf-8",
    )
    settings = starter_settings.model_copy(
        update={
            "openai_auth_mode": "chatgpt_oauth",
            "openai_api_key": None,
            "openai_oauth_token_path": Path(token_path),
        }
    )
    captured: dict[str, object] = {}

    class FakeChatOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr("langchain_openai.ChatOpenAI", FakeChatOpenAI)

    _build_openai_chat_model(
        provider="openai",
        settings=settings,
        model="gpt-5.4",
        timeout_seconds=30,
        max_output_tokens=400,
    )

    assert captured["base_url"] == "https://chatgpt.com/backend-api/codex"
    assert captured["use_responses_api"] is True
    assert callable(captured["api_key"])
    assert captured["default_headers"] == {
        "originator": "sai-baseversion",
        "ChatGPT-Account-Id": "acct_123",
    }
