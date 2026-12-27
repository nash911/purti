"""Weather and local time from Open-Meteo, which needs no key."""

from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from ..checks import CITY_NAMES, misheard_place
from ..state import Call
from .registry import Result, Tool

_PLACES_URL = "https://geocoding-api.open-meteo.com/v1/search"
_WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
_NEW_NAMES = {old: new for new, old in CITY_NAMES.items()}
# WMO weather codes: the first code of each group, and what the group means.
_SKY = (
    (0, "clear"),
    (1, "partly cloudy"),
    (3, "cloudy"),
    (45, "fog"),
    (51, "drizzle"),
    (61, "rain"),
    (71, "snow"),
    (80, "rain showers"),
    (85, "snow showers"),
    (95, "thunderstorm"),
)


def weather_tool(call: Call) -> Tool:
    async def weather_and_time(town: str, region: str) -> Result:
        if problem := misheard_place(call, town):
            return {"error": problem}
        town = _NEW_NAMES.get(town.strip().lower(), town.strip())
        async with httpx.AsyncClient(timeout=6) as client:
            found = await client.get(_PLACES_URL, params={"name": town, "count": 10})
            places = found.raise_for_status().json().get("results", [])
            if not places:
                return {
                    "error": f"There is no town called {town}. Use another likely spelling, or the "
                    "nearest large town."
                }
            place = max(places, key=lambda place: _likely(place, region))
            response = await client.get(
                _WEATHER_URL,
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "current": "temperature_2m,weather_code",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                    "precipitation_probability_max,sunrise,sunset",
                    "timezone": "auto",
                    "forecast_days": 7,
                },
            )
        weather = response.raise_for_status().json()
        now, daily = weather["current"], weather["daily"]
        local = datetime.now(ZoneInfo(weather["timezone"]))
        return {
            "place": ", ".join(
                filter(None, (place["name"], place.get("admin1"), place.get("country")))
            ),
            "local_time_there": f"{local:%A %d %B, %I:%M %p}",
            "now": f"{round(now['temperature_2m'])}°C, {_sky(now['weather_code'])}",
            "days": [
                f"{_day(date, local)}: {_sky(daily['weather_code'][i])}, "
                f"{round(daily['temperature_2m_min'][i])} to "
                f"{round(daily['temperature_2m_max'][i])}°C, chance of rain "
                f"{daily['precipitation_probability_max'][i] or 0}%, sunrise "
                f"{daily['sunrise'][i][-5:]}, sunset {daily['sunset'][i][-5:]}"
                for i, date in enumerate(daily["time"])
                if date >= f"{local:%Y-%m-%d}"  # Just after midnight, yesterday is still there.
            ],
        }

    return Tool(
        name="weather_and_time",
        description="The weather now and for the next days, rain, sunrise and sunset, and the "
        "local time, for any town in the world. Always use this for weather, and for the time in "
        "another country, never a web search. The date and time in India are in your notes.",
        run=weather_and_time,
        parameters={
            "town": {
                "type": "string",
                "description": "Only the town or city, in English letters, not an area inside it. "
                "Use the town you know they live in, and ask only if you know none.",
            },
            "region": {
                "type": "string",
                "description": "Its state or country, in English. India if they did not say.",
            },
        },
    )


def _likely(place: dict, region: str) -> tuple[bool, bool, int]:
    region = region.lower()
    around = [str(place.get(key) or "").lower() for key in ("admin1", "country")]
    named = any(name and (name in region or region in name) for name in around)
    in_india = "india" in region and place.get("country_code") == "IN"
    return named, in_india, place.get("population") or 0


def _sky(code: int) -> str:
    return next(meaning for first, meaning in reversed(_SKY) if code >= first)


def _day(date: str, today: datetime) -> str:
    day = datetime.fromisoformat(date).date()
    name = {0: "Today, ", 1: "Tomorrow, "}.get((day - today.date()).days, "")
    return f"{name}{day:%A %d %B}"
