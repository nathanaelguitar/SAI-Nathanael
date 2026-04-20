from __future__ import annotations

from pytest import MonkeyPatch

from app.connectors.google_sheets_browser import GoogleSheetsBrowserConnector
from app.connectors.linkedin_browser import LinkedInBrowserConnector
from app.control_plane.runner import ControlPlane
from app.shared.config import Settings
from app.workers.linkedin_referral import LinkedInReferralWorker
from app.workers.linkedin_referral_models import LinkedInCandidateReview, LinkedInPerson


def test_linkedin_workflow_requires_selection_then_approval_then_sends(
    monkeypatch: MonkeyPatch,
    starter_settings: Settings,
) -> None:
    target = LinkedInPerson(
        full_name="Lutz Finger",
        profile_url="https://www.linkedin.com/in/lutz-finger/",
        headline="Professor",
        source="search_results",
    )
    candidate = LinkedInPerson(
        full_name="Ada Recruiter",
        profile_url="https://www.linkedin.com/in/ada-recruiter/",
        headline="Hiring manager at ExampleCo",
        current_company="ExampleCo",
        source="visible_network",
    )
    sent_messages: list[dict[str, str]] = []

    monkeypatch.setattr(
        LinkedInBrowserConnector,
        "search_people",
        lambda self, *, query, max_results=5: [target],
    )
    monkeypatch.setattr(
        LinkedInBrowserConnector,
        "read_profile",
        lambda self, *, profile_url: target,
    )
    monkeypatch.setattr(
        LinkedInBrowserConnector,
        "list_visible_people",
        lambda self, *, profile_url, max_results=10: [candidate],
    )
    monkeypatch.setattr(
        LinkedInReferralWorker,
        "_review_candidates_with_llm",
        lambda self, *, candidates, target_name_query, candidate_keywords, request_context, ranking_prompt: [
            LinkedInCandidateReview(
                person=candidate,
                relevance_score=8,
                matched_keywords=["ExampleCo"],
                relevance_reason="Relevant AI hiring manager at ExampleCo.",
                summary="Hiring manager working on AI-related recruiting.",
                what_they_do="Leads hiring for AI-oriented roles at ExampleCo.",
                message_url=candidate.profile_url,
                confidence="high",
            )
        ],
    )

    def fake_send(self: object, *, profile_url: str, message: str) -> dict[str, str]:
        sent_messages.append({"profile_url": profile_url, "message": message})
        return {"profile_url": profile_url, "delivery": "linkedin_direct_message"}

    monkeypatch.setattr(LinkedInBrowserConnector, "send_message", fake_send)

    control_plane = ControlPlane(starter_settings)

    preview_result = control_plane.run_workflow(
        workflow_id="linkedin-referral-outreach",
        connector_overrides={
            "candidate_keywords": ["ExampleCo"],
        },
    )

    assert preview_result.status == "completed"
    assert preview_result.summary["selection_required"] is True
    assert preview_result.summary["selected_candidate"] is None
    assert "Ada Recruiter" in preview_result.summary["candidate_summaries"][0]
    assert preview_result.summary["candidate_reviews"][0]["relevance_score"] >= 1
    assert "ExampleCo" in preview_result.summary["candidate_reviews"][0]["relevance_reason"]

    first_result = control_plane.run_workflow(
        workflow_id="linkedin-referral-outreach",
        connector_overrides={
            "send_message": True,
            "chosen_candidate_profile_url": "https://www.linkedin.com/in/ada-recruiter/",
            "candidate_keywords": ["ExampleCo"],
        },
    )

    assert first_result.status == "approval_required"
    approval_request_id = str(first_result.summary["approval_request_id"])
    approvals = control_plane.list_approvals()
    assert approvals[0]["request_id"] == approval_request_id

    control_plane.decide_approval(
        request_id=approval_request_id,
        approved=True,
        decided_by="you@example.com",
        reason="approved for test",
    )
    second_result = control_plane.run_workflow(
        workflow_id="linkedin-referral-outreach",
        connector_overrides={
            "send_message": True,
            "approval_id": approval_request_id,
            "chosen_candidate_profile_url": "https://www.linkedin.com/in/ada-recruiter/",
            "candidate_keywords": ["ExampleCo"],
        },
    )

    assert second_result.status == "completed"
    assert second_result.summary["message_sent"] is True
    assert second_result.summary["selected_candidate"]["full_name"] == "Ada Recruiter"
    assert sent_messages[0]["profile_url"] == "https://www.linkedin.com/in/lutz-finger/"


def test_linkedin_workflow_exports_google_sheet(
    monkeypatch: MonkeyPatch,
    starter_settings: Settings,
) -> None:
    target = LinkedInPerson(
        full_name="Lutz Finger",
        profile_url="https://www.linkedin.com/in/lutz-finger/",
        headline="Professor",
        source="search_results",
    )
    candidate = LinkedInPerson(
        full_name="Sam Platform",
        profile_url="https://www.linkedin.com/in/sam-platform/",
        headline="AI platform lead",
        current_company="BuildAI",
        source="visible_network",
    )
    monkeypatch.setattr(
        LinkedInBrowserConnector,
        "search_people",
        lambda self, *, query, max_results=5: [target],
    )
    monkeypatch.setattr(
        LinkedInBrowserConnector,
        "read_profile",
        lambda self, *, profile_url: target,
    )
    monkeypatch.setattr(
        LinkedInBrowserConnector,
        "list_visible_people",
        lambda self, *, profile_url, max_results=10: [candidate],
    )
    monkeypatch.setattr(
        LinkedInReferralWorker,
        "_review_candidates_with_llm",
        lambda self, *, candidates, target_name_query, candidate_keywords, request_context, ranking_prompt: [
            LinkedInCandidateReview(
                person=candidate,
                relevance_score=9,
                matched_keywords=["ai", "lead"],
                relevance_reason="Works directly in AI platform leadership.",
                summary="Industry AI platform lead at BuildAI.",
                what_they_do="Leads AI platform work in industry.",
                message_url=candidate.profile_url,
                confidence="high",
            )
        ],
    )
    monkeypatch.setattr(
        GoogleSheetsBrowserConnector,
        "create_sheet",
        lambda self, *, title, headers, rows: {
            "sheet_url": "https://docs.google.com/spreadsheets/d/test-sheet/edit#gid=0",
            "title": title,
        },
    )

    control_plane = ControlPlane(starter_settings)
    result = control_plane.run_workflow(
        workflow_id="linkedin-referral-outreach",
        connector_overrides={"export_google_sheet": True},
    )

    assert result.status == "completed"
    assert result.summary["google_sheet_url"] == "https://docs.google.com/spreadsheets/d/test-sheet/edit#gid=0"
