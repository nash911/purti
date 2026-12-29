"""Cricket scores and results from CricketData."""

import asyncio
import re
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx

from purti_shared.config import Settings

from ..clock import clock_time
from .registry import Result, Tool

_INDIA = ZoneInfo("Asia/Kolkata")
_URL = "https://api.cricapi.com/v1/cricScore"
# One request brings all matches from last week to next week. The free plan has 100 a day, so all
# calls share the answer for a while.
_FRESH_SECONDS = 180
_MOST = 3  # Matches of each kind.
_KINDS = {"live": "being played now", "result": "finished", "fixture": "coming up"}


class _Scores:
    def __init__(self) -> None:
        self.matches: list[dict] = []
        self.fetched_at: float | None = None
        self.lock = asyncio.Lock()

    async def get(self, key: str) -> list[dict]:
        async with self.lock:
            now = time.monotonic()
            if self.fetched_at is None or now - self.fetched_at > _FRESH_SECONDS:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.get(_URL, params={"apikey": key})
                body = response.raise_for_status().json()
                if body.get("status") != "success":
                    raise RuntimeError("CricketData refused the request")
                self.matches, self.fetched_at = body["data"], now
        return self.matches


_scores = _Scores()


def cricket_tool(settings: Settings) -> Tool:
    async def cricket_scores(team: str) -> Result:
        matches = await _scores.get(settings.cricket_api_key.get_secret_value())
        wanted = "" if team.strip().lower() == "any" else team.strip().lower()
        if wanted:
            # "India" is also in the name of many leagues, so look at the teams first.
            playing = [match for match in matches if wanted in _teams(match)]
            matches = playing or [match for match in matches if wanted in _about(match)]
        found = {
            meaning: [_describe(match) for match in _choose(matches, kind)]
            for kind, meaning in _KINDS.items()
        }
        if not any(found.values()):
            return {
                "error": f"No match of {team} from last week to next week. For anything older, or "
                "another sport, search the web."
            }
        return found | {
            "advice": "Scores can be some minutes old. Tell them only about the match they mean. "
            "For the best player or other details, search the web with both teams and the date."
        }

    return Tool(
        name="cricket_scores",
        description="Live scores, results of the last week and coming matches in cricket. Always "
        "use this first for cricket, not a web search.",
        run=cricket_scores,
        parameters={
            "team": {
                "type": "string",
                "description": "One team in English, such as India or Karnataka. India if they do "
                "not say, or any for all matches.",
            }
        },
    )


def _teams(match: dict) -> str:
    return f"{match.get('t1')} against {match.get('t2')}".lower()


def _about(match: dict) -> str:
    return f"{_teams(match)} {match.get('series')}".lower()


def _choose(matches: list[dict], kind: str) -> list[dict]:
    """The nearest matches, with the national teams first."""
    chosen = [match for match in matches if match.get("ms") == kind]
    chosen.sort(key=lambda match: match.get("dateTimeGMT") or "", reverse=kind != "fixture")
    chosen.sort(key=lambda match: "india [ind]" not in _about(match))
    return chosen[:_MOST]


def _describe(match: dict) -> str:
    teams = [
        " ".join(filter(None, (re.sub(r" \[.*\]", "", match.get(name) or ""), match.get(score))))
        for name, score in (("t1", "t1s"), ("t2", "t2s"))
    ]
    # For coming matches it only repeats the time, in GMT.
    status = "" if match.get("ms") == "fixture" else match.get("status")
    parts = [" against ".join(teams), match.get("series"), status]
    return f"{_when(match.get('dateTimeGMT') or '')}: " + ", ".join(filter(None, parts))


def _when(starts: str) -> str:
    try:
        start = datetime.fromisoformat(starts)
    except ValueError:
        return "Day not known"
    start = (start if start.tzinfo else start.replace(tzinfo=UTC)).astimezone(_INDIA)
    ahead = (start.date() - datetime.now(_INDIA).date()).days
    day = {-1: "Yesterday, ", 0: "Today, ", 1: "Tomorrow, "}.get(ahead, "")
    return f"{day}{start:%A %d %B}, {clock_time(start)}"
