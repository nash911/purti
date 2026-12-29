"""Weather and local time from Open-Meteo, which needs no key, and air quality from Google."""

import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from purti_shared.config import Settings

from ..checks import CITY_NAMES, PLACE_FROM, guessed_place, misheard_place
from ..clock import clock_time
from ..state import Call
from .registry import Result, Tool

logger = logging.getLogger(__name__)

_PLACES_URL = "https://geocoding-api.open-meteo.com/v1/search"
_WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
_AIR_URL = "https://airquality.googleapis.com/v1/currentConditions:lookup"
_BAD_AIR = 100  # On the Indian scale, where 500 is the worst.
_NEW_NAMES = {old: new for new, old in CITY_NAMES.items()}
_INDIAN_REGIONS = set(
    "india,andhra pradesh,arunachal pradesh,assam,bihar,chhattisgarh,delhi,goa,gujarat,haryana,"
    "himachal pradesh,jammu and kashmir,jharkhand,karnataka,kerala,ladakh,madhya pradesh,"
    "maharashtra,manipur,meghalaya,mizoram,nagaland,odisha,puducherry,punjab,rajasthan,sikkim,"
    "tamil nadu,telangana,tripura,uttar pradesh,uttarakhand,west bengal".split(",")
)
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


def weather_tool(call: Call, settings: Settings) -> Tool:
    async def weather_and_time(town: str, region: str, town_from: str) -> Result:
        if problem := await guessed_place(settings, call, town, town_from) or misheard_place(
            call, town
        ):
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
            if region.strip().lower() in _INDIAN_REGIONS and place.get("country_code") != "IN":
                return {
                    "error": f"There is no town called {town} in {region}. Read their words again "
                    "and use the town they named, or ask which town they mean."
                }
            response, air = await asyncio.gather(
                client.get(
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
                ),
                _air(client, settings, place),
            )
        weather = response.raise_for_status().json()
        now, daily = weather["current"], weather["daily"]
        local = datetime.now(ZoneInfo(weather["timezone"]))
        return {
            "place": ", ".join(
                filter(None, (place["name"], place.get("admin1"), place.get("country")))
            ),
            "local_time_there": f"{local:%A %d %B}, {clock_time(local)}",
            "now": f"{round(now['temperature_2m'])}°C, {_sky(now['weather_code'])}",
            "days": [
                f"{_day(date, local)}: {_sky(daily['weather_code'][i])}, "
                f"{round(daily['temperature_2m_min'][i])} to "
                f"{round(daily['temperature_2m_max'][i])}°C, chance of rain "
                f"{daily['precipitation_probability_max'][i] or 0}%, sunrise "
                f"{clock_time(daily['sunrise'][i][-5:])}, sunset "
                f"{clock_time(daily['sunset'][i][-5:])}"
                for i, date in enumerate(daily["time"])
                if date >= f"{local:%Y-%m-%d}"  # Just after midnight, yesterday is still there.
            ],
            **air,
        }

    return Tool(
        name="weather_and_time",
        description="The weather now and for the next days, rain, sunrise and sunset, how "
        "clean the air is, and the "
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
            "town_from": PLACE_FROM,
        },
    )


async def _air(client: httpx.AsyncClient, settings: Settings, place: dict) -> dict[str, str]:
    """How clean the air is on the Indian scale. Nothing if that is not known."""
    if not settings.google_maps_api_key:
        return {}
    try:
        response = await client.post(
            _AIR_URL,
            headers={"X-Goog-Api-Key": settings.google_maps_api_key.get_secret_value()},
            json={
                "location": {"latitude": place["latitude"], "longitude": place["longitude"]},
                "extraComputations": ["LOCAL_AQI", "HEALTH_RECOMMENDATIONS"],
                "languageCode": "en",
            },
        )
        found = response.raise_for_status().json()
    except httpx.HTTPError as error:
        logger.warning("Air quality is not known: %s", type(error).__name__)
        return {}
    # Google's own scale runs the other way, so only use the one that India knows.
    for index in found.get("indexes", []):
        if index.get("code") == "ind_cpcb" and "aqi" in index:
            air = {"air_now": f"AQI {index['aqi']}, {index['category'].lower()}"}
            if index["aqi"] > _BAD_AIR:
                advice = found.get("healthRecommendations", {}).get("elderly", "")
                air["for_older_people"] = advice[:300]
            return air
    return {}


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
