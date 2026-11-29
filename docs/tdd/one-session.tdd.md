# TDD evidence: ufcstats one-session handshake

**Source plan:** `docs/superpowers/plans/2026-11-28-ufcstats-one-session.md` (its Diagnosis section is the spec).
**Branch:** `fix/ufcstats-one-session`, from `7f18a72` (the plan and the fixture `challenge_target.html`).
**Date:** 2026-11-28.

## Diagnosis

- Since about 2026-11-20 ufcstats serves a reworked challenge page (`target="00"` in place of
  `new Array(2+1).join('0')`; fixture `tests/fixtures/ufcstats/challenge_target.html`, fetched 2026-11-28), and it
  accepts a solution only from the client that fetched the challenge.
- Prod logs for 2026-11-27, 2026-11-28 and a manual run: `challenge POST returned 200 without _fmc` (twice), then
  `browser fallback failed: … Executable doesn't exist …/chromium-1248/chrome`, then scrape exit 1. `/v1/` stopped
  updating (site issue #28).
- By hand on the VPS, one curl_cffi session doing GET, POST `/__c`, GET got 204 + `Set-Cookie: _fmc`
  (Max-Age 604800), and the reload passed.
- A `_fmc` earned in a curl_cffi session and then sent by scrapling's `Fetcher` still got the challenge page, so the
  cookie is tied to the client too. The old `ScraplingTransport` used `Fetcher` for GETs and a new curl_cffi session
  for each POST: three clients for one handshake.
- The 2026-11-21 fight night had no 403/429 and no backoffs: a global change at ufcstats, not throttling.

## Correction 2026-11-28

The diagnosis above is wrong about the cause. After Tasks 1-4 the user's live run
(`uv run pytest -m live tests/ufcstats/test_client_live.py`) still failed: `challenge POST returned 200 without _fmc`
twice, then the browser halt.

- **The cause was a redirect, not client binding.** `curl -sI` (the user's): `http://ufcstats.com/…` answers 301 to
  `https://ufcstats.com:443/…`, which answers 301 to `https://www.ufcstats.com:443/…`. This redirect is new. The engine
  fetched `http://ufcstats.com` and posted the solution to `urljoin(url, "/__c")` = `http://ufcstats.com/__c`. curl
  followed the 301 and turned the POST into a GET, which returned 200 with no `_fmc`.
- A cookie passed per request for `ufcstats.com` isn't sent on to `www.ufcstats.com` after the redirect. That, not a
  tie to the client, is the likelier reason the `_fmc` from the hand-run didn't pass through scrapling's `Fetcher`.
- The hand-run that worked used `https://www.ufcstats.com` directly: one session, GET, POST gave 204 +
  `Set-Cookie: _fmc` (no Domain, Secure, Path=/), and the reload passed.
- **The one-session transport stays.** One session keeps its cookies across redirects and between the POST and the
  reload, which per-request cookies don't.
- **The fix (Task 5):** the scrape fetches `https://www.ufcstats.com`; the client posts the solution to the final URL
  of the challenge response and never follows a redirect of the POST (a 3xx logs `challenge POST redirected to
  <Location>` and is no cookie).
- **The live run PASSED at `660ea84`** (below), run by the user on 2026-11-28.

### Persisted URLs

Checked before changing the base:

- **The history store's `pages` table is keyed by url** (`history/store.py`, `url TEXT PRIMARY KEY`), in the form
  `http://ufcstats.com/…`: `history ingest` writes it from `ingest.BASE_URL`/`LISTING_URL` or the cache's
  `_fetch_log.jsonl` (the fixture's 10 lines have it), and the scrape wrote the URL it fetched. A new form would add
  a second row for every page refetched. So the key stays: `ingest.py` is unchanged, and the stage fetches
  `fetch_url(url)` and records `page_url(url)`.
- `ingest.page_path` compares with `LISTING_URL`; it gets the stored form.
- **data/ holds no ufcstats URL** (`models.py` has no url field), and `_Pages.read` has no cache keyed by URL.
- The listings' own links (`EventStub.url`) are `http://ufcstats.com/event-details/…` in every fixture; the stage
  fetches them from `https://www` too.
- `scripts/stale_issue.py` builds `http://ufcstats.com/fighter-details/…` links for people to click. Left alone.

## User journeys

1. As the prod scrape, I want to pass ufcstats' 2026-11 proof-of-work check, so `/v1/` publishes again before UFC
   Fight Night Adesanya vs. Magomedov (2026-12-05).
2. As the operator, when the scrape can't pass the check, I want one plain line in the log saying why, not
   Playwright's install banner.

## Task report

Every count below was re-run for this file, each commit in its own `git archive` export (this repo's venv,
`PYTHONPATH` set to the export's `src`). All of them match the commit messages. `uv run pytest` is the offline
suite (`-m live`, `docker` and `seed` deselected). The base, `7f18a72`: 1229 passed, 1 skipped.

| Task | RED | GREEN | RED command | RED evidence | GREEN evidence (`uv run pytest`) |
|---|---|---|---|---|---|
| 1: `pow.parse_challenge` reads `target="<zeros>"` | `fdac4ad` | `43bb3ff` | `uv run pytest tests/ufcstats/test_pow.py` | 1 failed, 9 passed: `test_parse_target_literal_difficulty` (`target="000"` fell back to the default 2). Full suite: 1 failed, 1231 passed, 1 skipped | 1232 passed, 1 skipped |
| 2: `CurlTransport`, one curl_cffi session per `Client` | `f55783b` | `ab62d33` | `uv run pytest tests/ufcstats/test_client.py` | 10 failed, 29 passed: the 9 `test_curl_transport_*` cases and `test_client_defaults_to_curl_transport` (no `CurlTransport` yet). Full suite: 10 failed, 1230 passed, 1 skipped | 1240 passed, 1 skipped |
| 2, review fix: a POST that returns only the `_fmc` it was sent is no new cookie | `bc24cc1` | `c7a785c` | `uv run pytest tests/ufcstats/test_client.py` | 1 failed, 39 passed: `test_post_returning_the_same_cookie_counts_as_no_new_cookie`. Full suite: 1 failed, 1240 passed, 1 skipped | 1241 passed, 1 skipped |
| 3 (option A): the browser fallback halts plainly when the image has no browser | `0ccd141` | `f19e5c1` | `uv run pytest tests/ufcstats/test_client.py` | 1 failed, 41 passed: `test_missing_browser_halts_with_a_plain_message` (the Halt was `browser fallback failed: …` with the banner). Full suite: 1 failed, 1242 passed, 1 skipped | 1243 passed, 1 skipped |
| 4: docs (SERVICE.md "A run", scraper.tdd.md Step 0, this file) | `6cd448c` | `aba5044` | `uv run pytest tests/test_docs.py` | 2 failed, 191 passed | 1245 passed, 1 skipped |
| 5: fetch `https://www.ufcstats.com`; the challenge POST goes to the final URL and is never redirected | `0787818` | `660ea84` | `uv run pytest` | 81 failed, 1171 passed, 1 skipped: 4 in test_client.py (the new tests), 76 in test_scrape_stage/history/live (their `BASE` is now the fetched form, so the stage's `http://ufcstats.com` requests 404 in the fake; 2 of them new), 1 in test_docs.py | 1252 passed, 1 skipped |

Tests that passed at RED, as planned (they guard behaviour the `Client` already had):

- `test_stale_cookie_in_a_new_session_is_resolved_by_a_fresh_solve` passed at `f55783b`: `Client` already re-solved
  when a cached cookie got the challenge. It is Review Focus 1's guard, and the fix that makes it true in prod is the
  transport's (the re-solve now happens in the session that fetched the challenge).
- `test_other_browser_errors_keep_their_message` passed at `0ccd141`: only the missing-browser error changes.
- `test_old_array_join_form_still_parses` and `test_target_page_is_a_challenge` passed at `fdac4ad`.

## Live run (Task 2 Step 6)

| Command | Run by | Result |
|---|---|---|
| `uv run pytest -m live tests/ufcstats/test_client_live.py -v` at `e0ea687` (Tasks 1-4) | the user | FAILED: `challenge POST returned 200 without _fmc` twice, then the browser halt (see the Correction) |
| the same, at `660ea84` (with Task 5) | the user (Claude makes no ufcstats requests) | PASSED: `tests/ufcstats/test_client_live.py::test_live_handshake_and_page PASSED`, `1 passed in 9.61s` |

`test_live_handshake_and_page` expects, with one `Client`: the upcoming page (`stage.UPCOMING_URL`) and then the completed events listing
(`stage.COMPLETED_URL`), neither a challenge page, `b-statistics__table-events` in both, at most 4 requests (GET,
challenge POST, GET, then the listing).

## Test specification

| # | What is guaranteed | Test | Type | Result |
|---|---|---|---|---|
| 1 | The 2026-11 page parses to `Challenge("ca3ea124529c7eb2", 2, "/__c")`; `target="000"` is difficulty 3 (Review Focus 4) | `test_pow.py::test_parse_target_literal_difficulty` | unit | PASS |
| 2 | The old `new Array(N+1).join('0')` form still parses (2, and 3 for `Array(3+1)`) | `test_pow.py::test_old_array_join_form_still_parses` | unit | PASS |
| 3 | The 2026-11 page is detected as a challenge | `test_pow.py::test_target_page_is_a_challenge` | unit | PASS |
| 4 | The session is made once, lazily, with `impersonate="chrome"`; GET, POST, GET all go through it | `test_client.py::test_curl_transport_uses_one_session_for_get_and_post`, `test_curl_transport_default_session_impersonates_chrome`, `test_curl_transport_get` | unit (fake session) | PASS |
| 5 | The challenge POST is `http_version="v1"`, urlencoded body, `Content-Type`, `Origin`, `Referer` | `test_curl_transport_post_format` | unit | PASS |
| 6 | A reply with no cookies reports the session jar's (a dict or curl_cffi `Cookies`); the reply's own cookie wins (Review Focus 2) | `test_curl_transport_reports_session_jar_cookies[dict]` and `[curl_cffi Cookies]`, `test_curl_transport_reply_cookie_wins_over_the_jar` | unit | PASS |
| 7 | Any exception, the session factory's too, is a `TransportError` starting `GET `/`POST `; the same session serves the next request (Review Focus 3) | `test_curl_transport_wraps_exceptions`, `test_curl_transport_wraps_a_failing_session_factory` | unit | PASS |
| 8 | `Client` defaults to `CurlTransport` | `test_client_defaults_to_curl_transport` | unit | PASS |
| 9 | A cached `_fmc` within its 7 days that a new session is challenged on is re-solved, with no browser call, and the new cookie saved (Review Focus 1) | `test_stale_cookie_in_a_new_session_is_resolved_by_a_fresh_solve` | unit (FakeTransport) | PASS |
| 10 | A 2xx POST whose reply carries only the `_fmc` that was sent is no new cookie: the file and its `obtained_at` stay, `challenge POST returned 200 without _fmc` is logged, the client goes on to the browser fallback | `test_post_returning_the_same_cookie_counts_as_no_new_cookie` | unit | PASS |
| 11 | With no browser installed the run halts with exactly `browser fallback unavailable: no browser in this image`, no banner, no cookie file (Review Focus 5) | `test_missing_browser_halts_with_a_plain_message` | unit | PASS |
| 12 | Any other browser error still halts as `browser fallback failed: …` | `test_other_browser_errors_keep_their_message` | unit | PASS |
| 13 | The real handshake: one `Client`, the upcoming page and then the completed events listing, at most 4 requests | `test_client_live.py::test_live_handshake_and_page` | live (`-m live`) | PASS (user, `660ea84`) |
| 15 | Everything the stage requests is on `https://www.ufcstats.com`, a listing's `http://ufcstats.com` links too | `test_scrape_stage.py::test_everything_is_fetched_from_https_www` | unit (FakeClient) | PASS |
| 16 | The store's `pages` rows keep their `http://ufcstats.com/…` keys; the store is still what `history ingest` makes of the same pages | `test_scrape_history.py::test_pages_keep_their_http_keys_though_fetched_from_https_www`, `test_the_store_is_what_history_ingest_makes_of_the_same_pages`, `test_scrape_live.py::test_results_go_into_the_history_store_too` | unit | PASS |
| 17 | A challenge served after a redirect is posted to the final URL's host (`https://www.ufcstats.com/__c`), with the final URL as referer | `test_client.py::test_challenge_served_after_a_redirect_is_posted_to_the_final_url` | unit (FakeTransport) | PASS |
| 18 | `CurlTransport.get` reports `resp.url`; `CurlTransport.post` passes `allow_redirects=False` and reports Location | `test_curl_transport_get_reports_the_final_url`, `test_curl_transport_post_does_not_follow_redirects` | unit (fake session) | PASS |
| 19 | A 301 reply to the POST is no cookie (even with an `_fmc` in the jar), writes no cookie file and logs `challenge POST redirected to <Location>` | `test_redirected_challenge_post_is_no_cookie` | unit | PASS |
| 20 | SERVICE.md, CONTRACT.md, the plan and this file say all that | `test_docs.py::test_docs_say_the_scrape_fetches_https_www_and_correct_the_one_session_diagnosis` | doc | PASS |
| 14 | SERVICE.md says one HTTP session per run and names the plain halt; scraper.tdd.md Step 0 points here | `test_docs.py::test_service_doc_says_the_ufcstats_client_uses_one_http_session_per_run`, `test_scraper_evidence_points_at_the_one_session_evidence` | doc | PASS |

Removed with `ScraplingTransport`: `test_scrapling_transport_get`,
`test_challenge_post_is_http1_form_with_origin_and_referer` and `test_transport_wraps_curl_errors` (rows 4, 5 and 7
replace them). Every `FakeTransport` test of `Client` is unchanged.

## Coverage

`uv run pytest --cov=fightcard.ufcstats` at `f19e5c1` plus the docs:

```
src/fightcard/ufcstats/__init__.py       0      0   100%
src/fightcard/ufcstats/client.py       175      0   100%
src/fightcard/ufcstats/parsers.py      138      3    98%
src/fightcard/ufcstats/pow.py           34      0   100%
src/fightcard/ufcstats/stage.py        348      3    99%
TOTAL                                  695      6    99%
```

After Task 5: `client.py` 180 statements, 0 missed (100%); `stage.py` 357, 3 missed (99%, the same 3); total 709, 6
missed (99%).

The two changed modules, `client.py` and `pow.py`, are at 100%. The 6 missed lines are in `parsers.py` and
`stage.py`, which this branch doesn't touch. The repo has no ruff configuration, so there is no lint step.

## Reviews

| Task | Verdict | Findings |
|---|---|---|
| 1 | APPROVE | |
| 2 | APPROVE | Fixed in `bc24cc1`/`c7a785c`: `CurlTransport` reports the session jar, so a rejected 2xx echoed the cookie that was sent and `_post_solution` took it for a new one. Finding 2: open, below |
| 2 review fixes | APPROVE | |
| 3 (option A) | APPROVE | |
| 4 | APPROVE | The live run is pending (above). Nits, fixed in the commit after `aba5044`: the live test read one page, and row 6 named a test id that doesn't exist (`[2]`) |
| 5 | APPROVE | nits: no offline test against the real curl_cffi (the reviewer checked it by hand against a local server that 301s twice across hosts); `resp.url` may carry an explicit `:443` into Origin if a caller ever enters through the redirect (the stage doesn't); this row |
| Whole branch (Tasks 1-4) | APPROVE, conditional on the live run, which then failed (Correction) | The `challenge POST returned … without _fmc` warning keeps its wording, to match the prod logs. curl_cffi should be declared directly (follow-up, below). The live test now covers a second page on the same session |

## Decisions

- **Task 3, option A** (decided by the user 2026-11-28): no image change. Installing Chromium (B, about +150 MB) and
  removing the fallback (C) were the alternatives. The fallback still works where a browser is installed (a dev
  machine).
- **The jar is overlaid with the reply's cookies**, the reply winning, so an `_fmc` set on a redirect or earlier in
  the session is seen. The cost was the echo that the review fix handles in `_post_solution`.
- **The session is kept after an exception.** A connection reset is retried once on the same session, as before.
- No new dependency: curl_cffi already came with scrapling.

## Known gaps and follow-ups

- **The reload after a solved challenge goes to the URL that was asked for**, not the final one. With the stage on
  `https://www.ufcstats.com` there is no redirect in between; a caller that still passes `http://ufcstats.com/…` has
  its POST right but relies on the session jar for the cookie on the reload.

- **The live run is pending** (above), and so is the VPS check after the prod tag (`step=scrape status=ok` …
  `step=publish status=ok`, today's `generated_at`, site issue #28 closed by the next `refresh`). Until then the
  fix is verified only against fakes and the hand-run handshake in the diagnosis.
- **`Client._get` could adopt a new `_fmc` from a GET reply** (Task 2 review, finding 2). Today only the POST's
  reply is read for a new cookie; one that ufcstats set on a GET stays in the session jar (so the run works) but
  isn't written to the cookie file.
- **Declare `curl_cffi>=0.16` directly in `pyproject.toml`.** `client.py` imports it, and today it comes only
  through scrapling.
- **Retry after a failed daily run** at the next hourly slot, instead of waiting 24 h.
- **The engine's last failed stage** in the site's stale-data issue (#28).
- **Staging `/v1/`** has been stuck at `generated_at` 2026-10-28; investigate separately.
