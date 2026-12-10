---
title: Polite Web Scraping at Scale
description: Scrape thousands of pages with rate limiting to avoid IP bans, retry on transient failures, and per-URL error tracking.
---

# Web Scraping

Scraping more than a handful of pages means solving several problems at once:
you need concurrency (sequential fetches are too slow), rate limiting (too fast
and you get IP-banned), retry (pages fail randomly with 503s and timeouts),
and error tracking (you need to know *which* URLs failed so you can retry them).
With raw `ThreadPoolExecutor` you end up hand-rolling all of this every time.

```python
import httpx
from bs4 import BeautifulSoup
from pyarallel import parallel_map, RateLimit, Retry

def scrape_page(url):
    r = httpx.get(url, timeout=10, follow_redirects=True)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    return {
        "url": url,
        "title": soup.title.string.strip() if soup.title and soup.title.string else None,
        "links": [a["href"] for a in soup.find_all("a", href=True)],
    }

urls = [...]  # hundreds or thousands of URLs

result = parallel_map(
    scrape_page, urls,
    workers=10,
    rate_limit=RateLimit(5, "second"),     # 5 req/s — polite enough to avoid bans
    retry=Retry.for_http(on=(httpx.HTTPStatusError, httpx.TransportError), attempts=3, backoff=2.0),
    timeout=300.0,                          # 5 min wall-clock limit for the whole job
)
```

**What pyarallel handles for you here:**

- **Rate limiting** prevents IP bans — the token bucket spreads requests evenly
  instead of bursting. `RateLimit(5, "second")` means one request every 200ms,
  not 5 requests in the first 10ms then silence.
- **Retry with backoff** handles transient 503s and connection resets without
  you writing try/except loops inside the worker.
- **Timeout** kills the entire operation if a site is unresponsive, instead of
  hanging forever on one slow page.
- **Structured errors** tell you exactly which URLs failed and why:

```python
if not result.ok:
    for idx, exc in result.failures():
        print(f"Failed: {urls[idx]} — {type(exc).__name__}: {exc}")

    # Retry just the failures with more patience
    failed_urls = [urls[idx] for idx, _ in result.failures()]
    retry_result = parallel_map(
        scrape_page, failed_urls,
        workers=3,
        rate_limit=RateLimit(1, "second"),
        retry=Retry(attempts=5, backoff=5.0),
    )
```

For large crawls (10K+ URLs), use streaming so results don't accumulate in
memory:

```python
from pyarallel import parallel_iter

for item in parallel_iter(scrape_page, url_generator(), workers=10,
                          rate_limit=RateLimit(5, "second"), window_size=500):
    if item.ok:
        save_to_db(item.value)
    else:
        log_failed_url(item.index, item.error)
```

## Multi-Host Crawls: Per-Domain Limits & Circuit Breaking

When crawling **many domains at once**, a single global rate limit either
throttles healthy hosts behind one slow domain or hammers a single small
site. Pair `KeyedLimiter` (per-domain pacing without head-of-line blocking)
with `KeyedBreaker` (skip a host that starts returning `403` / WAF blocks
without aborting the rest of the crawl):

```python
from urllib.parse import urlparse
from pyarallel import KeyedBreaker, KeyedLimiter, RateLimit, Retry, Skipped, parallel_map

per_host = KeyedLimiter(
    key=lambda url: urlparse(url).netloc,
    rate=RateLimit(2, "second", burst=2),
    max_in_flight=3,
)

breaker = KeyedBreaker(
    key=lambda url: urlparse(url).netloc,
    trip_on=lambda exc: getattr(getattr(exc, "response", None), "status_code", None) == 403,
    threshold=3,
    within=60.0,
    cooldown=300.0,
)

result = parallel_map(
    scrape_page,
    urls,
    workers=20,
    rate_limit=per_host,
    breaker=breaker,
    retry=Retry.for_http(on=(httpx.HTTPStatusError, httpx.TransportError), attempts=3),
    max_errors=50,
)

skipped_hosts = {
    err.key for _, err in result.failures() if isinstance(err, Skipped)
}
```

- A `429 Retry-After` from `site-a.com` pauses only `site-a.com`; healthy
  hosts continue at full speed.
- If a host begins refusing requests with `403`, `KeyedBreaker` marks its
  remaining URLs `Skipped` without counting them toward `max_errors=50`.


