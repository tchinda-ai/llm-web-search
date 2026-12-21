"""
core/search.py — web search via SearXNG.

No UI framework imports. Errors are raised as standard Python exceptions
so each client (Streamlit, Flask, CLI…) can handle them appropriately.
"""

import json
import random
import re
import socket
import time
import urllib.parse
import urllib.request
from datetime import datetime
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

from .config import SEARCH_PROVIDER, SEARXNG_URL, SERPER_API_KEY


def _use_serper() -> bool:
    """Returns True when Serper.dev should be used as the search backend."""
    if SEARCH_PROVIDER == "searxng":
        return False
    if SEARCH_PROVIDER == "serper":
        if not SERPER_API_KEY:
            raise RuntimeError("SEARCH_PROVIDER=serper requires SERPER_API_KEY to be set in .env")
        return True
    return bool(SERPER_API_KEY)


_SERPER_CM_MARKERS = (
    "cameroon", "cameroun", "douala", "yaounde", "yaoundé", "buea", "bamenda",
    "bafoussam", "garoua", "limbe", "kribi", "maroua", "ngaoundere", "ngaoundéré",
    "dschang", "edea", "édéa", "ebolowa", "bertoua",
)

_SERPER_FR_MARKERS = (
    "cameroun", "yaoundé", "conférence", "salon", "forum", "atelier",
    "webinaire", "foire", "formation", "sommet", "en ligne", "culturel", "agricole",
)


