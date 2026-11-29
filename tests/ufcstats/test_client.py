import json

import pytest
from fightcard.ufcstats.client import Client, Halt, HttpError, HttpResponse, TransportError

URL = "http://ufcstats.com/statistics/events/upcoming"
WWW_URL = "https://www.ufcstats.com/statistics/events/upcoming"  # where URL ends up: 301 to https, 301 to www
DAY = 86400


class FakeClock:
    def __init__(self, start: float = 1_000_000.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeTransport:
    """Replays scripted responses and records every request."""

    def __init__(self, clock: FakeClock, responses: list[HttpResponse]):
        self.clock = clock
        self.responses = list(responses)
        self.calls: list[dict] = []

    def _next(self, **call) -> HttpResponse:
        call["at"] = self.clock()
        self.calls.append(call)
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def get(self, url, cookies):
        return self._next(method="GET", url=url, cookies=dict(cookies))

    def post(self, url, data, cookies, referer):
        return self._next(
            method="POST", url=url, data=dict(data), cookies=dict(cookies), referer=referer
        )


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def cookie_file(tmp_path):
    return tmp_path / "cache" / "fmc.json"


def no_browser(url):
    pytest.fail("browser fallback not expected")


def make_client(clock, cookie_file, responses, browser=no_browser):
    transport = FakeTransport(clock, responses)
    client = Client(
        transport=transport,
        cookie_file=cookie_file,
        clock=clock,
        sleep=clock.sleep,
        browser=browser,
    )
    return client, transport


def ok(text="<html>ok</html>", cookies=None):
    return HttpResponse(status=200, text=text, cookies=cookies or {})


def test_plain_page_is_returned_with_one_request(clock, cookie_file):
    client, transport = make_client(clock, cookie_file, [ok("hello")])
    assert client.get(URL) == "hello"
    assert [c["method"] for c in transport.calls] == ["GET"]


def test_valid_cached_cookie_is_sent(clock, cookie_file):
    cookie_file.parent.mkdir(parents=True)
    cookie_file.write_text(json.dumps({"value": "abc", "obtained_at": clock() - 6 * DAY}))
    client, transport = make_client(clock, cookie_file, [ok()])
    client.get(URL)
    assert transport.calls[0]["cookies"] == {"_fmc": "abc"}


def test_cookie_older_than_seven_days_is_ignored(clock, cookie_file):
    cookie_file.parent.mkdir(parents=True)
    cookie_file.write_text(json.dumps({"value": "abc", "obtained_at": clock() - 7 * DAY - 1}))
    client, transport = make_client(clock, cookie_file, [ok()])
    client.get(URL)
    assert transport.calls[0]["cookies"] == {}


def test_corrupt_cookie_file_is_ignored(clock, cookie_file):
    cookie_file.parent.mkdir(parents=True)
    cookie_file.write_text("not json")
    client, transport = make_client(clock, cookie_file, [ok()])
    client.get(URL)
    assert transport.calls[0]["cookies"] == {}


def test_challenge_is_solved_posted_and_cookie_cached(clock, cookie_file, fixture_html):
    challenge = fixture_html("challenge.html")
    client, transport = make_client(
        clock, cookie_file, [HttpResponse(200, challenge), ok("", {"_fmc": "fresh"}), ok("real")]
    )

    assert client.get(URL) == "real"

    _, post, get2 = transport.calls
    assert post["method"] == "POST"
    assert post["url"] == "http://ufcstats.com/__c"
    assert post["data"]["nonce"] == "efecdc18178fd36b"
    assert post["referer"] == URL
    assert int(post["data"]["n"]) >= 0
    assert get2["cookies"] == {"_fmc": "fresh"}
    saved = json.loads(cookie_file.read_text())
    assert saved["value"] == "fresh"
    assert saved["obtained_at"] == post["at"]


def test_cached_cookie_is_reused_by_a_new_client(clock, cookie_file, fixture_html):
    challenge = fixture_html("challenge.html")
    first, _ = make_client(
        clock, cookie_file, [HttpResponse(200, challenge), ok("", {"_fmc": "fresh"}), ok()]
    )
    first.get(URL)
    second, transport = make_client(clock, cookie_file, [ok()])
    second.get(URL)
    assert transport.calls[0]["cookies"] == {"_fmc": "fresh"}


def test_requests_are_spaced_at_least_three_seconds(clock, cookie_file, fixture_html):
    challenge = fixture_html("challenge.html")
    client, transport = make_client(
        clock, cookie_file, [HttpResponse(200, challenge), ok("", {"_fmc": "x"}), ok(), ok()]
    )
    client.get(URL)
    client.get(URL)
    times = [c["at"] for c in transport.calls]
    assert all(b - a >= 3.0 for a, b in zip(times, times[1:]))


def test_first_request_does_not_wait(clock, cookie_file):
    client, _ = make_client(clock, cookie_file, [ok()])
    client.get(URL)
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_backs_off_120s_then_retries(clock, cookie_file, status):
    client, transport = make_client(clock, cookie_file, [HttpResponse(status, ""), ok("after")])
    assert client.get(URL) == "after"
    assert 120 in clock.sleeps
    assert transport.calls[1]["at"] - transport.calls[0]["at"] >= 120


def test_halts_after_two_bad_statuses_in_a_row(clock, cookie_file):
    client, _ = make_client(clock, cookie_file, [HttpResponse(429, ""), HttpResponse(503, "")])
    with pytest.raises(Halt):
        client.get(URL)


def test_bad_status_counter_resets_after_success(clock, cookie_file):
    client, _ = make_client(
        clock, cookie_file, [HttpResponse(429, ""), ok(), HttpResponse(429, ""), ok("second")]
    )
    client.get(URL)
    assert client.get(URL) == "second"


def test_other_http_errors_raise_without_retry(clock, cookie_file):
    client, transport = make_client(clock, cookie_file, [HttpResponse(404, "nope")])
    with pytest.raises(HttpError) as err:
        client.get(URL)
    assert err.value.status == 404
    assert len(transport.calls) == 1


def test_falls_back_to_browser_after_two_failed_solves(clock, cookie_file, fixture_html):
    challenge = HttpResponse(200, fixture_html("challenge.html"))
    browser_calls = []

    def browser(url):
        browser_calls.append(url)
        return "from-browser"

    client, transport = make_client(
        clock,
        cookie_file,
        [challenge, ok("", {"_fmc": "a"}), challenge, ok("", {}), challenge, ok("real")],
        browser=browser,
    )
    assert client.get(URL) == "real"
    assert browser_calls == [URL]
    assert transport.calls[-1]["cookies"] == {"_fmc": "from-browser"}
    assert json.loads(cookie_file.read_text())["value"] == "from-browser"


def test_halts_when_browser_cannot_get_cookie(clock, cookie_file, fixture_html):
    challenge = HttpResponse(200, fixture_html("challenge.html"))
    client, _ = make_client(
        clock, cookie_file, [challenge, ok(), challenge, ok(), challenge], browser=lambda url: None
    )
    with pytest.raises(Halt):
        client.get(URL)


def test_halts_when_challenge_persists_after_browser_cookie(clock, cookie_file, fixture_html):
    challenge = HttpResponse(200, fixture_html("challenge.html"))
    client, _ = make_client(
        clock,
        cookie_file,
        [challenge, ok(), challenge, ok(), challenge, challenge],
        browser=lambda url: "b",
    )
    with pytest.raises(Halt):
        client.get(URL)


def test_unparseable_challenge_goes_straight_to_browser(clock, cookie_file):
    weird = HttpResponse(200, '<p>Checking your browser…</p><script>"/__c"</script>')
    client, transport = make_client(clock, cookie_file, [weird, ok("real")], browser=lambda url: "b")
    assert client.get(URL) == "real"
    assert [c["method"] for c in transport.calls] == ["GET", "GET"]


def test_request_count_is_tracked(clock, cookie_file):
    client, _ = make_client(clock, cookie_file, [ok(), ok()])
    client.get(URL)
    client.get(URL)
    assert client.requests == 2


# --- default adapters (curl_cffi, scrapling), with the libraries themselves faked ---

class FakeScraplingResponse:
    def __init__(self, status=200, html="<html/>", cookies=None):
        self.status = status
        self.html_content = html
        self.cookies = cookies if cookies is not None else {}


class FakeCurlResponse:
    def __init__(self, status_code=200, text="page", cookies=None, url="", headers=None):
        self.status_code = status_code
        self.text = text
        self.cookies = cookies if cookies is not None else {}
        self.url = url
        self.headers = headers or {}


class FakeCurlSession:
    """Stands in for curl_cffi's Session: records each request, keeps a cookie jar."""

    def __init__(self, **kw):
        self.init = kw
        self.calls: list[tuple[str, str, dict]] = []
        self.cookies = {}
        self.replies: list = []

    def _next(self, method, url, kw):
        self.calls.append((method, url, kw))
        nxt = self.replies.pop(0) if self.replies else FakeCurlResponse()
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def get(self, url, **kw):
        return self._next("GET", url, kw)

    def post(self, url, **kw):
        return self._next("POST", url, kw)


POST_URL = "http://ufcstats.com/__c"


def test_curl_transport_uses_one_session_for_get_and_post():
    from fightcard.ufcstats import client as mod

    sessions = []

    def factory():
        sessions.append(FakeCurlSession())
        return sessions[-1]

    transport = mod.CurlTransport(session_factory=factory)
    assert sessions == []  # created lazily, on the first request
    transport.get(URL, {})
    transport.post(POST_URL, {"nonce": "abc", "n": "7"}, {}, referer=URL)
    transport.get(URL, {"_fmc": "x"})

    assert len(sessions) == 1
    assert [method for method, _, _ in sessions[0].calls] == ["GET", "POST", "GET"]


def test_curl_transport_default_session_impersonates_chrome(monkeypatch):
    from fightcard.ufcstats import client as mod

    made = []

    def session(**kw):
        made.append(FakeCurlSession(**kw))
        return made[-1]

    monkeypatch.setattr(mod, "CurlSession", session)
    transport = mod.CurlTransport()
    transport.get(URL, {})
    transport.get(URL, {})
    assert [s.init for s in made] == [{"impersonate": "chrome"}]


def test_curl_transport_get():
    from fightcard.ufcstats import client as mod

    session = FakeCurlSession()
    session.replies = [FakeCurlResponse(200, "page", {"_fmc": "v"})]
    resp = mod.CurlTransport(session_factory=lambda: session).get(URL, {"_fmc": "x"})

    assert resp == HttpResponse(200, "page", {"_fmc": "v"})
    assert session.calls == [("GET", URL, {"cookies": {"_fmc": "x"}, "timeout": 30})]


def test_curl_transport_post_format():
    from fightcard.ufcstats import client as mod

    session = FakeCurlSession()
    session.replies = [FakeCurlResponse(204, "", {"_fmc": "posted"})]
    transport = mod.CurlTransport(session_factory=lambda: session)
    resp = transport.post(POST_URL, {"nonce": "abc", "n": "7"}, {"_fmc": "old"}, referer=URL)

    assert resp == HttpResponse(204, "", {"_fmc": "posted"})
    ((method, url, kw),) = session.calls
    assert (method, url) == ("POST", POST_URL)
    assert kw["http_version"] == "v1"
    assert kw["data"] == "nonce=abc&n=7"
    assert kw["headers"] == {
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "http://ufcstats.com",
        "Referer": URL,
    }
    assert kw["cookies"] == {"_fmc": "old"}
    assert kw["timeout"] == 30

    transport.post(POST_URL, {"nonce": "a+b/c", "n": "17"}, {}, referer=URL)
    assert session.calls[-1][2]["data"] == "nonce=a%2Bb%2Fc&n=17"


def test_curl_transport_get_reports_the_final_url():
    from fightcard.ufcstats import client as mod

    session = FakeCurlSession()
    session.replies = [FakeCurlResponse(200, "page", url=WWW_URL)]  # curl followed the redirects
    resp = mod.CurlTransport(session_factory=lambda: session).get(URL, {})

    assert resp.url == WWW_URL
    assert resp == HttpResponse(200, "page", {}, url=WWW_URL)


def test_curl_transport_post_does_not_follow_redirects():
    """curl turns a redirected POST into a GET, and that GET's 200 looks like an answer."""
    from fightcard.ufcstats import client as mod

    session = FakeCurlSession()
    session.replies = [FakeCurlResponse(301, "", url=POST_URL, headers={"Location": "https://ufcstats.com:443/__c"})]
    transport = mod.CurlTransport(session_factory=lambda: session)
    resp = transport.post(POST_URL, {"nonce": "abc", "n": "7"}, {}, referer=URL)

    assert session.calls[0][2]["allow_redirects"] is False
    assert (resp.status, resp.location) == (301, "https://ufcstats.com:443/__c")
    assert transport.get(URL, {}).location == ""  # no Location header
    assert "allow_redirects" not in session.calls[1][2]  # GETs still follow redirects


def _real_jar(cookies):
    from curl_cffi.requests import Cookies

    return Cookies(cookies)


@pytest.mark.parametrize("jar", [dict, _real_jar], ids=["dict", "curl_cffi Cookies"])
def test_curl_transport_reports_session_jar_cookies(jar):
    from fightcard.ufcstats import client as mod

    session = FakeCurlSession()
    session.cookies = jar({"_fmc": "jar"})
    session.replies = [FakeCurlResponse(200, "", jar({})), FakeCurlResponse(200, "page", jar({}))]
    transport = mod.CurlTransport(session_factory=lambda: session)

    # the reply set no cookie itself (the server set it on a redirect, or earlier in the session)
    assert transport.post(POST_URL, {"nonce": "a", "n": "1"}, {}, referer=URL).cookies == {"_fmc": "jar"}
    assert transport.get(URL, {}).cookies == {"_fmc": "jar"}


def test_curl_transport_reply_cookie_wins_over_the_jar():
    from fightcard.ufcstats import client as mod

    session = FakeCurlSession()
    session.cookies = {"_fmc": "jar", "other": "kept"}
    session.replies = [FakeCurlResponse(204, "", {"_fmc": "reply"})]
    transport = mod.CurlTransport(session_factory=lambda: session)

    resp = transport.post(POST_URL, {"nonce": "a", "n": "1"}, {}, referer=URL)
    assert resp.cookies == {"_fmc": "reply", "other": "kept"}


def test_curl_transport_wraps_exceptions():
    from curl_cffi.requests.exceptions import RequestException

    from fightcard.ufcstats import client as mod

    sessions = []

    def factory():
        sessions.append(FakeCurlSession())
        return sessions[-1]

    transport = mod.CurlTransport(session_factory=factory)
    transport.get(URL, {})
    session = sessions[0]
    session.replies = [RequestException("curl: (56) Recv failure"), OSError("curl: (16)")]

    with pytest.raises(TransportError, match=r"^GET http://ufcstats\.com/statistics/events/upcoming: "):
        transport.get(URL, {})
    with pytest.raises(TransportError, match=r"^POST http://ufcstats\.com/__c: "):
        transport.post(POST_URL, {"nonce": "a", "n": "1"}, {}, referer=URL)

    # the session stays usable: the next request goes through the same one
    assert transport.get(URL, {}) == HttpResponse(200, "page", {})
    assert sessions == [session]


def test_curl_transport_wraps_a_failing_session_factory():
    from fightcard.ufcstats import client as mod

    def factory():
        raise RuntimeError("no libcurl")

    with pytest.raises(TransportError, match="^GET "):
        mod.CurlTransport(session_factory=factory).get(URL, {})


def test_client_defaults_to_curl_transport(tmp_path):
    from fightcard.ufcstats import client as mod

    assert isinstance(Client(cookie_file=tmp_path / "c.json").transport, mod.CurlTransport)
    assert not hasattr(mod, "ScraplingTransport")


def test_stale_cookie_in_a_new_session_is_resolved_by_a_fresh_solve(clock, cookie_file, fixture_html):
    """A cached _fmc within its 7 days, earned by an earlier process's session, isn't accepted."""
    cookie_file.parent.mkdir(parents=True)
    cookie_file.write_text(json.dumps({"value": "old", "obtained_at": clock() - DAY}))
    challenge = HttpResponse(200, fixture_html("challenge_target.html"))
    client, transport = make_client(
        clock, cookie_file, [challenge, HttpResponse(204, "", {"_fmc": "new"}), ok("real")]
    )  # browser=no_browser: a browser call fails the test

    assert client.get(URL) == "real"

    get1, post, get2 = transport.calls
    assert (get1["method"], get1["cookies"]) == ("GET", {"_fmc": "old"})
    assert (post["method"], post["url"]) == ("POST", POST_URL)
    assert post["data"]["nonce"] == "ca3ea124529c7eb2"
    assert (get2["method"], get2["cookies"]) == ("GET", {"_fmc": "new"})
    assert json.loads(cookie_file.read_text()) == {"value": "new", "obtained_at": post["at"]}
    assert client.requests == 3


def test_post_returning_the_same_cookie_counts_as_no_new_cookie(
    clock, cookie_file, fixture_html, caplog
):
    """A rejected POST (2xx, no Set-Cookie) still reports the session jar's _fmc: the one we sent."""
    cookie_file.parent.mkdir(parents=True)
    saved = json.dumps({"value": "old", "obtained_at": clock() - DAY})
    cookie_file.write_text(saved)
    challenge = HttpResponse(200, fixture_html("challenge_target.html"))
    rejected = ok("", {"_fmc": "old"})
    client, transport = make_client(
        clock,
        cookie_file,
        [challenge, rejected, challenge, rejected, challenge],
        browser=lambda url: None,
    )

    with caplog.at_level("WARNING", logger="fightcard.ufcstats.client"), pytest.raises(Halt):
        client.get(URL)

    assert [c["method"] for c in transport.calls] == ["GET", "POST", "GET", "POST", "GET"]
    assert all(c["cookies"] == {"_fmc": "old"} for c in transport.calls)
    assert cookie_file.read_text() == saved  # not rewritten: the dead cookie keeps its obtained_at
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings.count("challenge POST returned 200 without _fmc") == 2


def test_challenge_served_after_a_redirect_is_posted_to_the_final_url(clock, cookie_file, fixture_html):
    """GET http://ufcstats.com/... is redirected to https://www.ufcstats.com/...: the solution goes there, not to
    http://ufcstats.com/__c, where the POST would be redirected (and become a GET)."""
    challenge = HttpResponse(200, fixture_html("challenge_target.html"), url=WWW_URL)
    client, transport = make_client(
        clock, cookie_file, [challenge, HttpResponse(204, "", {"_fmc": "new"}, url="https://www.ufcstats.com/__c"),
                             ok("real")]
    )

    assert client.get(URL) == "real"

    get1, post, get2 = transport.calls
    assert get1["url"] == URL
    assert (post["method"], post["url"]) == ("POST", "https://www.ufcstats.com/__c")
    assert post["referer"] == WWW_URL  # CurlTransport takes Origin from it: https://www.ufcstats.com
    assert (get2["url"], get2["cookies"]) == (URL, {"_fmc": "new"})
    assert json.loads(cookie_file.read_text())["value"] == "new"


def test_redirected_challenge_post_is_no_cookie(clock, cookie_file, fixture_html, caplog):
    """A 3xx to the POST is never an answer, whatever cookie the session jar holds by then."""
    challenge = HttpResponse(200, fixture_html("challenge_target.html"))
    moved = HttpResponse(301, "", {"_fmc": "jar"}, url=POST_URL, location="https://ufcstats.com:443/__c")
    client, transport = make_client(
        clock, cookie_file, [challenge, moved, challenge, moved, challenge], browser=lambda url: None
    )

    with caplog.at_level("WARNING", logger="fightcard.ufcstats.client"), pytest.raises(Halt):
        client.get(URL)

    assert [c["method"] for c in transport.calls] == ["GET", "POST", "GET", "POST", "GET"]
    assert all(c["cookies"] == {} for c in transport.calls)
    assert not cookie_file.exists()
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings.count("challenge POST redirected to https://ufcstats.com:443/__c") == 2
    assert not any("without _fmc" in w for w in warnings)


def test_stealthy_cookie_returns_fmc(monkeypatch):
    from fightcard.ufcstats import client as mod

    class FakeStealthy:
        @staticmethod
        def fetch(url, **kw):
            assert kw["headless"] is True
            return FakeScraplingResponse(cookies=[{"name": "_fmc", "value": "browser"}])

    monkeypatch.setattr(mod, "StealthyFetcher", FakeStealthy)
    assert mod.stealthy_cookie(URL) == "browser"


PATCHRIGHT_BANNER = (
    "BrowserType.launch_persistent_context: Executable doesn't exist at "
    "/root/.cache/ms-playwright/chromium-1248/chrome-linux/chrome\n"
    "╔════════════════════════════════════════════════════════════╗\n"
    "║ Looks like Playwright was just installed or updated.       ║\n"
    "║ Please run the following command to download new browsers: ║\n"
    "║     playwright install                                     ║\n"
    "╚════════════════════════════════════════════════════════════╝"
)


def test_missing_browser_halts_with_a_plain_message(clock, cookie_file, fixture_html, monkeypatch):
    from fightcard.ufcstats import client as mod

    def fetch(url, **kw):
        raise RuntimeError(PATCHRIGHT_BANNER)

    monkeypatch.setattr(mod.StealthyFetcher, "fetch", fetch)
    challenge = HttpResponse(200, fixture_html("challenge_target.html"))
    client, _ = make_client(
        clock,
        cookie_file,
        [challenge, ok(), challenge, ok(), challenge],
        browser=mod.stealthy_cookie,
    )

    with pytest.raises(Halt, match="no browser in this image") as err:
        client.get(URL)

    assert str(err.value) == "browser fallback unavailable: no browser in this image"
    assert "Executable doesn't exist" not in str(err.value)
    assert not cookie_file.exists()


def test_other_browser_errors_keep_their_message(monkeypatch):
    from fightcard.ufcstats import client as mod

    def fetch(url, **kw):
        raise RuntimeError("Timeout 30000ms exceeded")

    monkeypatch.setattr(mod.StealthyFetcher, "fetch", fetch)
    with pytest.raises(RuntimeError, match="Timeout 30000ms exceeded"):
        mod.stealthy_cookie(URL)


def test_default_cookie_file_honours_xdg_cache_home(monkeypatch, tmp_path):
    from fightcard.ufcstats import client as mod

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert mod.default_cookie_file() == tmp_path / "fightcard" / "ufcstats_cookie.json"


# --- transport failures ---------------------------------------------------------


def test_204_from_challenge_post_counts_as_success(clock, cookie_file, fixture_html):
    challenge = HttpResponse(200, fixture_html("challenge.html"))
    client, _ = make_client(
        clock, cookie_file, [challenge, HttpResponse(204, "", {"_fmc": "c"}), ok("real")]
    )
    assert client.get(URL) == "real"
    assert json.loads(cookie_file.read_text())["value"] == "c"


def test_transport_error_on_challenge_post_falls_back_to_browser(clock, cookie_file, fixture_html):
    challenge = HttpResponse(200, fixture_html("challenge.html"))
    client, transport = make_client(
        clock,
        cookie_file,
        [challenge, TransportError("curl: (16)"), ok("real")],
        browser=lambda url: "from-browser",
    )
    assert client.get(URL) == "real"
    assert [c["method"] for c in transport.calls] == ["GET", "POST", "GET"]
    assert transport.calls[-1]["cookies"] == {"_fmc": "from-browser"}


def test_transport_error_on_get_backs_off_then_retries(clock, cookie_file):
    client, transport = make_client(clock, cookie_file, [TransportError("reset"), ok("after")])
    assert client.get(URL) == "after"
    assert 120 in clock.sleeps


def test_two_transport_errors_in_a_row_halt(clock, cookie_file):
    client, _ = make_client(clock, cookie_file, [TransportError("a"), TransportError("b")])
    with pytest.raises(Halt):
        client.get(URL)


def test_transport_error_and_bad_status_share_the_streak(clock, cookie_file):
    client, _ = make_client(clock, cookie_file, [HttpResponse(503, ""), TransportError("b")])
    with pytest.raises(Halt):
        client.get(URL)


def test_browser_crash_halts(clock, cookie_file):
    weird = HttpResponse(200, '<p>Checking your browser…</p><script>"/__c"</script>')

    def browser(url):
        raise RuntimeError("patchright missing")

    client, _ = make_client(clock, cookie_file, [weird], browser=browser)
    with pytest.raises(Halt):
        client.get(URL)
