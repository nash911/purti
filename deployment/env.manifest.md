# Railway variables

Names only. Enter the values directly in Railway. `.env.example` explains each one.

**Shared** (reference from a service with `${{shared.NAME}}`)
`APP_ENV=production`, `LOG_LEVEL`, `PUBLIC_WEB_URL`, `PUBLIC_API_URL`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `INTERNAL_API_TOKEN`, `SARVAM_API_KEY`, `DEMO_ELDER_ID`, `TELEPHONY_PROVIDER`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `SARVAM_TRANSLATE_MODEL`, `LITELLM_MODEL`, `WOZ_THIRD_PARTY_NUMBER`

**api:** all shared, plus
`PURTI_PHONE_NUMBER`, `WOZ_FORCE_ALL_OUTBOUND`, `CALLBACK_ALLOWED_COUNTRY_CODES`, `FAMILY_ALERT_CHANNEL`, `DEMO_WINDOW_START_IST`, `DEMO_WINDOW_END_IST`, and `WHATSAPP_*` if used

**voice-worker:** all shared, plus
`PUBLIC_VOICE_WS_URL`, `SARVAM_STT_MODEL`, `SARVAM_TTS_MODEL`, `SARVAM_TTS_SPEAKER_KN`, `SARVAM_TTS_SPEAKER_HI`, `SARVAM_TTS_SPEAKER_EN_IN`, `END_OF_TURN_SILENCE_MS`, `TTS_PACE`, `LITELLM_FALLBACK_MODEL`, `LITELLM_REASONING_EFFORT`, `SEARCH_PROVIDER`, `SEARCH_API_KEY`

**frontend:** only these, because the site publishes them. Do not give it any shared secrets.
`PUBLIC_API_URL`, `PUBLIC_VOICE_WS_URL`, `PURTI_PHONE_NUMBER`, `DEMO_WINDOW_START_IST`, `DEMO_WINDOW_END_IST`

`DATABASE_URL` is needed only on the machine that runs migrations.
