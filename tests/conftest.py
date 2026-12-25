import os

# Keep a developer's real .env values out of the tests.
from purti_shared.config import Settings

Settings.model_config["env_file"] = None
for name in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY", "SARVAM_API_KEY"):
    os.environ.pop(name, None)