def _fetch_serper_results(clean_query: str, num_results: int = 10) -> list[dict]:
    """Queries Serper.dev Google SERP API and returns normalized search result dicts."""
    q_lower = clean_query.lower()
    payload: dict = {
        "q": clean_query,
        "num": min(max(num_results, 1), 10),
        "hl": "fr" if any(m in q_lower for m in _SERPER_FR_MARKERS) else "en",
    }
    if any(m in q_lower for m in _SERPER_CM_MARKERS):
        payload["gl"] = "cm"

    print(f"Querying Serper.dev (gl={payload.get('gl', 'global')}, hl={payload['hl']}): {clean_query}")

    req = urllib.request.Request(
        "https://google.serper.dev/search",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "X-API-KEY": SERPER_API_KEY,
            "Content-Type": "application/json",
            "User-Agent": "llm-web-search/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    normalized: list[dict] = []
    for item in data.get("organic", []):
        url = item.get("link", "")
        if not url:
            continue
        snippet = item.get("snippet", "")
        date_str = item.get("date", "")
        if date_str and date_str not in snippet:
            snippet = f"[{date_str}] {snippet}".strip()
        normalized.append({
            "url": url,
            "title": item.get("title", ""),
            "content": snippet,
        })
    return normalized


def enrich_query(prompt: str) -> str:
    """Appends the current year to time-sensitive queries only if a year isn't already present.

    Ensures search engines return fresh results rather than old pages when
    the user asks about events, news, top lists, etc.
    """
    import re
    # If the query already has a target year (e.g. 2024, 2025, 2026, 2027), do not append another year!
    if re.search(r'\b202[4-9]\b', prompt):
        return prompt

    now = datetime.now()
    year = now.year + 1 if now.month == 12 else now.year
    time_keywords = [
        "latest", "upcoming", "current", "top", "best", "new",
        "events", "news", "recently", "this year",
    ]
    if any(kw in prompt.lower() for kw in time_keywords):
        return f"{prompt} {year}"
    return prompt


def sanitize_url(raw_url: str, discard_domains: list[str]) -> str | None:
    """Sanitizes raw search URLs, unwrapping Google redirects and dropping spam/malformed URLs."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    raw_url = raw_url.strip()
    if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
        return None

    try:
        parsed = urlparse(raw_url)
        netloc = parsed.netloc.lower()

        # Reject malformed hostnames (e.g., http:///url, http://url/, or no TLD)
        if not netloc or netloc in ("url", "localhost") or "." not in netloc:
            return None

        # Unwrap Google search redirect wrappers (e.g. google.com/url?q=https://real-target.com)
        if "google." in netloc and parsed.path.startswith("/url"):
            qs = urllib.parse.parse_qs(parsed.query)
            target = qs.get("q", qs.get("url", []))
            if target and target[0].startswith(("http://", "https://")):
                return sanitize_url(target[0], discard_domains)
            return None

        if any(d in netloc for d in discard_domains):
            return None

        return raw_url
    except Exception:
        return None


def check_robots_txt(urls: list[str]) -> list[str]:
    """Filters URLs that disallow crawling according to their robots.txt."""
    allowed: list[str] = []
    default_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(3.0)  # fast 3s timeout to prevent hanging on robots.txt
    try:
        for url in urls:
            try:
                robots_url = f"{urlparse(url).scheme}://{urlparse(url).netloc}/robots.txt"
                rp = RobotFileParser(robots_url)
                rp.read()
                if rp.can_fetch("*", url):
                    allowed.append(url)
            except Exception:
                allowed.append(url)
    finally:
        socket.setdefaulttimeout(default_timeout)
    return allowed


_CAMEROON_GEO_MARKERS = (
    "cameroon", "cameroun", "douala", "yaounde", "yaoundé", "buea", "bamenda",
    "bafoussam", "garoua", "limbe", "kribi", "maroua", "ngaoundere", "ngaoundéré",
    "dschang", "edea", "édéa", "ebolowa", "bertoua", "cemac", "africa", "afrique", ".cm"
)

_GENERIC_SECTION_PATHS = frozenset({
    "", "/culture", "/technology", "/tech", "/finance", "/business",
    "/news", "/agriculture", "/education", "/health", "/fr/culture", "/en/culture"
})


def _is_relevant_result(result: dict, clean_query: str) -> bool:
    """Filters out generic section homepages, definition pages, and off-region results."""
    url = result.get("url", "")
    path = urlparse(url).path.rstrip("/").lower()

    if path in _GENERIC_SECTION_PATHS or "what-is-" in path or "definition-of-" in path:
        return False

    q_lower = clean_query.lower()
    is_geo_query = any(m in q_lower for m in _CAMEROON_GEO_MARKERS)
    if is_geo_query:
        haystack = f"{url} {result.get('title', '')} {result.get('content', '')}".lower()
        if not any(m in haystack for m in _CAMEROON_GEO_MARKERS):
            return False

    return True


def get_web_urls(search_term: str, num_results: int = 15) -> tuple[list[str], str]:
    """Searches SearXNG and returns crawlable URLs plus a snippet context string."""
    discard_domains = [
        "youtube.com", "britannica.com", "vimeo.com",
        "support.google.com", "accounts.google.com", "productforums.google.com",
        "support.microsoft.com", "apps.microsoft.com",
        # App stores & Social media (never contain event schedules/listings)
        "play.google.com", "chromewebstore.google.com", "apkpure.com", "softonic.com",
        "instagram.com", "tiktok.com",
        # Dictionary & Encyclopedia spam
        "merriam-webster.com", "dictionary.com", "cambridge.org", "wiktionary.org", "wikipedia.org",
        "mochidictionary.net", "soha.vn", "zim.vn", "larousse.fr", "cnrtl.fr",
        "dictionnaire-academie.fr", "linternaute.fr", "investopedia.com", "howtogeek.com",
        "iciba.com", "collinsdictionary.com", "yourdictionary.com", "thefreedictionary.com",
        "wordreference.com", "linguee.com", "reverso.net",
        # Product reviews, affiliate SEO blogs & SEO spam
        "oneclearwinner.com",
        # Sports scores & betting
        "flashscore.es", "flashscore.com", "flashscore.com.ve",
        # Financial tickers, market data & crypto exchanges (contain stock/price tickers, not events)
        "tradingview.com", "binance.com", "coinmarketcap.com", "coingecko.com",
        "thestreet.com", "investing.com", "finance.yahoo.com", "marketwatch.com",
        # Corporate documentation & cloud consoles
        "aws.amazon.com", "signin.aws.amazon.com", "docs.aws.amazon.com",
        "learn.microsoft.com", "devblogs.microsoft.com", "plaid.com", "ibm.com",
        # Streaming & movie review sites
        "watch.plex.tv", "moviemezzanine.com", "netflix.com", "spotify.com",
        # Foreign government & vehicle registry portals
        "gov.vn", "chinhphu.vn", "thuvienphapluat.vn", "ketoannavi.vn", "luatvietnam.vn",
        "gov.pk", "txdmv.gov", "dmv.gov", "sssanswers.com", "norfolk.gov", "nrha.us",
        "culture.gouv.fr", "gouv.fr",
        # Generic explainers & non-African media portals
        "livescience.com", "theculturefactor.com", "radiofrance.fr", "mdpi.com",
        "dle.rae.es", "blogspot.com", "walmart.com", "walmart.ca",
        "mountainproject.com", "deepl.com", "isitnearme.com",
        # Non-event media, movies & video game release calendars
        "rottentomatoes.com", "moviefone.com", "imdb.com", "fandango.com",
        "sensacine.com", "warnerbros.com", "sky.com", "wavy.com", "whro.org",
        "canaltech.com.br", "techtudo.com.br", "globo.com", "baidu.com",
        "movieinsider.com", "ign.com", "globaltv.com", "globalplayer.com",
        # Car auctions & non-tech / non-business aggregators
        "wynnresorts.com", "broadarrowauctions.com",
        # Low quality / predatory conference-alert aggregators and scrapers
        "theupcoming.co.uk", "upcoming.org", "whats-on.co.uk",
        "academicworldresearch.org", "conferencealerts.co.in",
        "internationalconferencealerts.com", "allconferencealert.com",
        "conferencealerts.com", "worldconferencealerts.com",
        "conferenceineurope.net",
        # Non-software real-estate developer bootcamps
        "endure-group.com",
        # Consistently timing out on Crawl4AI / geo-blocked
        "allconferencealert.net", "conferencelists.com",
        "yesinvestafrica.com",
    ]

    try:
        # Strip filler words (like "upcoming") so search engines don't match movie/game lists or dictionaries
        clean_query = re.sub(r'\b(upcoming|latest|current)\b', '', search_term, flags=re.IGNORECASE)
        clean_query = re.sub(r'\s+', ' ', clean_query).strip()
        if not clean_query:
            clean_query = search_term

        if _use_serper():
            provider_name = "Serper.dev"
            raw_hits = _fetch_serper_results(clean_query, num_results=num_results)
        else:
            provider_name = "SearXNG"
            params = urllib.parse.urlencode({
                "q": clean_query,
                "format": "json",
                "language": "all",
                "engines": "google,bing,yahoo,google news",
            })
            req_url = f"{SEARXNG_URL}/search?{params}"
            print(f"Querying SearXNG: {req_url}")

            # Throttling Safety: Jitter between sequential searches
            time.sleep(random.uniform(2.5, 4.0))

            req = urllib.request.Request(req_url, headers={"User-Agent": "llm-web-search/1.0"})
            with urllib.request.urlopen(req, timeout=28) as resp:
                data = json.loads(resp.read().decode())

            if data.get("unresponsive_engines"):
                print(f"SearXNG unresponsive engines: {data['unresponsive_engines']}")

            raw_hits = data.get("results", [])

        valid_results = []
        for r in raw_hits:
            clean_url = sanitize_url(r.get("url", ""), discard_domains)
            if clean_url:
                r_copy = dict(r)
                r_copy["url"] = clean_url
                if _is_relevant_result(r_copy, clean_query):
                    valid_results.append(r_copy)

        print(f"{provider_name} raw hits: {len(raw_hits)}, relevant after filter: {len(valid_results)}")
        raw_results = valid_results[:num_results]

        if not raw_results:
            raise ValueError(f"{provider_name} returned no results for this query. Try rephrasing.")

        urls = [r["url"] for r in raw_results]
        print(f"Found {len(urls)} URLs from {provider_name}")

        # Build snippet context: used as a fast first-pass context layer.
        snippet_parts = [
            f"[Source: {r['url']}]\n**{r.get('title', '')}**\n{r.get('content', '')}"
            for r in raw_results
            if r.get("content")
        ]
        snippet_context = "\n\n".join(snippet_parts)

        return check_robots_txt(urls), snippet_context

    except ValueError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Failed to fetch results from the web: {exc}") from exc


def get_web_urls_multi(queries: list[str], max_results_per_query: int = 8, max_total_urls: int = 8) -> tuple[list[str], str]:
    """Executes multiple queries against SearXNG and aggregates the results.
    
    Args:
        queries (list[str]): The list of enriched queries to search.
        max_results_per_query (int): Max URLs to extract per query.
        max_total_urls (int): Max URLs to return in total to avoid crawling overload.
        
    Returns:
        tuple[list[str], str]: Deduplicated list of URLs and aggregated snippet context.
    """
    all_urls = []
    seen_urls = set()
    all_snippets = []
    
    # Process at most 4 queries to prevent rate-limiting and query spam
    for query in queries[:4]:
        if len(all_urls) >= max_total_urls:
            break
        try:
            urls, snippet = get_web_urls(search_term=query, num_results=max_results_per_query)
            for url in urls:
                if url not in seen_urls:
                    seen_urls.add(url)
                    all_urls.append(url)
                    if len(all_urls) >= max_total_urls:
                        break
            if snippet:
                all_snippets.append(f"--- Results for: {query} ---\n{snippet}")
        except ValueError:
            print(f"SearXNG returned no results for query variant: {query}")
            continue
        except Exception as exc:
            print(f"Error fetching variant '{query}': {exc}")
            continue

    if not all_urls:
        # Fallback: if all specific queries failed, try a simplified broad search from the root query
        if queries:
            root = queries[0]
            clean_root = re.sub(r'\b(upcoming|latest|current|online|virtual|events?|202[4-9])\b', '', root, flags=re.IGNORECASE).strip()
            clean_tokens = [w for w in clean_root.split() if len(w) > 2][:3]
            fallback_query = " ".join(clean_tokens) + " events 2026"
            print(f"All query variants returned 0 results. Trying simplified broad fallback: '{fallback_query}'")
            try:
                fallback_urls, fallback_snippet = get_web_urls(search_term=fallback_query, num_results=max_results_per_query)
                if fallback_urls:
                    return fallback_urls, fallback_snippet
            except Exception as fb_exc:
                print(f"Fallback search also failed: {fb_exc}")

        raise ValueError("SearXNG returned no results for any of the queries.")

    return all_urls, "\n\n".join(all_snippets)
