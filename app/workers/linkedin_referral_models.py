"""Models for approval-gated LinkedIn referral outreach workflows."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field


class LinkedInPerson(BaseModel):
    """One LinkedIn person entry extracted from a search result or profile page."""

    model_config = ConfigDict(extra="forbid")

    full_name: str
    profile_url: str
    headline: str | None = None
    location: str | None = None
    current_company: str | None = None
    source: str | None = None


class LinkedInCandidateReview(BaseModel):
    """One operator-facing review entry for a discovered candidate."""

    model_config = ConfigDict(extra="forbid")

    person: LinkedInPerson
    relevance_score: int = 0
    matched_keywords: list[str] = Field(default_factory=list)
    relevance_reason: str
    summary: str = ""
    what_they_do: str = ""
    message_url: str = ""
    confidence: str = "medium"


class LinkedInOutreachArtifact(BaseModel):
    """Persisted artifact for one LinkedIn referral workflow run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    workflow_id: str
    generated_at: datetime
    target_name_query: str
    candidate_keywords: list[str] = Field(default_factory=list)
    target_profile: LinkedInPerson | None = None
    candidate_profiles: list[LinkedInPerson] = Field(default_factory=list)
    candidate_reviews: list[LinkedInCandidateReview] = Field(default_factory=list)
    candidate_summaries: list[str] = Field(default_factory=list)
    google_sheet_url: str | None = None
    selected_candidate: LinkedInPerson | None = None
    selection_required: bool = False
    message_preview: str = ""
    message_sent: bool = False


class LinkedInReferralResult(BaseModel):
    """Aggregate result for one LinkedIn referral outreach run."""

    model_config = ConfigDict(extra="forbid")

    target_name_query: str
    reviewed_profile_count: int = 0
    visible_candidate_count: int = 0
    target_profile: LinkedInPerson | None = None
    candidate_profiles: list[LinkedInPerson] = Field(default_factory=list)
    candidate_reviews: list[LinkedInCandidateReview] = Field(default_factory=list)
    candidate_summaries: list[str] = Field(default_factory=list)
    google_sheet_url: str | None = None
    selected_candidate: LinkedInPerson | None = None
    selection_required: bool = False
    message_preview: str = ""
    message_sent: bool = False
    sent_message_id: str | None = None


def build_linkedin_artifact(
    *,
    run_id: str,
    workflow_id: str,
    target_name_query: str,
    candidate_keywords: list[str],
    target_profile: LinkedInPerson | None,
    candidate_profiles: list[LinkedInPerson],
    candidate_reviews: list[LinkedInCandidateReview],
    candidate_summaries: list[str],
    google_sheet_url: str | None,
    selected_candidate: LinkedInPerson | None,
    selection_required: bool,
    message_preview: str,
    message_sent: bool,
) -> LinkedInOutreachArtifact:
    return LinkedInOutreachArtifact(
        run_id=run_id,
        workflow_id=workflow_id,
        generated_at=datetime.now(UTC),
        target_name_query=target_name_query,
        candidate_keywords=list(candidate_keywords),
        target_profile=target_profile,
        candidate_profiles=candidate_profiles,
        candidate_reviews=candidate_reviews,
        candidate_summaries=list(candidate_summaries),
        google_sheet_url=google_sheet_url,
        selected_candidate=selected_candidate,
        selection_required=selection_required,
        message_preview=message_preview,
        message_sent=message_sent,
    )


class LinkedInCandidateAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_url: str
    full_name: str
    relevance_score: int = Field(ge=0, le=10)
    confidence: str
    summary: str
    what_they_do: str
    why_relevant: str
    recommended_for_referral: bool = True


class LinkedInCandidateAssessmentBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ranked_candidates: list[LinkedInCandidateAssessment] = Field(default_factory=list)
