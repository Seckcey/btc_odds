"""The invented game of the load check. The check itself runs by hand, because it takes whole games."""
from datetime import datetime, timedelta, timezone

import pytest

from site_load import Busy


@pytest.mark.parametrize("quarter, winner", [(0, "no"), (3, "yes"), (7, "no")])
def test_both_sides_keep_offers_until_the_end(quarter, winner):
    """Without offers for Up, the stand-in recorder ended whenever Down had almost won."""
    game = Busy(datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=15 * quarter), 2_000)
    assert game.result == winner
    for second in range(900):
        game.lines(game.opened + timedelta(seconds=second), second)
        up, down = game.books["yes"], game.books["no"]
        assert 1 <= min(up) and 1 <= min(down) and max(up) + max(down) <= 100, f"after {second} seconds"
    assert game.seq >= 1_900
