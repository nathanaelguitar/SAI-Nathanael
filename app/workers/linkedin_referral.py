"""Worker for browser-based, approval-gated LinkedIn referral outreach."""

from __future__ import annotations

import json

from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableLambda
from openai import OpenAI

from app.connectors.openai_auth import OPENAI_CODEX_BASE_URL, OpenAICodexOAuthAuthenticator
from app.connectors.google_sheets_browser import GoogleSheetsBrowserConnector
from app.connectors.linkedin_browser import LinkedInBrowserConnector
from app.shared.config import Settings
from app.tools.langchain_client import LangChainStructuredClient
from app.workers.linkedin_referral_models import (
    LinkedInCandidateAssessmentBatch,
    LinkedInCandidateReview,
    LinkedInPerson,
    LinkedInReferralResult,
)

DEFAULT_CANDIDATE_KEYWORDS = [
    "ai",
    "artificial intelligence",
    "machine learning",
    "ml",
    "data science",
    "llm",
    "architect",
    "automation",
    "consultant",
    "manager",
    "director",
    "lead",
    "engineering",
    "platform",
]

DEFAULT_PREFERRED_COMPANIES = [
    "Google",
    "Meta",
    "Amazon",
    "Apple",
    "Microsoft",
    "OpenAI",
    "McKinsey",
    "Bain",
    "BCG",
    "Goldman Sachs",
    "JPMorgan",
    "Morgan Stanley",
]


