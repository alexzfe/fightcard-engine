"""Polite ufcstats HTTP client.

- One request at a time, at least `min_interval` seconds apart.
- 403/429/5xx: back off `backoff` seconds and retry; two in a row halts the run.
- Proof-of-work challenges are solved in Python (see pow.py). If that fails twice
  the `browser` callable (StealthyFetcher by default) obtains the `_fmc` cookie.
  Where no browser is installed (the service image), that fallback halts the run.
- `_fmc` is cached to `cookie_file` for 7 days so CI can reuse it across runs.
- One curl_cffi session per Client, so the cookies a redirect or the challenge POST sets
  stay with the requests that follow. A cached cookie that a new session is challenged
  on is simply re-solved in that session.
- The solution is POSTed to the challenge page's final URL (after redirects), and the POST
  itself is never redirected: curl turns a redirected POST into a GET, whose 200 carries no
  `_fmc` (2026-11-28: http://ufcstats.com answers 301 to https, then 301 to www).

Transport, clock, sleep and browser are injectable so tests stay offline.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode, urljoin, urlsplit

from curl_cffi.requests import Session as CurlSession
from scrapling.fetchers import StealthyFetcher

from fightcard.ufcstats.pow import is_challenge, parse_challenge, solve

log = logging.getLogger(__name__)

COOKIE_NAME = "_fmc"
COOKIE_TTL = 7 * 86400
MAX_SOLVES = 2
NO_BROWSER = "Executable doesn't exist"  # patchright/Playwright: the browser isn't installed


class Halt(Exception):
    """ufcstats is blocking us; stop the run without writing anything."""


class TransportError(Exception):
    """The request never produced an HTTP response (connection reset, curl error, ...)."""


class HttpError(Exception):
    def __init__(self, url: str, status: int):
        super().__init__(f"HTTP {status} on {url}")
        self.url = url
        self.status = status


@dataclass
class HttpResponse:
    status: int
    text: str
    cookies: dict[str, str] = field(default_factory=dict)
    url: str = ""  # the final URL, after redirects ("" when the transport doesn't say)
    location: str = ""  # the Location header of a redirect that wasn't followed


class Transport(Protocol):
    def get(self, url: str, cookies: dict[str, str]) -> HttpResponse: ...

    def post(
        self, url: str, data: dict[str, str], cookies: dict[str, str], referer: str
    ) -> HttpResponse: ...


def _cookie_dict(cookies) -> dict[str, str]:
    """Scrapling returns cookies as a dict, or as a sequence of {name, value} dicts."""
    if isinstance(cookies, dict):
        return {str(k): str(v) for k, v in cookies.items()}
    out = {}
    for c in cookies or ():
        if isinstance(c, dict) and "name" in c:
            out[c["name"]] = c.get("value", "")
    return out


def _jar_dict(cookies) -> dict[str, str]:
    """curl_cffi's Cookies or a dict.

    Cookies is read with get_dict: its mapping access can raise CookieConflict.
    """
    get_dict = getattr(cookies, "get_dict", None)
    return _cookie_dict(get_dict() if get_dict else dict(cookies or {}))


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


class CurlTransport:
    """Every GET and the challenge POST go through one curl_cffi session (impersonating Chrome).

    The session is created once, on the first request, and kept for the transport's lifetime,
    so a cookie set on a redirect or by the challenge POST is sent with what follows.

    GETs follow redirects and report the final URL. The POST does not (allow_redirects=False):
    curl would repeat it as a GET, and that GET's 200 looks like an answer. A 3xx comes back
    as it is, with its Location.

    The POST is HTTP/1.1 with an urlencoded body, a form content type and Origin/Referer:
    ufcstats rejects an HTTP/2 form POST (curl error 16) and a body without a form content
    type (400). Verified live 2026-10-25 and 2026-11-28: → 204 with _fmc.

    The cookies returned are the session jar's, overlaid with the reply's own Set-Cookie:
    the jar also holds a cookie set on a redirect or earlier in the session.
    Any exception below the HTTP layer is raised as TransportError; the session is kept.
    """

    def __init__(self, session_factory: Callable[[], object] | None = None):
        # CurlSession is looked up at call time, so tests can replace it on the module.
        self._session_factory = session_factory or (lambda: CurlSession(impersonate="chrome"))
        self._session = None

    def _get_session(self):
        if self._session is None:
            self._session = self._session_factory()
        return self._session

    def _response(self, session, resp) -> HttpResponse:
        cookies = {**_jar_dict(session.cookies), **_jar_dict(resp.cookies)}
        return HttpResponse(resp.status_code, resp.text, cookies, url=str(resp.url or ""),
                            location=str(resp.headers.get("Location") or ""))

    def get(self, url: str, cookies: dict[str, str]) -> HttpResponse:
        try:
            session = self._get_session()
            return self._response(session, session.get(url, cookies=cookies, timeout=30))
        except Exception as exc:
            raise TransportError(f"GET {url}: {exc}") from exc

    def post(
        self, url: str, data: dict[str, str], cookies: dict[str, str], referer: str
    ) -> HttpResponse:
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": _origin(referer),
            "Referer": referer,
        }
        try:
            session = self._get_session()
            resp = session.post(url, data=urlencode(data), headers=headers, cookies=cookies,
                                http_version="v1", allow_redirects=False, timeout=30)
            return self._response(session, resp)
        except Exception as exc:
            raise TransportError(f"POST {url}: {exc}") from exc


def stealthy_cookie(url: str) -> str | None:
    """Fallback: let a real (patchright) browser pass the challenge and return `_fmc`.

    With no browser installed it halts with a plain message, not Playwright's install banner.
    """
    try:
        page = StealthyFetcher.fetch(url, headless=True, network_idle=True, wait=3000)
    except Exception as exc:
        if NO_BROWSER in str(exc):
            raise Halt("browser fallback unavailable: no browser in this image") from exc
        raise
    return _cookie_dict(page.cookies).get(COOKIE_NAME)


def default_cookie_file() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache) / "fightcard" / "ufcstats_cookie.json"


class Client:
    def __init__(
        self,
        transport: Transport | None = None,
        cookie_file: Path | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        browser: Callable[[str], str | None] = stealthy_cookie,
        min_interval: float = 3.0,
        backoff: float = 120.0,
    ):
        self.transport = transport or CurlTransport()
        self.cookie_file = cookie_file or default_cookie_file()
        self.clock = clock
        self.sleep = sleep
        self.browser = browser
        self.min_interval = min_interval
        self.backoff = backoff
        self.requests = 0
        self._last_request: float | None = None
        self._bad_streak = 0
        self._cookie = self._load_cookie()

    # -- cookie cache ------------------------------------------------------

    def _load_cookie(self) -> str | None:
        try:
            saved = json.loads(self.cookie_file.read_text())
            if self.clock() - float(saved["obtained_at"]) <= COOKIE_TTL:
                return str(saved["value"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _store_cookie(self, value: str) -> None:
        self._cookie = value
        self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
        self.cookie_file.write_text(json.dumps({"value": value, "obtained_at": self.clock()}))

    def _cookies(self) -> dict[str, str]:
        return {COOKIE_NAME: self._cookie} if self._cookie else {}

    # -- requests ----------------------------------------------------------

    def _wait(self) -> None:
        if self._last_request is not None:
            remaining = self.min_interval - (self.clock() - self._last_request)
            if remaining > 0:
                self.sleep(remaining)
        self._last_request = self.clock()

    def _send(
        self, send: Callable[[], HttpResponse], url: str, retry_transport_errors: bool = True
    ) -> HttpResponse:
        while True:
            self._wait()
            self.requests += 1
            try:
                resp = send()
            except TransportError as exc:
                if not retry_transport_errors:
                    raise
                problem = str(exc)
            else:
                if not (resp.status in (403, 429) or resp.status >= 500):
                    self._bad_streak = 0
                    return resp
                problem = f"HTTP {resp.status}"
            self._bad_streak += 1
            if self._bad_streak >= 2:
                raise Halt(f"{problem}; second failure in a row ({url})")
            log.warning("%s on %s; backing off %ss", problem, url, self.backoff)
            self.sleep(self.backoff)

    def _get(self, url: str) -> HttpResponse:
        return self._send(lambda: self.transport.get(url, self._cookies()), url)

    def _post_solution(self, url: str, html: str) -> bool:
        """`url` is where the challenge page was served: the final URL, after redirects."""
        challenge = parse_challenge(html)
        n = solve(challenge)
        post_url = urljoin(url, challenge.path)
        data = {"nonce": challenge.nonce, "n": str(n)}
        resp = self._send(
            lambda: self.transport.post(post_url, data, self._cookies(), referer=url),
            post_url,
            retry_transport_errors=False,
        )
        if 300 <= resp.status < 400:  # not followed: the solution reached nobody
            log.warning("challenge POST redirected to %s", resp.location)
            return False
        cookie = resp.cookies.get(COOKIE_NAME)
        # The transport reports its session jar too, so a rejected POST can echo the cookie
        # we sent: only a different one is a new cookie.
        if 200 <= resp.status < 300 and cookie and cookie != self._cookie:
            self._store_cookie(cookie)
            return True
        log.warning("challenge POST returned %s without %s", resp.status, COOKIE_NAME)
        return False

    def get(self, url: str) -> str:
        resp = self._get(url)
        for _ in range(MAX_SOLVES):
            if not is_challenge(resp.text):
                break
            try:
                self._post_solution(resp.url or url, resp.text)
            except (ValueError, RuntimeError, TransportError) as exc:
                log.warning("cannot solve challenge: %s", exc)
                break
            resp = self._get(url)

        if is_challenge(resp.text):
            log.warning("python solver failed; falling back to browser for %s", COOKIE_NAME)
            try:
                cookie = self.browser(url)
            except Halt:
                raise
            except Exception as exc:
                raise Halt(f"browser fallback failed: {exc}") from exc
            if not cookie:
                raise Halt("browser could not obtain the challenge cookie")
            self._store_cookie(cookie)
            resp = self._get(url)
            if is_challenge(resp.text):
                raise Halt(f"challenge persists after browser cookie ({url})")

        if resp.status != 200:
            raise HttpError(url, resp.status)
        return resp.text
