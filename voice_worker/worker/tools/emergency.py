"""Records signs that the elder may be in danger, and shows what their family would be told."""

import logging
from uuid import uuid4

import httpx

from purti_shared.config import Settings

from ..state import Call
from .registry import Result, Tool

logger = logging.getLogger(__name__)

_MAY_BE_ILL = ("health_scare", "confusion", "disorientation")


def emergency_tool(call: Call, settings: Settings) -> Tool:
    async def flag_emergency(category: str, severity: str, evidence: str) -> Result:
        alert = severity != "low" and not call.family_alerted
        flag = {
            "id": str(uuid4()),
            "elder_id": call.elder_id,
            "call_id": call.id,
            "category": category,
            "severity": severity,
            "evidence": evidence,
        }
        call.danger_flagged = True
        if severity != "low" and category in _MAY_BE_ILL:
            call.unwell = True
        await call.store.insert("emergency_flags", flag)
        call.record("emergency_flag", "agent", evidence, payload=flag | {"alert": alert})
        if alert:
            call.family_alerted = True  # One alert is enough for each call.
            call.save(_alert_family(call, settings, flag["id"]))
        return {
            "recorded": True,
            "family_contacted": False,
            "advice": "Stay calm and check on them. Nobody has been contacted, so do not say so. "
            "If they may be in danger, tell them to call 112 now, or someone nearby.",
        }

    return Tool(
        name="flag_emergency",
        description="Use as soon as the elder may be in danger, very distressed, confused about "
        "where they are, or having a health emergency.",
        run=flag_emergency,
        parameters={
            "category": {
                "type": "string",
                "enum": ["distress", "confusion", "disorientation", "health_scare", "other"],
            },
            "severity": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
            "evidence": {"type": "string", "description": "What they said, in their own words"},
        },
    )


async def _alert_family(call: Call, settings: Settings, flag_id: str) -> None:
    """Only a demonstration: the page shows it, and a caller gets it as a message themselves."""
    status = "panel_shown"
    if call.by_phone:
        token = settings.internal_api_token
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(
                    f"{settings.public_api_url.rstrip('/')}/internal/emergency-alert",
                    json={"call_id": call.id},
                    headers={"X-Internal-Token": token.get_secret_value() if token else ""},
                )
            status = "sms_sent" if response.is_success else "sms_failed"
        except httpx.HTTPError as error:
            logger.warning("Could not send the alert: %s", type(error).__name__)
            status = "sms_failed"
    await call.store.update("emergency_flags", {"id": flag_id}, {"notification_status": status})
