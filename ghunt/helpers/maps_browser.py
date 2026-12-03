"""Read Maps contribution counters by rendering the profile page.

The counters on ``/maps/contrib/<gaia>/reviews`` are injected by the Maps
front-end, so the document served over plain HTTP never carries them.
Requires the optional ``playwright`` extra.
"""

import asyncio
import re

PROFILE_URL = "https://www.google.com/maps/contrib/{gaia}/reviews"

# `<num> <word> <sep> <num> <word>` matches every UI locale: the separator is
# stable, the words are not. Thousands may be grouped with '.', ',' or a space,
# and the two counters may share a line or be split over two.
_NUM = r"(\d{1,3}(?:[.,\u00a0\u202f ]\d{3})+|\d{1,7})"
_WORD = r"([^\W\d_][^\W\d_'\u2019-]{1,23})"
_STATS_RE = re.compile(
    _NUM + r"\s*" + _WORD + r"\s*[\u00b7\u2022\u2219\u22c5|\n]\s*" + _NUM + r"\s*" + _WORD
)
_REVIEW_STEMS = ("review", "recension", "rezension", "recenz", "avis", "opinii", "resen")

# The counters are the first line of the selected tab panel.
_COUNTERS_JS = """
() => {
  const panels = [...document.querySelectorAll('[role="tabpanel"]')];
  const panel = panels.find(p => p.getAttribute('aria-selected') === 'true') || panels[0];
  return panel ? (panel.innerText || '') : (document.body.innerText || '');
}
"""

_POLL = 0.25


def parse_stats(text: str) -> dict | None:
    """Return ``{"Reviews": n, "Ratings": n}`` from rendered text, else ``None``."""
    if not (m := _STATS_RE.search(text)):
        return None
    (n1, w1, n2, w2) = m.groups()
    reviews, ratings = int(re.sub(r"\D", "", n1)), int(re.sub(r"\D", "", n2))
    # Reviews come first in every layout seen; flip only when the words say so.
    if w2.lower().startswith(_REVIEW_STEMS) and not w1.lower().startswith(_REVIEW_STEMS):
        return {"Reviews": ratings, "Ratings": reviews}
    return {"Reviews": reviews, "Ratings": ratings}


async def get_reviews_via_browser(gaia_id: str, timeout: float = 30.0) -> tuple[str, dict]:
    """Render the contributor page and read the counters.

    Returns ``("ok", stats)``, ``("empty", {})`` when the page shows no
    counters, or ``("unavailable", {})`` when a browser could not be used.
    Never raises.
    """
    gaia = str(gaia_id or "").strip()
    if not gaia.isdigit() or not 6 <= len(gaia) <= 24:
        return "unavailable", {}
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError:
        return "unavailable", {}

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                context = await browser.new_context(locale="en-US")
                # Without a consent cookie Google serves a wall, not the profile.
                await context.add_cookies([
                    {"name": "SOCS", "value": "CAISHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiA_LyaBg",
                     "domain": ".google.com", "path": "/"},
                    {"name": "CONSENT", "value": "YES+", "domain": ".google.com", "path": "/"},
                ])
                page = await context.new_page()
                await page.goto(PROFILE_URL.format(gaia=gaia), wait_until="domcontentloaded", timeout=timeout * 1000)
                # The counters arrive with the front-end's XHR, after domcontentloaded.
                for _ in range(int(timeout / _POLL)):
                    if stats := parse_stats(await page.evaluate(_COUNTERS_JS)):
                        return "ok", stats
                    await asyncio.sleep(_POLL)
                return "empty", {}
            finally:
                await browser.close()
    except PlaywrightError:
        return "unavailable", {}
