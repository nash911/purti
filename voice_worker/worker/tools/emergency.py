"""Records signs that an elder may be in trouble."""

from ..state import Call
from .registry import Result, Tool


def emergency_tool(call: Call) -> Tool:
    async def flag_emergency(category: str, severity: str, evidence: str) -> Result:
        flag = {
            "elder_id": call.elder_id,
            "call_id": call.id,
            "category": category,
            "severity": severity,
            "evidence": evidence,
        }
        await call.store.insert("emergency_flags", flag)
        call.record("emergency_flag", "agent", evidence, payload=flag)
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
