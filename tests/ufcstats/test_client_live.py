"""The real ufcstats handshake. Run explicitly: uv run pytest -m live tests/ufcstats/test_client_live.py -v"""

import pytest
from fightcard.ufcstats.client import Client
from fightcard.ufcstats.pow import is_challenge

pytestmark = pytest.mark.live

UPCOMING = "http://ufcstats.com/statistics/events/upcoming"


def test_live_handshake_and_page(tmp_path):
    client = Client(cookie_file=tmp_path / "c.json")
    text = client.get(UPCOMING)

    assert not is_challenge(text)
    assert "b-statistics__table-events" in text  # the table parsers.py reads
    assert client.requests <= 3  # GET, challenge POST, GET
