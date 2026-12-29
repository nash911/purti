"""Settings shared by every Purti service, read from environment variables or `.env`."""

from datetime import time
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All fields have defaults, so a service can start and report what is missing."""

    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", populate_by_name=True
    )

    app_env: str = "development"
    log_level: str = "INFO"
    public_web_url: str = "http://localhost:8080"
    public_api_url: str = "http://localhost:8000"
    public_voice_ws_url: str = "ws://localhost:8001"

    supabase_url: str | None = None
    supabase_service_role_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY"),
    )
    internal_api_token: SecretStr | None = None
    demo_elder_id: str = "00000000-0000-0000-0000-00000000de30"

    sarvam_api_key: SecretStr | None = None
    sarvam_stt_model: str = "saaras:v4"
    sarvam_decision_model: str = "sarvam-prism"
    sarvam_tts_model: str = "bulbul:v4-flash"
    sarvam_tts_speaker_kn: str = "simran_enhi_companion"
    sarvam_tts_speaker_hi: str = "simran_enhi_companion"
    sarvam_tts_speaker_en_in: str = "simran_enhi_companion"
    sarvam_translate_model: str = "sarvam-translate:v1"
    litellm_model: str = "sarvam/sarvam-105b"
    litellm_fallback_model: str | None = "sarvam/sarvam-105b-conversations"
    # Fills in structured answers far more reliably than sarvam-105b (10 of 10 against 9 of 10
    # with a JSON schema), and three times as fast.
    litellm_structured_model: str = "sarvam/sarvam-105b-conversations"
    # Takes empty forms apart. The models above left out or invented boxes.
    litellm_form_model: str = "sarvam/gemma4"
    # Used only while nobody is waiting for an answer, to plan the next step after news such as a
    # finished phone call. Replies to people never use it: it makes them start seconds later.
    litellm_reasoning_effort: Literal["low", "medium", "high"] | None = None
    tts_pace: float = Field(default=0.95, ge=0.5, le=2.0)

    twilio_account_sid: str | None = None
    twilio_auth_token: SecretStr | None = None
    purti_phone_number: str | None = None

    # Purti then tells people that the developer plays every place it phones.
    demo: bool = False
    # The only number the agent can call: a person who plays the clinic, shop or helpline.
    woz_third_party_number: SecretStr | None = None
    max_third_party_calls_per_hour: int = Field(default=20, ge=0)
    # When that person is available, in Indian time. An end of 00:00 means midnight.
    demo_window_start_ist: time = time(12, 0)
    demo_window_end_ist: time = time(0, 0)
    # Turn off while developing, to place calls at any hour.
    third_party_window_enforced: bool = True

    # Which countries visitors can ask to be called in, such as "91,46".
    callback_allowed_country_codes: str = "91"

    exa_api_key: SecretStr | None = None
    search_api_key: SecretStr | None = None  # For Tavily, used when Exa does not answer.
    # Needs "Places API (New)", "Routes API" and "Air Quality API".
    google_maps_api_key: SecretStr | None = None
    cricket_api_key: SecretStr | None = None
    railradar_api_key: SecretStr | None = None

    # Limits what one abusive visitor can cost.
    max_concurrent_calls: int = Field(default=20, ge=1)
    record_calls: bool = True  # Browser calls, in private storage.
    max_call_seconds: int = Field(default=30 * 60, ge=120)

    # How long an elder may be silent before Purti replies. Seniors pause mid-sentence, so it
    # waits longer when the sentence sounds unfinished.
    finished_pause_ms: int = Field(default=1000, ge=300, le=5000)
    unfinished_pause_ms: int = Field(default=2000, ge=300, le=5000)

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def callback_country_codes(self) -> list[int]:
        codes = self.callback_allowed_country_codes.replace("+", "").split(",")
        return [int(code) for code in codes if code.strip().isdigit()]

    @property
    def web_origins(self) -> list[str]:
        """Sites whose pages may use the api and start browser calls."""
        origin = self.public_web_url.rstrip("/")
        origins = [origin]
        if origin == "https://purti.tech":
            origins.append("https://www.purti.tech")
        if not self.is_production:
            origins += ["http://localhost:8080", "http://127.0.0.1:8080"]
        return list(dict.fromkeys(origins))


@lru_cache
def get_settings() -> Settings:
    return Settings()
