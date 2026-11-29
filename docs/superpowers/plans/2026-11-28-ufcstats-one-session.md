# ufcstats one-session handshake: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** prod scrapes pass ufcstats' changed proof-of-work check again, so `/v1/` publishes before UFC Fight Night Adesanya vs. Magomedov (2026-12-05).

**Architecture:** replace `ScraplingTransport` (scrapling `Fetcher` for GETs, and a new curl_cffi session for each POST) with `CurlTransport`. It holds **one** `curl_cffi` `Session(impersonate="chrome")` for the client's lifetime, and every GET and the challenge POST go through it. `Client`, the `Transport` protocol, the cookie cache, rate limiting and backoff stay as they are. `pow.parse_challenge` learns the new `target="00"` form.

**Tech Stack:** Python 3.13, curl_cffi (already a transitive dependency via scrapling), pytest, uv.

**Spec:** the diagnosis of 2026-11-28 below. There is no separate spec doc.

## Diagnosis (the spec)

- Since about 2026-11-20 ufcstats has served a reworked challenge page (new fixture `tests/fixtures/ufcstats/challenge_target.html`), and it accepts a solution only from the client that fetched the challenge.
- Prod logs for 2026-11-27, 2026-11-28 and the manual run: `challenge POST returned 200 without _fmc` (twice), then `browser fallback failed: … Executable doesn't exist …/chromium-1248/chrome`, then scrape exit 1.
- Run by hand on the VPS, one curl_cffi session doing GET, then POST `/__c`, then GET returned **204 + `Set-Cookie: _fmc` (Max-Age 604800), and the reload PASSED**.
- A `_fmc` earned in a curl_cffi session and then sent by scrapling's `Fetcher` still got the challenge page. So the cookie is tied to the client too.
- During the 2026-11-21 fight night there were no 403/429 responses and no backoffs. This is a global change at ufcstats, not throttling.

> **Correction 2026-11-28 (Task 5):** the "tied to the client" reading above was wrong. The user's live run after Tasks 1-4 failed the same way. The cause is a redirect: `http://ufcstats.com/…` answers 301 to `https://ufcstats.com:443/…`, which answers 301 to `https://www.ufcstats.com:443/…`, and curl repeats a redirected POST as a GET. The hand-run that passed used `https://www.ufcstats.com` directly. See Task 5.

## Global Constraints

- At least 3 s between ufcstats requests; 403/429/5xx back off 120 s, and the second in a row halts. Unchanged (`Client`).
- The challenge POST is HTTP/1.1 with an urlencoded body, `Content-Type: application/x-www-form-urlencoded`, and `Origin` and `Referer` set to the page (scraper.tdd.md, verified 2026-10-25 and 2026-11-28).
- `_fmc` is cached for 7 days in `--cookie-file` (`COOKIE_TTL = 7 * 86400`), unchanged.
- No new dependencies. Don't touch the Docker image (the browser decision is Task 3, and it's the user's).
- Default pytest stays offline. Network tests carry `@pytest.mark.live` and run only with `-m live`.
- TDD evidence goes in `docs/tdd/one-session.tdd.md`, with the RED and GREEN commits in the style of the other `docs/tdd/*.tdd.md` files.
- Claude doesn't make live ufcstats requests (the classifier blocks them). The user runs every `-m live` and VPS step.

## Review Focus

1. **A cached cookie from an earlier run, used by a new process's new session.** Expected: either it passes, or the client re-solves once in the new session. It never halts. Test: `test_stale_cookie_in_a_new_session_is_resolved_by_a_fresh_solve` (Task 2).
2. **The challenge reply is 2xx with no `_fmc`, but the session now holds it** (the server sets it on a redirect or the reload). Expected: the client reads the cookie from the session's jar, not only from the reply's headers. Test: `test_curl_transport_reports_session_jar_cookies` (Task 2).
3. **A network error mid-session** (connection reset). Expected: `TransportError`, retried once, as today. The session stays usable. Test: `test_curl_transport_wraps_exceptions` (Task 2).
4. **A difficulty above 2 in either syntax** (`target="000"` or `new Array(3+1).join('0')`). Expected: the solver searches for that many zeros. Test: `test_parse_target_literal_difficulty` (Task 1).
5. **The browser fallback when no browser is installed.** Expected: a `Halt` whose message says the image has no browser, not Playwright's install banner. Test: `test_missing_browser_halts_with_a_plain_message` (Task 3).

