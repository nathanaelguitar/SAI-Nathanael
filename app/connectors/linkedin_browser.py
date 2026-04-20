"""Best-effort LinkedIn browser connector with explicit login and send gating."""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote_plus

from app.connectors.base import ConnectorAction, ConnectorDescriptor
from app.shared.config import Settings
from app.shared.models import PolicyDocument
from app.workers.linkedin_referral_models import LinkedInPerson


class LinkedInBrowserConnectorError(RuntimeError):
    """Raised when the LinkedIn browser connector cannot complete a requested action."""


class LinkedInBrowserConnector:
    """Use a browser session to search LinkedIn and send approval-gated messages."""

    def __init__(self, *, settings: Settings, policy: PolicyDocument) -> None:
        self.settings = settings
        self.policy = policy
        self.storage_state_path = settings.linkedin_storage_state_path

    def required_actions(self) -> list[ConnectorAction]:
        return [
            ConnectorAction(
                action="connector.linkedin.authenticate",
                reason="LinkedIn browser automation requires an explicit authenticated browser session.",
            ),
            ConnectorAction(
                action="connector.linkedin.search_people",
                reason="Finding the target person requires a LinkedIn people search.",
            ),
            ConnectorAction(
                action="connector.linkedin.read_profile",
                reason="Selecting the right person requires reading visible LinkedIn profile data.",
            ),
            ConnectorAction(
                action="connector.linkedin.read_visible_network",
                reason=(
                    "Identifying a referral candidate requires reading visible related-person entries from the LinkedIn UI."
                ),
            ),
        ]

    def describe(self) -> ConnectorDescriptor:
        return ConnectorDescriptor(
            component_name="connector.linkedin-browser",
            source_details={
                "storage_state_path": str(self.storage_state_path),
                "profile_dir": str(self.settings.linkedin_browser_profile_dir),
                "browser_channel": self.settings.linkedin_browser_channel,
                "headless": self.settings.linkedin_browser_headless,
                "devtools": self.settings.linkedin_browser_devtools,
            },
        )

    def authenticate_interactively(self) -> Path:
        with self._session(interactive=True) as (page, context):
            page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
            page.wait_for_timeout(1000)
            page.wait_for_function(
                """
                () => {
                  const url = window.location.pathname || "";
                  return url.startsWith("/feed") || !!document.querySelector("input[placeholder*='Search']");
                }
                """,
                timeout=self.settings.linkedin_browser_timeout_seconds * 1000 * 5,
            )
            context.storage_state(path=str(self.storage_state_path))
        return self.storage_state_path

    def search_people(self, *, query: str, max_results: int = 5) -> list[LinkedInPerson]:
        encoded_query = quote_plus(query)
        search_url = f"https://www.linkedin.com/search/results/people/?keywords={encoded_query}"
        with self._session() as (page, _):
            page.goto(search_url, wait_until="domcontentloaded")
            self._assert_logged_in(page)
            page.wait_for_timeout(1500)
            extracted = page.evaluate(
                """
                () => Array.from(document.querySelectorAll('a[href*="/in/"]')).map((anchor) => {
                  const href = anchor.href || "";
                  const text = (anchor.innerText || "").trim();
                  const cardText = (anchor.closest('li, div')?.innerText || "").trim();
                  return { href, text, cardText };
                })
                """
            )
        return _dedupe_people(_coerce_people(extracted, source="search_results"))[:max_results]

    def read_profile(self, *, profile_url: str) -> LinkedInPerson:
        with self._session() as (page, _):
            page.goto(profile_url, wait_until="domcontentloaded")
            self._assert_logged_in(page)
            page.wait_for_timeout(1500)
            payload = page.evaluate(
                """
                () => {
                  const ogTitle = (document.querySelector('meta[property="og:title"]')?.getAttribute('content') || '').trim();
                  const ogDescription = (document.querySelector('meta[property="og:description"]')?.getAttribute('content') || '').trim();
                  const titleName = ogTitle.split('|')[0]?.trim() || '';
                  const name = (document.querySelector('h1')?.textContent || titleName || '').trim();
                  const headingBlocks = Array.from(document.querySelectorAll('main section, main div'))
                    .map((item) => (item.textContent || '').trim())
                    .filter(Boolean);
                  const topBlock = headingBlocks[0] || '';
                  const lines = topBlock.split('\\n').map((line) => line.trim()).filter(Boolean);
                  const descriptionParts = ogDescription.split(' · ').map((line) => line.trim()).filter(Boolean);
                  return {
                    full_name: name,
                    headline: lines[1] || descriptionParts[0] || null,
                    location: lines[2] || descriptionParts[1] || null,
                    current_company: null,
                  };
                }
                """
            )
        return LinkedInPerson(
            full_name=str(payload.get("full_name") or "").strip() or profile_url.rstrip("/").split("/")[-1],
            profile_url=profile_url,
            headline=_optional_string(payload.get("headline")),
            location=_optional_string(payload.get("location")),
            current_company=_optional_string(payload.get("current_company")),
            source="profile_page",
        )

    def list_visible_people(self, *, profile_url: str, max_results: int = 10) -> list[LinkedInPerson]:
        network_url = profile_url.rstrip("/") + "/details/network/"
        with self._session() as (page, _):
            page.goto(network_url, wait_until="domcontentloaded")
            self._assert_logged_in(page)
            page.wait_for_timeout(1500)
            page.mouse.wheel(0, 1500)
            page.wait_for_timeout(1000)
            extracted = _extract_people(page)
            if not extracted:
                page.goto(profile_url, wait_until="domcontentloaded")
                self._assert_logged_in(page)
                page.wait_for_timeout(1500)
                page.mouse.wheel(0, 1800)
                page.wait_for_timeout(1000)
                extracted = _extract_people(page)
        candidates = [
            person
            for person in _dedupe_people(_coerce_people(extracted, source="visible_network"))
            if _normalize_profile_url(person.profile_url) != _normalize_profile_url(profile_url)
            and "/overlay/" not in person.profile_url
            and "/details/" not in person.profile_url
        ]
        enriched: list[LinkedInPerson] = []
        for candidate in candidates[:max_results]:
            try:
                detailed = self.read_profile(profile_url=candidate.profile_url)
                enriched.append(
                    LinkedInPerson(
                        full_name=detailed.full_name or candidate.full_name,
                        profile_url=candidate.profile_url,
                        headline=detailed.headline or candidate.headline,
                        location=detailed.location or candidate.location,
                        current_company=detailed.current_company or candidate.current_company,
                        source=candidate.source,
                    )
                )
            except Exception:
                enriched.append(candidate)
        return enriched

    def send_message(self, *, profile_url: str, message: str) -> dict[str, str]:
        with self._session() as (page, _):
            page.goto(profile_url, wait_until="domcontentloaded")
            self._assert_logged_in(page)
            message_button = page.get_by_role("button", name="Message")
            if message_button.count() == 0:
                raise LinkedInBrowserConnectorError(
                    f"LinkedIn Message button not found for profile {profile_url}."
                )
            message_button.first.click()
            composer = page.locator("[role='dialog'] div[contenteditable='true']").first
            composer.wait_for(timeout=self.settings.linkedin_browser_timeout_seconds * 1000)
            composer.click()
            composer.press_sequentially(message)
            send_button = page.get_by_role("button", name="Send")
            if send_button.count() == 0:
                raise LinkedInBrowserConnectorError("LinkedIn send button is not visible.")
            send_button.first.click()
        return {
            "profile_url": profile_url,
            "delivery": "linkedin_direct_message",
        }

    @contextmanager
    def _session(self, *, interactive: bool = False) -> Iterator[tuple[Any, Any]]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise LinkedInBrowserConnectorError(
                "The playwright package is not installed. Add it to the environment before using LinkedIn browser automation."
            ) from exc

        with sync_playwright() as playwright:
            profile_dir = self.settings.linkedin_browser_profile_dir
            profile_dir.mkdir(parents=True, exist_ok=True)
            launch_kwargs: dict[str, Any] = {
                "headless": False if interactive else self.settings.linkedin_browser_headless,
                "channel": self.settings.linkedin_browser_channel,
                "ignore_default_args": ["--enable-automation"],
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--disable-features=IsolateOrigins,site-per-process",
                ],
                "no_viewport": True,
            }
            if self.settings.linkedin_browser_devtools:
                launch_kwargs["args"].append("--auto-open-devtools-for-tabs")
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                **launch_kwargs,
            )
            if self.storage_state_path.exists():
                try:
                    context.add_cookies(_cookies_from_storage_state(self.storage_state_path))
                except Exception:
                    pass
            pages = context.pages
            page = pages[0] if pages else context.new_page()
            try:
                yield page, context
            finally:
                context.storage_state(path=str(self.storage_state_path))
                context.close()

    def _assert_logged_in(self, page: Any) -> None:
        if "/login" in str(page.url) or "/checkpoint/" in str(page.url):
            raise LinkedInBrowserConnectorError(
                "LinkedIn browser session is not authenticated. Run workflow authentication first."
            )


