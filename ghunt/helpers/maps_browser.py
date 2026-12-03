"""Read Maps contributions by rendering the profile page.

The counters on ``/maps/contrib/<gaia>/reviews`` are injected by the Maps
front-end, so the document served over plain HTTP never carries them. The
front-end fetches them from the MAS endpoint, which is the payload this module
intercepts: it holds both the counters and every review, with the coordinates
of each place.
Requires the optional ``playwright`` extra.
"""

import asyncio
import json
import re
from datetime import datetime, timezone

PROFILE_URL = "https://www.google.com/maps/contrib/{gaia}/reviews"
_MAS_PATH = "/locationhistory/preview/mas"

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


def _stats_from_mas(data: list) -> dict:
    """Counters out of ``data[16][8][0]``, keyed by the English names.

    Each row is ``[type_id, ..., label, count, icon, count, "N label"]``. The
    label is localised, so map on ``type_id``: 1 review, 2 rating, 3 photo.
    """
    stats = {"Reviews": 0, "Ratings": 0, "Photos": 0}
    names = {1: "Reviews", 2: "Ratings", 3: "Photos"}
    try:
        rows = data[16][8][0] or []
    except (IndexError, TypeError):
        return stats
    for row in rows:
        try:
            if row[0] in names:
                stats[names[row[0]]] = int(row[7] or 0)
        except (IndexError, TypeError, ValueError):
            continue
    return stats


def _parse_mas(payload: bytes) -> tuple[dict, list]:
    """Turn a MAS body into ``(stats, reviews)``.

    ``data[45][0]`` is the review list, ``data[22]`` the photos. Review layout:
    ``[_, _, [id, [_, _, created_us, ...], [[rating], ...]], _, [place]]``, the
    place being ``[position, ..., name, address, ..., types, ..., id]`` with
    ``position = [_, _, latitude, longitude]``.
    """
    from ghunt.objects.base import MapsReview

    data = json.loads(payload.decode("utf-8", "replace")[5:])
    stats = _stats_from_mas(data)

    reviews: list[MapsReview] = []
    try:
        entries = data[45][0] or []
    except (IndexError, TypeError):
        entries = []
    for entry in entries:
        try:
            review = MapsReview()
            review.id = entry[2][0]
            review.rating = entry[2][2][0][0]
            review.date = datetime.fromtimestamp(entry[2][1][3] / 1_000_000, tz=timezone.utc)
            place = entry[4]
            review.location.id = place[14][0]
            review.location.name = place[2]
            review.location.address = place[3]
            review.location.types = [t for t in (place[8] or []) if t]
            position = place[0]
            review.location.position.latitude = position[2]
            review.location.position.longitude = position[3]
            reviews.append(review)
        except (IndexError, TypeError, ValueError):
            continue
    return stats, reviews


async def get_reviews_via_browser(gaia_id: str, timeout: float = 30.0) -> tuple[str, dict, list]:
    """Render the contributor page and read the counters and the reviews.

    Returns ``("ok", stats, reviews)``, ``("empty", {}, [])`` when the page
    shows no counters, or ``("unavailable", {}, [])`` when a browser could not
    be used. Never raises.
    """
    gaia = str(gaia_id or "").strip()
    if not gaia.isdigit() or not 6 <= len(gaia) <= 24:
        return "unavailable", {}, []
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except ImportError:
        return "unavailable", {}, []

    captured: list[bytes] = []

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

                async def on_response(response):
                    if _MAS_PATH in response.url and response.status == 200:
                        try:
                            captured.append(await response.body())
                        except PlaywrightError:
                            pass

                page.on("response", on_response)
                await page.goto(PROFILE_URL.format(gaia=gaia), wait_until="domcontentloaded", timeout=timeout * 1000)

                # The front-end requests the counters in the background.
                for _ in range(int(timeout / _POLL)):
                    if captured:
                        break
                    await asyncio.sleep(_POLL)

                if captured:
                    try:
                        return ("ok", *_parse_mas(captured[0]))
                    except (ValueError, IndexError, TypeError, AttributeError):
                        pass

                # No payload: fall back to what the rendered page shows.
                for _ in range(int(timeout / _POLL)):
                    if stats := parse_stats(await page.evaluate(_COUNTERS_JS)):
                        return "ok", stats, []
                    await asyncio.sleep(_POLL)
                return "empty", {}, []
            finally:
                await browser.close()
    except PlaywrightError:
        return "unavailable", {}, []
