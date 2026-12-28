import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from active_calls import report  # noqa: E402

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


def started(channel: str, seconds_ago: int) -> dict[str, str]:
    return {"channel": channel, "started_at": (NOW - timedelta(seconds=seconds_ago)).isoformat()}


def test_ongoing_calls_are_listed_and_left_over_ones_are_not():
    text, anyone = report([started("callback", 75), started("browser", 9000)], NOW, 2100)
    assert anyone
    assert "1 ongoing" in text and "Callback to a visitor, for 1 min 15 s" in text
    assert "Browser" not in text and "Ignored 1" in text


def test_a_quiet_moment():
    assert report([], NOW, 2100) == ("Nobody is on a call.", False)
    assert not report([started("browser", 9000)], NOW, 2100)[1]