---

### Task 1: parse the new challenge format

**Files:**
- Modify: `src/fightcard/ufcstats/pow.py` (`_DIFFICULTY`, `parse_challenge`)
- Add fixture: `tests/fixtures/ufcstats/challenge_target.html` (already copied from the live page fetched 2026-11-28)
- Test: `tests/ufcstats/test_pow.py`

**Interfaces:**
- Produces: `parse_challenge(html) -> Challenge(nonce, difficulty, path)`, same signature. It now reads `target="<zeros>"` as `difficulty=len(zeros)` and still reads the old `new Array(N+1).join('0')` form.

- [ ] **Step 1: write the failing tests** in `test_pow.py`:
  - `test_parse_target_literal_difficulty`: `parse_challenge(fixture_html("challenge_target.html")) == Challenge("ca3ea124529c7eb2", 2, "/__c")`. The same page with `target="00"` replaced by `target="000"` gives `difficulty == 3`.
  - `test_old_array_join_form_still_parses`: `challenge.html` still gives difficulty 2. With the text changed to `new Array(3+1)` it gives 3.
  - `test_target_page_is_a_challenge`: `is_challenge(challenge_target.html)` is True.
- [ ] **Step 2: run** `uv run pytest tests/ufcstats/test_pow.py -v`. Expected: FAIL only on the `000` → 3 case, because today it falls back to the default 2.
- [ ] **Step 3: implement.** Add `_TARGET = re.compile(r'target\s*=\s*"(0+)"')`. `parse_challenge` tries `_DIFFICULTY`, then `_TARGET` (`len`), then the default 2.
- [ ] **Step 4: run** `uv run pytest tests/ufcstats -v`. Expected: PASS.
- [ ] **Step 5: commit**: RED first (`test: RED - …`), then GREEN (`fix: GREEN - pow parses target="00"`), as the repo does.

### Task 2: one curl_cffi session for all ufcstats traffic

