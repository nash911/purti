import os

# Keep a developer's real .env values out of the tests.
from purti_shared.config import Settings

Settings.model_config["env_file"] = None
for field in Settings.model_fields:
    os.environ.pop(field.upper(), None)
os.environ.pop("SUPABASE_KEY", None)