class LinkedInReferralWorker:
    """Search for a target person, inspect visible candidates, and prepare outreach."""

    def __init__(self, *, settings: Settings) -> None:
        self.settings = settings

    def run_referral_outreach(
        self,
        *,
        connector: LinkedInBrowserConnector,
        target_name_query: str,
        candidate_keywords: list[str],
        preferred_companies: list[str],
        chosen_candidate_profile_url: str | None,
        request_context: str,
        send_message: bool,
        export_google_sheet: bool,
        google_sheets_connector: GoogleSheetsBrowserConnector | None,
        ranking_prompt: str,
    ) -> LinkedInReferralResult:
        search_results = connector.search_people(query=target_name_query, max_results=5)
        target_profile = self._select_target(search_results, query=target_name_query)
        profile = connector.read_profile(profile_url=target_profile.profile_url)
        normalized_keywords = self._normalized_keywords(candidate_keywords)
        candidates = self._discover_candidates(
            connector=connector,
            target_profile=profile,
            target_name_query=target_name_query,
            preferred_companies=preferred_companies,
        )
        candidate_reviews = self._review_candidates_with_llm(
            candidates=candidates,
            target_name_query=target_name_query,
            candidate_keywords=normalized_keywords,
            request_context=request_context,
            ranking_prompt=ranking_prompt,
        )
        candidates = [review.person for review in candidate_reviews]
        candidate_summaries = [self._render_candidate_summary(review) for review in candidate_reviews]
        selected_candidate = self._resolve_selected_candidate(
            candidates,
            chosen_candidate_profile_url=chosen_candidate_profile_url,
        )
        selection_required = selected_candidate is None
        google_sheet_url = None
        if export_google_sheet and google_sheets_connector is not None and candidate_reviews:
            sheet = google_sheets_connector.create_sheet(
                title=_build_sheet_title(target_name_query),
                headers=[
                    "Rank",
                    "Name",
                    "What They Do",
                    "Summary",
                    "Why Relevant",
                    "Score",
                    "Confidence",
                    "Profile URL",
                    "Message Link",
                ],
                rows=[
                    [
                        str(index + 1),
                        review.person.full_name,
                        review.what_they_do,
                        review.summary,
                        review.relevance_reason,
                        str(review.relevance_score),
                        review.confidence,
                        review.person.profile_url,
                        review.message_url,
                    ]
                    for index, review in enumerate(candidate_reviews[:10])
                ],
            )
            google_sheet_url = sheet.get("sheet_url")
        message_preview = self._compose_message(
            target_profile=profile,
            selected_candidate=selected_candidate,
            request_context=request_context,
        )
        sent_message_id = None
        if send_message:
            send_result = connector.send_message(
                profile_url=profile.profile_url,
                message=message_preview,
            )
            sent_message_id = str(send_result.get("profile_url", "")).strip() or None
        return LinkedInReferralResult(
            target_name_query=target_name_query,
            reviewed_profile_count=len(search_results),
            visible_candidate_count=len(candidates),
            target_profile=profile,
            candidate_profiles=candidates,
            candidate_reviews=candidate_reviews,
            candidate_summaries=candidate_summaries,
            google_sheet_url=google_sheet_url,
            selected_candidate=selected_candidate,
            selection_required=selection_required,
            message_preview=message_preview,
            message_sent=send_message,
            sent_message_id=sent_message_id,
        )

    def _discover_candidates(
        self,
        *,
        connector: LinkedInBrowserConnector,
        target_profile: LinkedInPerson,
        target_name_query: str,
        preferred_companies: list[str],
    ) -> list[LinkedInPerson]:
        discovered = connector.list_visible_people(profile_url=target_profile.profile_url, max_results=12)
        expanded: list[LinkedInPerson] = list(discovered)
        seed_profiles = discovered[: min(4, len(discovered))]
        for seed in seed_profiles:
            try:
                expanded.extend(
                    connector.list_visible_people(profile_url=seed.profile_url, max_results=12)
                )
            except Exception:
                continue
        deduped = self._dedupe_candidates(expanded=expanded, target_profile=target_profile)
        if len(deduped) < 10:
            for query in self._search_expansion_queries(
                target_name_query,
                preferred_companies=preferred_companies,
            ):
                try:
                    expanded.extend(connector.search_people(query=query, max_results=8))
                except Exception:
                    continue
        deduped = self._dedupe_candidates(expanded=expanded, target_profile=target_profile)
        return deduped[:30]

    def _dedupe_candidates(
        self,
        *,
        expanded: list[LinkedInPerson],
        target_profile: LinkedInPerson,
    ) -> list[LinkedInPerson]:
        deduped: list[LinkedInPerson] = []
        seen: set[str] = set()
        target_url = target_profile.profile_url.rstrip("/").lower()
        for candidate in expanded:
            normalized = candidate.profile_url.rstrip("/").lower()
            if normalized == target_url or normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(candidate)
        return deduped

    def _search_expansion_queries(
        self,
        target_name_query: str,
        *,
        preferred_companies: list[str],
    ) -> list[str]:
        companies = [company.strip() for company in preferred_companies if company.strip()]
        if not companies:
            companies = list(DEFAULT_PREFERRED_COMPANIES)
        queries = [
            f"{target_name_query} AI",
            f"{target_name_query} Cornell AI",
            f"{target_name_query} product AI",
            "Cornell AI product leader",
            "Cornell Johnson AI product leader",
            "AI products X-Google X-LinkedIn",
        ]
        for company in companies:
            queries.extend(
                [
                    f"{target_name_query} {company}",
                    f"{target_name_query} {company} Cornell",
                    f"Cornell {company}",
                    f"Cornell {company} product manager",
                    f"Cornell {company} marketing",
                ]
            )
        deduped_queries: list[str] = []
        seen: set[str] = set()
        for query in queries:
            normalized = query.strip().lower()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            deduped_queries.append(query)
        return deduped_queries

    def _select_target(self, people: list[LinkedInPerson], *, query: str) -> LinkedInPerson:
        if not people:
            raise ValueError(f"No LinkedIn people were found for query: {query}")
        normalized_query = " ".join(query.lower().split())
        for person in people:
            if " ".join(person.full_name.lower().split()) == normalized_query:
                return person
        return people[0]

    def _resolve_selected_candidate(
        self,
        candidates: list[LinkedInPerson],
        chosen_candidate_profile_url: str | None,
    ) -> LinkedInPerson | None:
        if not candidates:
            return None
        if chosen_candidate_profile_url:
            normalized_choice = chosen_candidate_profile_url.strip().rstrip("/").lower()
            for candidate in candidates:
                if candidate.profile_url.strip().rstrip("/").lower() == normalized_choice:
                    return candidate
            raise ValueError(
                "The chosen_candidate_profile_url was not found in the discovered candidate list."
            )
        return None

    def _normalized_keywords(self, candidate_keywords: list[str]) -> list[str]:
        normalized_keywords = [keyword.strip().lower() for keyword in candidate_keywords if keyword.strip()]
        if normalized_keywords:
            return normalized_keywords
        return list(DEFAULT_CANDIDATE_KEYWORDS)

    def _matched_keywords(self, candidate: LinkedInPerson, keywords: list[str]) -> list[str]:
        text = " ".join(
            part.lower()
            for part in [candidate.full_name, candidate.headline or "", candidate.current_company or ""]
            if part
        )
        return [keyword for keyword in keywords if keyword in text]

    def _review_candidates_with_llm(
        self,
        *,
        candidates: list[LinkedInPerson],
        target_name_query: str,
        candidate_keywords: list[str],
        request_context: str,
        ranking_prompt: str,
    ) -> list[LinkedInCandidateReview]:
        if not candidates:
            return []
        try:
            if self.settings.openai_auth_mode.strip().lower() == "chatgpt_oauth":
                batch = self._review_candidates_with_langchain_codex(
                    candidates=candidates,
                    target_name_query=target_name_query,
                    candidate_keywords=candidate_keywords,
                    request_context=request_context,
                    ranking_prompt=ranking_prompt,
                )
            else:
                client = LangChainStructuredClient(
                    provider="openai",
                    model=self.settings.openai_model or "gpt-5.4",
                    settings=self.settings,
                    timeout_seconds=self.settings.openai_timeout_seconds,
                    max_output_tokens=1800,
                    run_name="linkedin_candidate_ranker",
                    run_tags=["linkedin", "ranking", "langchain"],
                    run_metadata={"target_name_query": target_name_query},
                )
                prompt = "\n\n".join(
                    [
                        ranking_prompt.strip(),
                        f"Target person: {target_name_query}",
                        f"User request context: {request_context}",
                        f"Preferred keywords: {', '.join(candidate_keywords)}",
                        "Candidate JSON:",
                        json.dumps([candidate.model_dump(mode="json") for candidate in candidates], indent=2),
                    ]
                )
                response = client.classify(
                    prompt=prompt,
                    model=self.settings.openai_model or "gpt-5.4",
                    response_schema={},
                    response_model=LinkedInCandidateAssessmentBatch,
                )
                batch = LinkedInCandidateAssessmentBatch.model_validate(response.payload)
            ranked = self._coerce_llm_reviews(batch=batch, candidates=candidates, keywords=candidate_keywords)
            if ranked:
                return ranked[:10]
        except Exception:
            pass
        return [self._build_candidate_review(candidate, keywords=candidate_keywords) for candidate in candidates[:10]]

    def _review_candidates_with_langchain_codex(
        self,
        *,
        candidates: list[LinkedInPerson],
        target_name_query: str,
        candidate_keywords: list[str],
        request_context: str,
        ranking_prompt: str,
    ) -> LinkedInCandidateAssessmentBatch:
        parser = JsonOutputParser(pydantic_object=LinkedInCandidateAssessmentBatch)
        prompt_template = PromptTemplate.from_template(
            "{instructions}\n\n"
            "Target person: {target_name_query}\n"
            "User request context: {request_context}\n"
            "Preferred keywords: {preferred_keywords}\n"
            "Return JSON only and follow this format:\n{format_instructions}\n\n"
            "Candidate JSON:\n{candidates_json}"
        )
        chain = (
            prompt_template.partial(
                instructions=ranking_prompt.strip(),
                format_instructions=parser.get_format_instructions(),
            )
            | RunnableLambda(self._invoke_codex_prompt)
            | parser
        )
        result = chain.invoke(
            {
                "target_name_query": target_name_query,
                "request_context": request_context,
                "preferred_keywords": ", ".join(candidate_keywords),
                "candidates_json": json.dumps(
                    [candidate.model_dump(mode="json") for candidate in candidates],
                    indent=2,
                ),
            }
        )
        return LinkedInCandidateAssessmentBatch.model_validate(result)

    def _invoke_codex_prompt(self, prompt_value: object) -> str:
        prompt_text = str(prompt_value)
        authenticator = OpenAICodexOAuthAuthenticator(settings=self.settings)
        account_id = authenticator.get_account_id()
        client = OpenAI(
            api_key=authenticator.get_valid_access_token(),
            base_url=OPENAI_CODEX_BASE_URL,
            default_headers={
                "originator": "sai-baseversion",
                **({"ChatGPT-Account-Id": account_id} if account_id else {}),
            },
        )
        stream = client.responses.create(
            model=self.settings.openai_model or "gpt-5.4",
            instructions=prompt_text,
            input=[
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Return only the final JSON result."}],
                }
            ],
            store=False,
            stream=True,
        )
        parts: list[str] = []
        for event in stream:
            if getattr(event, "type", "") == "response.output_text.delta":
                parts.append(event.delta)
        return "".join(parts).strip()

    def _coerce_llm_reviews(
        self,
        *,
        batch: LinkedInCandidateAssessmentBatch,
        candidates: list[LinkedInPerson],
        keywords: list[str],
    ) -> list[LinkedInCandidateReview]:
        by_url = {candidate.profile_url.rstrip("/").lower(): candidate for candidate in candidates}
        reviews: list[LinkedInCandidateReview] = []
        seen: set[str] = set()
        for item in batch.ranked_candidates:
            normalized = item.profile_url.rstrip("/").lower()
            if normalized in seen or normalized not in by_url or not item.recommended_for_referral:
                continue
            candidate = by_url[normalized]
            seen.add(normalized)
            reviews.append(
                LinkedInCandidateReview(
                    person=candidate,
                    relevance_score=max(0, min(10, int(item.relevance_score))),
                    matched_keywords=self._matched_keywords(candidate, keywords),
                    relevance_reason=item.why_relevant.strip(),
                    summary=item.summary.strip(),
                    what_they_do=item.what_they_do.strip(),
                    message_url=candidate.profile_url,
                    confidence=item.confidence.strip().lower() or "medium",
                )
            )
        return reviews

    def _build_candidate_review(
        self,
        candidate: LinkedInPerson,
        *,
        keywords: list[str],
    ) -> LinkedInCandidateReview:
        matched_keywords = self._matched_keywords(candidate, keywords)
        score = len(matched_keywords)
        if matched_keywords:
            reason = f"Matched keywords: {', '.join(matched_keywords[:5])}."
        else:
            reason = "No direct keyword match, but the profile appeared in Lutz Finger's visible network results."
        return LinkedInCandidateReview(
            person=candidate,
            relevance_score=score,
            matched_keywords=matched_keywords,
            relevance_reason=reason,
            summary=(candidate.headline or candidate.location or candidate.full_name).strip(),
            what_they_do=(candidate.headline or "Visible LinkedIn profile content needs manual review.").strip(),
            message_url=candidate.profile_url,
            confidence="low" if score == 0 else "medium",
        )

    def _compose_message(
        self,
        *,
        target_profile: LinkedInPerson,
        selected_candidate: LinkedInPerson | None,
        request_context: str,
    ) -> str:
        requester = self.settings.user_email.split("@", 1)[0].replace(".", " ").title()
        candidate_line = _candidate_intro(selected_candidate)
        request_line = (
            "I reviewed a shortlist of people from your visible network and picked the person below as the closest fit. "
            if selected_candidate is not None
            else "I reviewed a shortlist of people from your visible network who seemed relevant to AI and automation work. "
        )
        context_line = request_context.strip() or (
            "I am exploring AI Engineer, AI Architect, and AI Automations Consultant opportunities and would value your guidance."
        )
        return (
            f"Hi {target_profile.full_name.split()[0]},\n\n"
            f"{request_line}"
            f"{candidate_line}"
            f"{context_line} "
            "If you think it would be appropriate, would you be open to referring me or introducing me to that person, or suggesting who I should reach out to?\n\n"
            f"Thank you,\n{requester}"
        )

    def _render_candidate_summary(self, review: LinkedInCandidateReview) -> str:
        candidate = review.person
        parts = [f"score={review.relevance_score}", candidate.full_name]
        if review.what_they_do:
            parts.append(review.what_they_do)
        if review.summary:
            parts.append(review.summary)
        parts.append(review.relevance_reason)
        parts.append(review.message_url)
        return " | ".join(part.strip() for part in parts if part and part.strip())


def _build_sheet_title(target_name_query: str) -> str:
    slug = " ".join(target_name_query.split())
    return f"{slug} referral candidates"


def _candidate_intro(selected_candidate: LinkedInPerson | None) -> str:
    if selected_candidate is None:
        return "I noticed you may know someone in this area who could be relevant. "
    descriptor_parts = [selected_candidate.headline or "", selected_candidate.current_company or ""]
    descriptor = ", ".join(part.strip() for part in descriptor_parts if part and part.strip())
    if descriptor:
        return f"I noticed you may know {selected_candidate.full_name} ({descriptor}). "
    return f"I noticed you may know {selected_candidate.full_name}. "
