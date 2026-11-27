"""GDELT DOC 2.0 API provider - free, no API key required."""

from typing import List, Dict, Any
from datetime import datetime
import time
import requests
from app.providers.base import NewsSourceProvider, NewsArticle, describe_request_error
from app.config import settings

GDELT_ENDPOINT = "https://api.gdeltproject.org/api/v2/doc/doc"

# GDELT's free DOC API has no published quota but rate-limits bursts hard
# (429s start almost immediately without pacing). Space requests out and
# trip a circuit breaker on repeated 429s instead of hammering it once per
# company across a run of hundreds/thousands of companies.
MIN_REQUEST_INTERVAL = 5.0  # seconds between requests
BACKOFF_SECONDS = 30  # wait once on a 429 before giving the retry a chance

# A 429 means "too fast right now", not "down for the day": pause, then
# reopen automatically so the remaining companies still get searched.
COOLDOWN_SECONDS = 300


class GDELTProvider(NewsSourceProvider):
    """Broad news coverage via GDELT's free DOC 2.0 search API.

    GDELT only returns title/url/domain/date, no snippet - it is meant as
    a wide, cheap first pass; GNews (or another paid provider) is used on
    top of it to fill in descriptions for validation.
    """

    def __init__(self, timeout: int = None):
        self.timeout = timeout or settings.NEWS_SEARCH_TIMEOUT
        self._last_request_at = 0.0
        self.rate_limited = False
        self._blocked_until = 0.0
        self.last_call_error = None
        self._skip_notice_shown = False

    def _cooldown_expired(self) -> bool:
        """Reopen the circuit once the rate-limit cooldown has elapsed."""
        if not self.rate_limited:
            return True
        if time.monotonic() < self._blocked_until:
            return False

        print("[GDELT] Pausa terminata, riprovo")
        self.rate_limited = False
        self._skip_notice_shown = False
        return True

    def _throttle(self):
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < MIN_REQUEST_INTERVAL:
            time.sleep(MIN_REQUEST_INTERVAL - elapsed)
        self._last_request_at = time.monotonic()

    def _get(self, params: dict) -> requests.Response:
        self._throttle()
        response = requests.get(GDELT_ENDPOINT, params=params, timeout=self.timeout)
        if response.status_code == 429:
            print(f"[GDELT] Rate limited, backing off {BACKOFF_SECONDS}s and retrying once")
            time.sleep(BACKOFF_SECONDS)
            self._throttle()
            response = requests.get(GDELT_ENDPOINT, params=params, timeout=self.timeout)
        return response

    def search_company_news(
        self, company_name: str, keywords: List[str] = None
    ) -> List[NewsArticle]:
        self.last_call_error = None

        if not self._cooldown_expired():
            # Say this once, not once per company: on a large company list
            # it buries every other line in the log.
            if not self._skip_notice_shown:
                remaining = int(self._blocked_until - time.monotonic())
                print(f"[GDELT] In pausa per altri ~{remaining}s (rate limit): aziende saltate nel frattempo")
                self._skip_notice_shown = True
            self.last_call_error = "in pausa dopo rate limit"
            return []

        query = f'"{company_name}"'
        if keywords:
            query += " " + " ".join(keywords)

        params = {
            "query": query,
            "mode": "artlist",
            "maxrecords": settings.NEWS_MAX_RESULTS_PER_COMPANY,
            "format": "json",
            "sort": "datedesc",
            # Same window as the other providers. GDELT's free DOC API caps
            # the timespan at roughly three months, so a larger setting is
            # clamped rather than silently rejected.
            "timespan": f"{min(settings.NEWS_SEARCH_DAYS, 90)}d",
        }

        try:
            response = self._get(params)
            if response.status_code == 429:
                print(f"[GDELT] Ancora rate limited dopo il backoff: pausa di {COOLDOWN_SECONDS}s, poi riprova")
                self.rate_limited = True
                self._blocked_until = time.monotonic() + COOLDOWN_SECONDS
                self._skip_notice_shown = False
                self.last_call_error = "HTTP 429"
                return []
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError) as e:
            print(f"[GDELT] Error searching '{company_name}': {e}")
            self.last_call_error = describe_request_error(e, self.timeout)
            return []

        articles = data.get("articles", []) if isinstance(data, dict) else []
        results = []

        for item in articles:
            url = item.get("url")
            title = item.get("title")
            if not url or not title:
                continue

            results.append(NewsArticle(
                title=title,
                url=url,
                source_name=item.get("domain", "GDELT"),
                source_type="gdelt",
                published_date=self._parse_seendate(item.get("seendate")),
                summary=None,
                access_status="available",
                license_scope="metadata_only",
            ))

        return results

    @staticmethod
    def _parse_seendate(seendate: str) -> datetime:
        if not seendate:
            return datetime.utcnow()
        try:
            return datetime.strptime(seendate, "%Y%m%dT%H%M%SZ")
        except ValueError:
            return datetime.utcnow()

    def fetch_article_metadata(self, url: str) -> Dict[str, Any]:
        return {"title": None, "published_date": None, "summary": None, "source": "gdelt"}

    def fetch_article_content(self, url: str) -> str:
        return None

    def check_access(self) -> bool:
        try:
            response = requests.get(
                GDELT_ENDPOINT,
                params={"query": "test", "mode": "artlist", "maxrecords": 1, "format": "json"},
                timeout=self.timeout,
            )
            return response.status_code == 200
        except requests.RequestException:
            return False

    def is_enabled(self) -> bool:
        return settings.GDELT_ENABLED