def _coerce_people(raw_items: object, *, source: str) -> list[LinkedInPerson]:
    if not isinstance(raw_items, list):
        return []
    people: list[LinkedInPerson] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        href = _optional_string(item.get("href"))
        if not href or "/in/" not in href:
            continue
        lines = [
            line.strip()
            for line in str(item.get("cardText") or item.get("text") or "").splitlines()
            if line.strip()
        ]
        name = _optional_string(item.get("text")) or (lines[0] if lines else None)
        if not name:
            continue
        people.append(
            LinkedInPerson(
                full_name=name,
                profile_url=href,
                headline=lines[1] if len(lines) > 1 else None,
                location=lines[2] if len(lines) > 2 else None,
                current_company=None,
                source=source,
            )
        )
    return people


def _dedupe_people(people: list[LinkedInPerson]) -> list[LinkedInPerson]:
    deduped: list[LinkedInPerson] = []
    seen: set[str] = set()
    for person in people:
        normalized = _normalize_profile_url(person.profile_url)
        if normalized in seen:
            continue
        seen.add(normalized)
        deduped.append(person)
    return deduped


def _normalize_profile_url(value: str) -> str:
    return value.strip().rstrip("/").lower()


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _extract_people(page: Any) -> object:
    return page.evaluate(
        """
        () => Array.from(document.querySelectorAll('a[href*="/in/"]')).map((anchor) => {
          const href = anchor.href || "";
          const text = (anchor.innerText || "").trim();
          const cardText = (anchor.closest('li, div, section, aside')?.innerText || "").trim();
          return { href, text, cardText };
        })
        """
    )


def _cookies_from_storage_state(storage_state_path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(storage_state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    cookies = payload.get("cookies")
    if not isinstance(cookies, list):
        return []
    return [cookie for cookie in cookies if isinstance(cookie, dict)]
