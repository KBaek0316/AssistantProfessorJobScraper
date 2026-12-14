import random
import re
import time
from typing import Dict, List, Optional, Set
from bs4 import BeautifulSoup
from .base import BaseScraper, JobPosting


class LinkedInScraper(BaseScraper):
    """Scraper for public LinkedIn job postings using the guest search API."""

    GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
    JOB_DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_key}"

    USER_AGENTS = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
    )

    TARGET_LOCATIONS = [
        "United States",
        "Canada",
        "Europe",
        "South Korea",
        "Japan",
        "Singapore",
        "Hong Kong",
    ]

    # Stop LinkedIn for the remainder of the run only after 4 consecutive hard-failed requests
    # (i.e. 16 consecutive HTTP 429s with zero 200 responses), avoiding false trips on stochastic 429s.
    MAX_CONSECUTIVE_HARD_BLOCKS = 4

    def __init__(self):
        super().__init__("LinkedIn")
        self._seen_job_keys: Set[str] = set()
        self._hard_block_streak: int = 0

    def _guest_get(
        self,
        url: str,
        params: Optional[Dict[str, object]] = None,
        max_attempts: int = 4,
        context: str = "",
    ):
        """
        Perform a stateless GET against LinkedIn's guest API with bounded retry backoff.
        LinkedIn's Cloudflare edge routinely returns stochastic HTTP 429s on 1-2 attempts
        before returning HTTP 200; clearing cookies and rotating User-Agent recovers reliably
        without ever sleeping on Retry-After headers.
        """
        if self.is_rate_limited:
            return None

        last_resp = None
        for attempt in range(max_attempts):
            try:
                # Clear accumulated guest tracking cookies so retries aren't tied to a throttled session
                self.session.cookies.clear()
                headers = {
                    "User-Agent": self.USER_AGENTS[(attempt + random.randint(0, len(self.USER_AGENTS) - 1)) % len(self.USER_AGENTS)],
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                }
                resp = self.session.get(url, params=params, headers=headers, timeout=self.DEFAULT_TIMEOUT)
                last_resp = resp

                if resp.status_code == 200:
                    self._hard_block_streak = 0
                    self._consecutive_blocks = 0
                    return resp

                if resp.status_code == 429:
                    if attempt + 1 < max_attempts:
                        delay = min(2.5 * (attempt + 1) + random.uniform(0.3, 1.0), 9.0)
                        self.logger.debug(
                            f"[LinkedIn] Stochastic HTTP 429{f' ({context})' if context else ''} "
                            f"(attempt {attempt + 1}/{max_attempts}); retrying in {delay:.1f}s..."
                        )
                        time.sleep(delay)
                        continue
                else:
                    # Non-429 HTTP error (e.g. 404/400/5xx) — do not keep retrying
                    return resp
            except Exception as e:
                self.logger.debug(f"[LinkedIn] Request error{f' ({context})' if context else ''} (attempt {attempt + 1}/{max_attempts}): {e}")
                if attempt + 1 < max_attempts:
                    time.sleep(2.0)

        # Exhausted all retries on HTTP 429
        if last_resp is not None and last_resp.status_code == 429:
            self._hard_block_streak += 1
            if self._hard_block_streak >= self.MAX_CONSECUTIVE_HARD_BLOCKS:
                self.is_rate_limited = True
                self.logger.warning(
                    f"[LinkedIn] {self._hard_block_streak} consecutive hard-blocked requests{f' ({context})' if context else ''}. "
                    "Tripping circuit breaker for this run."
                )
            else:
                self.logger.warning(
                    f"[LinkedIn] HTTP 429 persisted after {max_attempts} attempts{f' ({context})' if context else ''} "
                    f"({self._hard_block_streak}/{self.MAX_CONSECUTIVE_HARD_BLOCKS} hard blocks); skipping page."
                )
        return last_resp

    def _fetch_job_description(self, job_key: str) -> str:
        """Fetch detailed job description snippet from LinkedIn guest API with stochastic-429 retry."""
        url = self.JOB_DETAIL_URL.format(job_key=job_key)
        resp = self._guest_get(url, max_attempts=3, context=f"detail {job_key}")
        if resp is not None and resp.status_code == 200:
            try:
                soup = BeautifulSoup(resp.text, "html.parser")
                desc = soup.find("div", class_=re.compile("description__text|show-more-less-html__markup"))
                if desc:
                    return desc.get_text(" ", strip=True)[:4000]
            except Exception as e:
                self.logger.debug(f"Failed parsing description for {job_key}: {e}")
        return ""

    def _parse_cards(self, html_text: str, loc: str, max_add: int, seen_ids: Set[str]) -> List[JobPosting]:
        """Parse LinkedIn guest search HTML cards into validated JobPosting objects."""
        soup = BeautifulSoup(html_text, "html.parser")
        cards = soup.find_all("li")
        parsed: List[JobPosting] = []

        for card in cards:
            if len(parsed) >= max_add:
                break

            title_elem = (
                card.find("h3", class_=re.compile(r"base-search-card__title|job-search-card__title", re.I))
                or card.find("a", class_=re.compile(r"base-card__full-link", re.I))
            )
            link_elem = card.find("a", href=re.compile(r"/jobs/view/|linkedin\.com/jobs/"))

            if not title_elem or not link_elem:
                continue

            title = title_elem.get_text(strip=True)
            raw_link = link_elem.get("href", "").split("?")[0]
            if not raw_link or not title:
                continue

            card_text = card.get_text(" ", strip=True)
            if not JobPosting.is_valid_faculty_posting(title, card_text):
                continue

            id_match = re.search(r"/jobs/view/(?:[a-zA-Z0-9\-]+-)?(\d+)", raw_link) or re.search(r"(\d{8,})", raw_link)
            job_key = id_match.group(1) if id_match else raw_link
            if job_key in seen_ids or job_key in self._seen_job_keys:
                continue
            seen_ids.add(job_key)
            self._seen_job_keys.add(job_key)

            sub_elem = card.find("h4", class_=re.compile(r"base-search-card__subtitle|job-search-card__subtitle", re.I))
            institution = sub_elem.get_text(strip=True) if sub_elem else "University / Institution"

            loc_elem = card.find("span", class_=re.compile(r"job-search-card__location", re.I))
            location = loc_elem.get_text(strip=True) if loc_elem else loc

            if not JobPosting.is_allowed_location(location, institution=institution):
                continue

            time_elem = card.find("time")
            posted_date = time_elem.get_text(strip=True) if time_elem else "Recently"

            job_id = JobPosting.generate_id("linkedin", job_key)
            raw_description = card_text

            deadline = f"Posted {posted_date}"
            text_dl = JobPosting.extract_deadline_from_text(raw_description)
            if text_dl:
                deadline = text_dl

            parsed.append(
                JobPosting(
                    id=job_id,
                    title=title,
                    institution=institution,
                    field="Not specified",
                    location=location,
                    deadline=deadline,
                    salary="Not specified",
                    link=raw_link,
                    source="LinkedIn",
                    raw_description=raw_description,
                )
            )

        return parsed

    def scrape(self, query: str = "Assistant Professor Transportation", max_results: int = 20) -> List[JobPosting]:
        self.logger.info(
            f"Querying LinkedIn Guest API for: '{query}' across target locations: {', '.join(self.TARGET_LOCATIONS)}"
        )
        postings: List[JobPosting] = []
        if self.is_rate_limited:
            return postings
        seen_ids: Set[str] = set()

        max_total = max(max_results * 2, 35)

        for loc in self.TARGET_LOCATIONS:
            if len(postings) >= max_total or self.is_rate_limited:
                break

            # Primary US market gets 2 recent pages (past 14 days, newest-first) + 1 relevance fallback;
            # international markets get 1 recent page (past 14 days, newest-first) to surface new openings quickly.
            is_us = loc == "United States"
            loc_max = max(max_results, 20) if is_us else max(5, max_results // 2)
            search_passes = (
                [
                    {"keywords": query, "location": loc, "sortBy": "DD", "f_TPR": "r1209600", "start": 0},
                    {"keywords": query, "location": loc, "sortBy": "DD", "f_TPR": "r1209600", "start": 10},
                    {"keywords": query, "location": loc, "start": 0},
                ]
                if is_us
                else [
                    {"keywords": query, "location": loc, "sortBy": "DD", "f_TPR": "r1209600", "start": 0},
                ]
            )

            self.logger.info(f"  -> LinkedIn querying location: '{loc}' (quota: up to {loc_max})...")
            loc_count = 0

            for pass_idx, params in enumerate(search_passes):
                if loc_count >= loc_max or len(postings) >= max_total or self.is_rate_limited:
                    break

                resp = self._guest_get(
                    self.GUEST_URL,
                    params=params,
                    max_attempts=4,
                    context=f"search '{query}' ({loc}, start={params['start']})",
                )
                if resp is None or resp.status_code != 200:
                    # Skip remaining pages for this location if page 0 failed
                    break

                remaining_budget = min(loc_max - loc_count, max_total - len(postings))
                page_postings = self._parse_cards(resp.text, loc=loc, max_add=remaining_budget, seen_ids=seen_ids)
                postings.extend(page_postings)
                loc_count += len(page_postings)

                # If a paginated date-sorted page returned fewer than 8 raw cards, no more recent pages exist
                if pass_idx == 0 and params.get("sortBy") == "DD" and resp.text.count("<li") < 8:
                    # Skip start=10 date page; still allow US relevance fallback if configured
                    if is_us and len(search_passes) > 2:
                        continue
                    break

                self.polite_sleep(1.5, 2.8)

        self.logger.info(f"Retrieved {len(postings)} listings from LinkedIn across target locations")
        return postings
