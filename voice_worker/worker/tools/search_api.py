"""Finds web pages with Exa, or with Tavily if Exa does not answer or its free credits run out."""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import httpx

from purti_shared.config import Settings

logger = logging.getLogger(__name__)

_LONGEST_TEXT = 900


async def find_pages(
    settings: Settings,
    query: str,
    *,
    most: int = 5,
    only_today: bool = False,
    deep: bool = False,
    sites: Sequence[str] = (),
) -> list[dict[str, str]]:
    """`deep` finds more, but costs more. `sites` leaves out every other website."""
    services = []
    if settings.exa_api_key:
        services.append(_ask_exa)
    if settings.search_api_key:
        services.append(_ask_tavily)
    for ask in services:
        try:
            found = await ask(settings, query[:380], most, only_today, deep, list(sites))
        except (httpx.HTTPError, ValueError, KeyError) as error:
            if ask is services[-1]:
                raise
            # Log the type only: details can contain what the elder asked.
            logger.warning("%s did not work: %s", ask.__name__, type(error).__name__)
            continue
        return [page | {"text": page["text"][:_LONGEST_TEXT]} for page in found if page["text"]]
    return []


async def _ask_exa(
    settings: Settings, query: str, most: int, only_today: bool, deep: bool, sites: list[str]
) -> list[dict[str, str]]:
    body = {
        "query": query,
        "type": "auto" if deep else "lite",
        "numResults": most,
        "userLocation": "IN",
        "contents": {"highlights": {"maxCharacters": _LONGEST_TEXT}},
    }
    if only_today:
        since = datetime.now(UTC) - timedelta(days=1)
        body["startPublishedDate"] = f"{since:%Y-%m-%dT%H:%M:%S.000Z}"
    if sites:
        body["includeDomains"] = sites
    async with httpx.AsyncClient(timeout=6) as client:
        response = await client.post(
            "https://api.exa.ai/search",
            headers={"x-api-key": settings.exa_api_key.get_secret_value()},
            json=body,
        )
    return [
        {
            "title": (item.get("title") or "")[:200],
            "text": " … ".join(item.get("highlights") or []),
            "url": item["url"],
            "published": item.get("publishedDate") or "not known",
        }
        for item in response.raise_for_status().json()["results"]
    ]


async def _ask_tavily(
    settings: Settings, query: str, most: int, only_today: bool, deep: bool, sites: list[str]
) -> list[dict[str, str]]:
    body = {"query": query, "max_results": most, "country": "india"}
    if only_today:
        # Its quick search for news finds mostly pages that were made by machines.
        body |= {"topic": "news", "time_range": "day", "search_depth": "advanced"}
    elif deep:
        body["search_depth"] = "advanced"
    if sites:
        body["include_domains"] = sites
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            "https://api.tavily.com/search",
            headers={"Authorization": f"Bearer {settings.search_api_key.get_secret_value()}"},
            json=body,
        )
    return [
        {
            "title": item["title"][:200],
            "text": item["content"],
            "url": item["url"],
            "published": item.get("published_date") or "not known",
        }
        for item in response.raise_for_status().json()["results"]
    ]
