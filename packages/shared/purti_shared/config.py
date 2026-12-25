"""Settings shared by every Purti service, read from environment variables or `.env`."""

from functools import lru_cache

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

    supabase_url: str | None = None
    supabase_service_role_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY"),
    )
    internal_api_token: SecretStr | None = None
    demo_elder_id: str = "00000000-0000-0000-0000-00000000de30"

    sarvam_api_key: SecretStr | None = None
    sarvam_stt_model: str = "saaras:v4"
    sarvam_tts_model: str = "bulbul:v4-flash"
    # Unset means the voice service's own default speaker.
    sarvam_tts_speaker_kn: str | None = None
    sarvam_tts_speaker_hi: str | None = None
    sarvam_tts_speaker_en_in: str | None = None
    tts_pace: float = Field(default=0.9, ge=0.5, le=2.0)

    # Seniors pause mid-sentence, so wait this long before ending their turn.
    end_of_turn_silence_ms: int = Field(default=2500, ge=500, le=5000)

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
