"""Server environment with optional local overrides from the project .env file."""
import os
from pathlib import Path

from dotenv import dotenv_values


def server_env():
    path = Path(__file__).resolve().parent.parent / ".env"
    local = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    return {**{k: v for k, v in local.items() if v is not None}, **os.environ}
