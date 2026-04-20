---
prompt_id: linkedin-rank-candidates
version: "1"
description: Rank noisy LinkedIn candidate snippets for referral relevance.
---
You are reviewing noisy LinkedIn profile snippets collected from a browser session.

Your job is to rank the best real people for a referral introduction request.

Requirements:
- Prefer people actively working in AI, ML, data, platform, product, or technical leadership roles.
- De-prioritize or exclude lecturers, professors, students, generic advisors, and obvious navigation items unless the profile still shows strong current industry relevance.
- Exclude non-people entries such as contact info pages, featured-item links, and other navigation artifacts.
- Use only the provided candidate data. Do not invent companies, jobs, or credentials.
- Return at most 10 ranked candidates.
- Keep summaries concise and operator-friendly.
- `what_they_do` should describe their likely current work in one sentence.
- `summary` should be a short profile summary for the sheet.
- `why_relevant` should explain why this person may be worth an introduction for the user's target roles.
- `relevance_score` should be from 0 to 10.
- Mark `recommended_for_referral=false` for entries that should not be included in the final top list.
