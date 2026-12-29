import os

# Otherwise LiteLLM loads the nearest .env by itself, such as when .venv is inside the project.
os.environ["LITELLM_MODE"] = "PRODUCTION"

# Keep a developer's real .env values out of the tests.
from purti_shared.config import Settings

Settings.model_config["env_file"] = None
for field in Settings.model_fields:
    os.environ.pop(field.upper(), None)
os.environ.pop("SUPABASE_KEY", None)
