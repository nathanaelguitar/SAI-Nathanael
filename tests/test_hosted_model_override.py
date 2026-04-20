from __future__ import annotations

from app.shared.config import Settings
from app.shared.models import WorkflowToolDefinition
from app.tools.local_llm_classifier import _resolve_model as resolve_classifier_model
from app.tools.sai_email_interaction import _resolve_model as resolve_planner_model


def test_openai_model_override_applies_to_hosted_tools() -> None:
    settings = Settings(openai_model="codex-test-model")

    planner_tool = WorkflowToolDefinition(
        tool_id="planner",
        kind="sai_email_planner",
        provider="openai",
        model="gpt-5.2",
    )
    classifier_tool = WorkflowToolDefinition(
        tool_id="classifier",
        kind="cloud_llm_classifier",
        provider="openai",
        model="gpt-5.2",
    )

    assert resolve_planner_model(tool_definition=planner_tool, settings=settings) == "codex-test-model"
    assert (
        resolve_classifier_model(tool_definition=classifier_tool, settings=settings)
        == "codex-test-model"
    )


def test_openai_model_override_does_not_change_local_ollama_model() -> None:
    settings = Settings(openai_model="codex-test-model", local_llm_model="local-model")
    local_tool = WorkflowToolDefinition(
        tool_id="local",
        kind="local_llm_classifier",
        provider="ollama",
        model=None,
    )

    assert resolve_classifier_model(tool_definition=local_tool, settings=settings) == "local-model"
