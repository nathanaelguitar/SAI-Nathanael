"""Browser-driven Google Sheets export using the authenticated Chrome profile."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from app.connectors.base import ConnectorAction, ConnectorDescriptor
from app.shared.config import Settings
from app.shared.models import PolicyDocument


class GoogleSheetsBrowserConnectorError(RuntimeError):
    """Raised when browser-based Google Sheets export fails."""


class GoogleSheetsBrowserConnector:
    def __init__(self, *, settings: Settings, policy: PolicyDocument) -> None:
        self.settings = settings
        self.policy = policy

    def required_actions(self) -> list[ConnectorAction]:
        return [
            ConnectorAction(
                action="connector.google_sheets.create_sheet",
                reason="Exporting ranked candidate results requires creating a Google Sheet.",
            )
        ]

    def describe(self) -> ConnectorDescriptor:
        return ConnectorDescriptor(
            component_name="connector.google-sheets-browser",
            source_details={
                "profile_dir": str(self.settings.linkedin_browser_profile_dir),
                "browser_channel": self.settings.linkedin_browser_channel,
                "headless": self.settings.linkedin_browser_headless,
            },
        )

    def create_sheet(self, *, title: str, headers: list[str], rows: list[list[str]]) -> dict[str, str]:
        tsv = "\n".join(["\t".join(headers), *["\t".join(row) for row in rows]])
        with self._session() as page:
            page.goto("https://docs.google.com/spreadsheets/create", wait_until="domcontentloaded")
            page.wait_for_function(
                "() => location.href.includes('/spreadsheets/d/')",
                timeout=120000,
            )
            page.wait_for_timeout(6000)
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)
            page.keyboard.insert_text(tsv)
            page.wait_for_timeout(2500)
            _rename_sheet_if_possible(page, title)
            page.wait_for_timeout(1500)
            return {"sheet_url": page.url, "title": title}

    @contextmanager
    def _session(self) -> Iterator[Any]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise GoogleSheetsBrowserConnectorError(
                "The playwright package is not installed. Add it to the environment before using Google Sheets browser export."
            ) from exc

        with sync_playwright() as playwright:
            profile_dir = self.settings.linkedin_browser_profile_dir
            profile_dir.mkdir(parents=True, exist_ok=True)
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel=self.settings.linkedin_browser_channel,
                headless=self.settings.linkedin_browser_headless,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
                no_viewport=True,
            )
            page = context.pages[0] if context.pages else context.new_page()
            try:
                yield page
            finally:
                context.close()


def _rename_sheet_if_possible(page: Any, title: str) -> None:
    try:
        locator = page.locator("input[aria-label='Rename']").first
        if locator.count() == 0:
            locator = page.locator("input.docs-title-input").first
        if locator.count() == 0:
            return
        locator.click()
        locator.fill(title)
        locator.press("Enter")
    except Exception:
        return None
