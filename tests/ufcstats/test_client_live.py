"""The real ufcstats handshake. Run explicitly: uv run pytest -m live tests/ufcstats/test_client_live.py -v"""

import pytest
from fightcard.ufcstats.client import Client
from fightcard.ufcstats.pow import is_challenge
from fightcard.ufcstats.stage import COMPLETED_URL  # the completed events listing, as the scrape fetches it

pytestmark = pytest.mark.live

UPCOMING = "http://ufcstats.com/statistics/events/upcoming"


def test_live_handshake_and_page(tmp_path):
    client = Client(cookie_file=tmp_path / "c.json")
    text = client.get(UPCOMING)

    assert not is_challenge(text)
    assert "b-statistics__table-events" in text  # the table parsers.py reads

    listing = client.get(COMPLETED_URL)  # a second page on the same session: no new challenge

    assert not is_challenge(listing)
    assert "b-statistics__table-events" in listing
    assert client.requests <= 4  # GET, challenge POST, GET, then the listing
