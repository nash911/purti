"""FastAPI dependencies."""

import secrets
from typing import Annotated

from fastapi import Depends, Header, Request

from purti_shared.config import Settings
from purti_shared.db import ResilientStore


def get_store(request: Request) -> ResilientStore:
    return request.app.state.store


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


Store = Annotated[ResilientStore, Depends(get_store)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]


def is_internal_request(
    settings: AppSettings, x_internal_token: Annotated[str | None, Header()] = None
) -> bool:
    """Whether the caller is another Purti service. Always false if no token is configured."""
    if settings.internal_api_token is None or x_internal_token is None:
        return False
    expected = settings.internal_api_token.get_secret_value()
    return secrets.compare_digest(x_internal_token.encode(), expected.encode())


InternalRequest = Annotated[bool, Depends(is_internal_request)]