**Files:**
- Modify: `src/fightcard/ufcstats/client.py` (replace `ScraplingTransport` with `CurlTransport`; `Client.__init__` defaults to it; drop the `Fetcher` import, keep `StealthyFetcher`; update the module docstring)
- Test: `tests/ufcstats/test_client.py` (swap the `test_scrapling_transport_*` adapter tests for `CurlTransport` ones, with curl_cffi's `Session` faked by monkeypatching `mod.CurlSession`)
- Test: `tests/ufcstats/test_client_live.py` (new, `@pytest.mark.live`)

**Interfaces:**
- Consumes: `Transport` protocol, `HttpResponse`, `TransportError` (unchanged).
- Produces:
  - `class CurlTransport`, whose `__init__(self, session_factory=lambda: CurlSession(impersonate="chrome"))` creates its session lazily, once.
  - `CurlTransport.get(url, cookies) -> HttpResponse`: `session.get(url, cookies=cookies, timeout=30)`.
  - `CurlTransport.post(url, data, cookies, referer) -> HttpResponse`: the same session, `http_version="v1"`, urlencoded body, the 3 headers from Global Constraints.
  - Both return `HttpResponse(status_code, text, cookies)`, where `cookies` merges the reply's cookies **with the session jar** (Review Focus 2), and both wrap any exception as `TransportError`.
  - `Client(transport=None, …)` defaults to `CurlTransport()`. Its behaviour doesn't change, so every existing `FakeTransport` test still passes untouched.

- [ ] **Step 1: write the failing tests** in `test_client.py`:
  - `test_curl_transport_uses_one_session_for_get_and_post`: a factory that counts calls. After `get`, `post`, `get`, the factory has been called once, and the fake session saw `["GET", "POST", "GET"]`.
  - `test_curl_transport_post_format`: the POST had `http_version == "v1"`, `data == "nonce=abc&n=7"`, Content-Type urlencoded, `Origin == "http://ufcstats.com"` and `Referer == URL`.
  - `test_curl_transport_reports_session_jar_cookies`: a reply with no cookies, but the fake session's `.cookies` holds `{"_fmc": "jar"}`, so the result's `cookies == {"_fmc": "jar"}`.
  - `test_curl_transport_wraps_exceptions`: the fake session raises on `get`/`post`, which becomes `TransportError` starting with `"GET "`/`"POST "`. A later `get` on the same transport works.
  - `test_client_defaults_to_curl_transport`: `isinstance(Client(cookie_file=tmp).transport, CurlTransport)`.
  - `test_stale_cookie_in_a_new_session_is_resolved_by_a_fresh_solve` (FakeTransport): a cached `_fmc` that's still within its 7 days, then a GET returns the challenge. The client POSTs a solution with no browser call, the next GET returns the page, and the new cookie is saved.
- [ ] **Step 2: run** `uv run pytest tests/ufcstats/test_client.py -v`. Expected: FAIL with `ImportError: CurlTransport` (the stale-cookie test may already pass; note it in the evidence).
- [ ] **Step 3: implement `CurlTransport`** as specified in Interfaces. Remove `ScraplingTransport` and `_to_response` (`_cookie_dict` stays for `stealthy_cookie`). Update the docstring: "One curl_cffi session per Client: ufcstats ties a challenge and its `_fmc` to the client that fetched it (2026-11-28)."
- [ ] **Step 4: write the live test** `tests/ufcstats/test_client_live.py::test_live_handshake_and_page`: run `Client(cookie_file=tmp_path/"c.json")` and `.get(".../statistics/events/upcoming")`, then assert `not is_challenge(text)`, `"b-statistics__table-events" in text` (the table `parsers.py:113` reads), and `client.requests <= 3`.
- [ ] **Step 5: run** `uv run pytest` (the whole suite, offline). Expected: everything passes, `-m live` deselected.
- [ ] **Step 6: user step.** The user runs `uv run pytest -m live tests/ufcstats/test_client_live.py -v` locally. Expected: PASS. Record the output in the evidence file.
- [ ] **Step 7: commit** RED, then GREEN: `fix: GREEN - one curl_cffi session for ufcstats (challenge tied to client)`.

### Task 3: the browser fallback

**Decided 2026-11-28: A.** The options were:
- **A (default, no image change):** `stealthy_cookie` checks for the browser before launching it. If it's missing, `Halt("browser fallback unavailable: no browser in this image")`.
- **B:** install Chromium in the image (`patchright install chromium` in the Dockerfile; +~150 MB; the user previously called browser changes not low-risk).
- **C:** remove the fallback and `StealthyFetcher`.

**Files (A):** `src/fightcard/ufcstats/client.py` (`stealthy_cookie`), `tests/ufcstats/test_client.py`

- [ ] **Step 1: failing test** `test_missing_browser_halts_with_a_plain_message`: monkeypatch `mod.StealthyFetcher.fetch` to raise patchright's `"Executable doesn't exist at …"` error. Then, with a client whose solves fail, `Halt` matches `"no browser in this image"` and `"Executable doesn't exist"` is not in the message.
- [ ] **Step 2: run.** Expected: FAIL (today's message embeds the banner).
- [ ] **Step 3: implement.** Catch that error in `stealthy_cookie` (match on `"Executable doesn't exist"`) and raise `Halt` with the message above.
- [ ] **Step 4: run** `uv run pytest`. Expected: PASS.
- [ ] **Step 5: commit** RED/GREEN.

### Task 4: evidence, docs, PR, deploy

**Files:** `docs/tdd/one-session.tdd.md` (new), `docs/SERVICE.md` (one line under "A run": the ufcstats client uses one HTTP session per run), and in `docs/tdd/scraper.tdd.md` a dated note under Step 0 pointing at the new file.

- [ ] **Step 1:** write the evidence file: diagnosis, journeys (prod scrape passes the 2026-11 check; operator sees a plain error when it can't), a RED/GREEN table with SHAs and pytest counts, the live run's output, and coverage (`uv run pytest --cov=fightcard.ufcstats`).
- [ ] **Step 2:** `uv run pytest` and `uv run ruff check` (if configured) are green. Commit `docs: …`.
- [ ] **Step 3:** push the branch `fix/ufcstats-one-session` and open a PR. CI green. Claude may merge it (allowed since 2026-11-08). The merge deploys staging.
- [ ] **Step 4: user step.** Tag prod `v0.6.1` (prod tags are admins only).
- [ ] **Step 5: user step, verify on the VPS:** `docker compose exec app fightcard-service run` shows `step=scrape status=ok` … `step=publish status=ok`. `curl -s https://ufc-data.xlobax.com/v1/index.json` has today's `generated_at`. The next site `refresh` closes issue #28.

### Task 5: fetch `https://www.ufcstats.com`; never let the challenge POST be redirected

Added 2026-11-28, after the user's live run of Task 2 Step 6 failed with `challenge POST returned 200 without _fmc` (twice) and then the browser halt.

**Finding** (`curl -sI`, by the user): `http://ufcstats.com/…` → 301 → `https://ufcstats.com:443/…` → 301 → `https://www.ufcstats.com:443/…`. The engine fetched `http://ufcstats.com` and posted the solution to `urljoin(url, "/__c")` = `http://ufcstats.com/__c`. curl followed the 301 and turned the POST into a GET, which returned 200 with no `_fmc`. A cookie passed per request for `ufcstats.com` isn't sent to `www.ufcstats.com` after the redirect either. By hand on the VPS with `https://www.ufcstats.com`: one session, GET, POST → 204 + `Set-Cookie: _fmc` (no Domain, Secure, Path=/), and the reload passed.

**Files:**
- Modify: `src/fightcard/ufcstats/stage.py` (`BASE_URL`, `fetch_url`, `page_url`, `_Run._get`, `_Run._forget`, `_store_live`)
- Modify: `src/fightcard/ufcstats/client.py` (`HttpResponse.url` and `.location`, `CurlTransport`, `Client._post_solution`, `Client.get`)
- Test: `tests/ufcstats/test_client.py`, `test_scrape_stage.py`, `test_scrape_history.py`, `test_scrape_live.py`, `test_client_live.py`, `tests/test_docs.py`
- Docs: `docs/SERVICE.md`, `docs/CONTRACT.md`, `docs/tdd/one-session.tdd.md`, `docs/tdd/scraper.tdd.md`

**Interfaces:**
- `stage.BASE_URL = "https://www.ufcstats.com"`: `UPCOMING_URL`, `COMPLETED_URL`, `event_url` and `fighter_url` are built on it. `stage.fetch_url(url)` puts any ufcstats URL on it (a listing's own links are `http://ufcstats.com/…`), and `_Run._get` fetches through it.
- **Persisted URLs stay as they are.** The history store's `pages` table is keyed by url, in `history ingest`'s form (`ingest.BASE_URL = "http://ufcstats.com"`, `ingest.LISTING_URL`, the cache's `_fetch_log.jsonl`). `stage.page_url(url)` gives that form, and the stage records pages under it. `ingest.py` is unchanged. data/ holds no ufcstats URL.
- `HttpResponse(status, text, cookies, url="", location="")`: `url` is the final URL after redirects, `location` the Location header of a redirect that wasn't followed. `CurlTransport` fills both.
- `Client` posts to `urljoin(resp.url or url, challenge.path)`, with that final URL as the referer.
- `CurlTransport.post` passes `allow_redirects=False`. A 3xx reply to the POST logs `challenge POST redirected to <Location>` and counts as no cookie.

- [x] **Step 1: failing tests.** `test_challenge_served_after_a_redirect_is_posted_to_the_final_url`, `test_redirected_challenge_post_is_no_cookie`, `test_curl_transport_get_reports_the_final_url`, `test_curl_transport_post_does_not_follow_redirects` (test_client.py); `test_everything_is_fetched_from_https_www` (test_scrape_stage.py, whose `BASE` becomes the fetched form); `test_pages_keep_their_http_keys_though_fetched_from_https_www` (test_scrape_history.py); the docs test.
- [x] **Step 2: run** `uv run pytest`. RED: 81 failed, 1171 passed, 1 skipped.
- [x] **Step 3: implement** as in Interfaces.
- [x] **Step 4: run** `uv run pytest`. GREEN: 1252 passed, 1 skipped.
- [ ] **Step 5: user step.** `uv run pytest -m live tests/ufcstats/test_client_live.py -v` (the test reads `stage.UPCOMING_URL` and `stage.COMPLETED_URL`). Still PENDING.

## Out of scope (follow-ups)

- After a failed daily run, retry at the next hourly slot instead of waiting 24 h.
- Put the engine's last failed stage in the site's stale-data issue (#28).
- Staging `/v1/` has been stuck at `generated_at 2026-10-28`; investigate separately.
