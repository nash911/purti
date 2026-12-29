"""Trains from RailRadar, an independent service that is not run by Indian Railways."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from purti_shared.config import Settings

from ..checks import CITY_NAMES, misheard_place
from ..clock import clock_time
from ..state import Call
from .registry import Result, Tool

_INDIA = ZoneInfo("Asia/Kolkata")
_URL = "https://api.railradar.in/v1"
_MOST_TRAINS = 8
# When trains of each part of the day leave.
_PARTS_OF_DAY = {
    "any": ("00:00", "24:00"),
    "early morning": ("00:00", "06:00"),
    "morning": ("05:00", "12:00"),
    "afternoon": ("12:00", "16:00"),
    "evening": ("16:00", "20:00"),
    "night": ("19:00", "24:00"),
}
_ADVICE = (
    "From RailRadar, which is not run by the railways, so they should check the platform and any "
    "change at the station or on 139. Give only what they asked for."
)
# The free plan has 500 requests a month, and stations do not change.
_stations: dict[str, dict] = {}


class _Problem(Exception):
    """Something the agent can tell the elder or try again."""


def train_tools(call: Call, settings: Settings) -> list[Tool]:
    async def ask(path: str, **params: str) -> dict | list:
        key = settings.railradar_api_key.get_secret_value()
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                f"{_URL}{path}", params=params, headers={"Authorization": f"Bearer {key}"}
            )
        if response.status_code in (400, 404, 422):
            reason = response.json().get("error", {}).get("message") or "Nothing was found."
            raise _Problem(reason[:200])
        return response.raise_for_status().json()["data"]

    async def station(place: str) -> dict:
        name = place.partition(",")[0].strip().lower()
        if name not in _stations:
            found = []
            for spelling in dict.fromkeys((name, *_other_names(name))):
                found += await ask("/lookup/search/stations", q=spelling, limit="10")
            if not found:
                raise _Problem(f"There is no station called {place}. Try the nearest large town.")
            _stations[name] = max(found, key=lambda one: one.get("popularity") or 0)
        return _stations[name]

    async def trains_between(start: str, destination: str, date: str, part_of_day: str) -> Result:
        for place in (start, destination):
            if problem := misheard_place(call, place):
                return {"error": problem}
        try:
            day = datetime.strptime(date.strip(), "%Y-%m-%d").date()
        except ValueError:
            return {"error": "date must be like 2027-01-31."}
        try:
            first, last = await station(start), await station(destination)
            found = await ask(f"/trains/between/{first['code']}/{last['code']}", date=str(day))
        except _Problem as problem:
            return {"error": str(problem)}
        now = datetime.now(_INDIA)
        trains = sorted(found["trains"], key=lambda train: train["from"]["departure"])
        if day == now.date():
            trains = [t for t in trains if t["from"]["departure"] > f"{now:%H:%M}"]
        begins, ends = _PARTS_OF_DAY.get(part_of_day, _PARTS_OF_DAY["any"])
        fitting = [train for train in trains if begins <= train["from"]["departure"] < ends]
        other = f"None leave in the {part_of_day}. These leave at other times. "
        note = other if trains and not fitting else ""
        trains = fitting or trains
        return {
            "from": first["name"],
            "to": last["name"],
            "day": f"{day:%A %d %B}",
            "how_many": len(trains),
            "trains": [_describe(train) for train in _spread(trains)],
            "advice": f"{note}{_ADVICE} Suggest one or two that suit them, not the whole list.",
        }

    async def train_status(train: str, arriving_at: str) -> Result:
        number = re.sub(r"\D", "", train)
        try:
            if len(number) != 5:
                found = await ask("/lookup/search/trains", q=train.strip(), limit="5")
                if not found:
                    raise _Problem("No such train. Ask for the five digit number on the ticket.")
                if len(found) > 1:
                    return {
                        "which_one": [f"{one['number']} {one['name']}" for one in found],
                        "advice": "Ask which one they mean, or use the number that fits.",
                    }
                number = found[0]["number"]
            live = await ask(f"/trains/{number}/live", haltsOnly="true")
        except _Problem as problem:
            return {"error": str(problem)}
        late = live.get("delayMinutes") or 0
        result = {
            "train": f"{live['trainNumber']} {live['trainName']}",
            "started": live.get("startDate"),
            "status": live.get("status"),
            "how_late": f"{late} minutes late" if late > 0 else "on time",
            "last_stop": (live.get("previousHalt") or {}).get("stationName"),
            "next_stop": (live.get("nextHalt") or {}).get("stationName"),
            "updated": _clock(live.get("lastUpdatedAt")),
            "changes": [str(change)[:200] for change in live.get("exceptions") or []],
            "advice": _ADVICE,
        }
        route = live.get("route") or []
        if arriving_at.strip().lower() == "any":  # Then the last station is the most useful.
            arriving_at = route[-1]["stationName"] if route else ""
        if arriving_at:
            result["at_their_station"] = _at_station(route, arriving_at, late)
        if live.get("status") == "not-started":
            for key in ("started", "last_stop", "next_stop"):
                del result[key]
            result["status"] = "It has not left its first station yet."
            result["how_late"] = "not known until it leaves"
        return result

    async def pnr_status(pnr: str) -> Result:
        digits = re.sub(r"\D", "", pnr)
        if len(digits) != 10:
            return {
                "error": f"A PNR has 10 digits, but this has {len(digits)}. Ask them to read it "
                "again slowly."
            }
        if not call.said_digits(digits):
            return {
                "error": "Not looked up: they did not say these ten digits in this order. Never "
                "add or change a digit. Ask them to read the whole number again slowly."
            }
        try:
            found = await ask(f"/pnr/{digits}")
        except _Problem as problem:
            return {"error": str(problem)}
        train, journey = found["train"], found["journey"]
        return {
            "train": f"{train['number']} {train['name']}",
            "from": train["boardingPoint"]["name"],
            "to": train["reservationUpto"]["name"],
            "date": journey["date"],
            "chart": found["charting"]["status"],
            "passengers": [
                f"Passenger {one['passengerNumber']}: {one['currentStatus']}"
                + (f", coach {one['coach']}" if one.get("coach") else "")
                + (f", berth {one['berthNumber']}" if one.get("berthNumber") else "")
                for one in found["passengers"]
            ],
            "advice": f"{_ADVICE} CNF is confirmed, RAC is a shared seat, WL is the waiting list.",
        }

    return [
        Tool(
            name="trains_between",
            description="Which trains go directly from one town to another on a day, with their "
            "times. Always use this for train timings, not a web search.",
            run=trains_between,
            parameters={
                "start": {"type": "string", "description": "Town or station, in English letters"},
                "destination": {"type": "string", "description": "Town or station, the same way"},
                "date": {"type": "string", "description": "The day they leave, as 2027-01-31"},
                "part_of_day": {
                    "type": "string",
                    "enum": list(_PARTS_OF_DAY),
                    "description": "When they want to leave, or any if they did not say",
                },
            },
            slow=True,
        ),
        Tool(
            name="train_status",
            description="Where a train is right now, how late it is, and when it reaches a "
            "station. Its number or name is enough, so look at once.",
            run=train_status,
            parameters={
                "train": {
                    "type": "string",
                    "description": "Its five digit number, or its name in English",
                },
                "arriving_at": {
                    "type": "string",
                    "description": "The station they named, in English letters, or any if they "
                    "named none. Do not ask",
                },
            },
            slow=True,
        ),
        Tool(
            name="pnr_status",
            description="Whether a train ticket is confirmed, with coach and berth, from its PNR.",
            run=pnr_status,
            parameters={
                "pnr": {"type": "string", "description": "The 10 digits printed on the ticket"}
            },
            slow=True,
            private=True,
        ),
    ]


def _other_names(name: str) -> list[str]:
    return [b if a == name else a for a, b in CITY_NAMES.items() if name in (a, b)]


def _spread(trains: list[dict]) -> list[dict]:
    """Trains from the whole day, and not only the first ones after midnight."""
    if len(trains) <= _MOST_TRAINS:
        return trains
    return [trains[i * len(trains) // _MOST_TRAINS] for i in range(_MOST_TRAINS)]


def _describe(train: dict) -> str:
    hours, minutes = divmod(train["duration"], 60)
    return (
        f"{train['train']['number']} {train['train']['name']}: leaves {train['from']['name']} "
        f"{clock_time(train['from']['departure'])}, reaches {train['to']['name']} "
        f"{clock_time(train['to']['arrival'])}, "
        f"{hours} hours {minutes} minutes"
    )


def _at_station(route: list[dict], wanted: str, late: int) -> str:
    name = wanted.partition(",")[0].strip().lower()
    for stop in route:
        called = stop.get("stationName", "").lower()
        if not any(spelling in called for spelling in (name, *_other_names(name))):
            continue
        if stop.get("status") == "departed":
            return f"It has already left {stop['stationName']}."
        planned = stop.get("scheduledArrival") or stop.get("scheduledDeparture")
        if not planned:
            break
        expected = datetime.fromisoformat(planned) + timedelta(minutes=late)
        platform = f", platform {stop['platform']}" if stop.get("platform") else ""
        when = f"{expected:%A} at {clock_time(expected)}"
        return f"Expected at {stop['stationName']} on {when}{platform}."
    return f"This train does not stop at {wanted}, as far as is known."


def _clock(moment: str | None) -> str | None:
    return clock_time(datetime.fromisoformat(moment).astimezone(_INDIA)) if moment else None
