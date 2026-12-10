"""Central configuration. All secrets and environment-specific values come from .env."""
import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(PROJECT_ROOT / ".env")

# Jira (read-only). The project key is never hardcoded.
JIRA_BASE_URL = os.getenv("JIRA_BASE_URL")
JIRA_EMAIL = os.getenv("JIRA_EMAIL")
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN")
JIRA_PROJECT_KEY = os.getenv("JIRA_PROJECT_KEY")

# Local Ollama only. Defaults match the supported local setup.
OLLAMA_BASE_URL = (os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL") or "qwen2.5:7b"
OLLAMA_TIMEOUT_SECONDS = int(os.getenv("OLLAMA_TIMEOUT_SECONDS") or "600")

# Jira write operations are not implemented anywhere in this project.
# This constant is reported in every result and checked by the test-suite.
JIRA_WRITE_ENABLED = False

DATA_DIR = PROJECT_ROOT / "data"
RAW_DATA_DIR = DATA_DIR / "raw"
PROCESSED_DATA_DIR = DATA_DIR / "processed"

for _directory in (RAW_DATA_DIR, PROCESSED_DATA_DIR):
    _directory.mkdir(parents=True, exist_ok=True)


def validate_jira_config():
    required = {"JIRA_BASE_URL": JIRA_BASE_URL, "JIRA_EMAIL": JIRA_EMAIL,
                "JIRA_API_TOKEN": JIRA_API_TOKEN, "JIRA_PROJECT_KEY": JIRA_PROJECT_KEY}
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError("Missing environment variables: " + ", ".join(missing))
