"""Local Ollama client. No hosted API or OpenAI key is required."""
import requests

from config import OLLAMA_BASE_URL, OLLAMA_MODEL, OLLAMA_TIMEOUT_SECONDS

OLLAMA_URL = f"{OLLAMA_BASE_URL}/api/generate"
MODEL_NAME = OLLAMA_MODEL


class LLMUnavailableError(RuntimeError):
    """Raised when the local Ollama server cannot be reached or fails."""


def generate_response(prompt: str, json_mode: bool = False) -> str:
    """Send a prompt to the local Ollama model.

    json_mode=True asks Ollama to constrain the output to valid JSON. The
    default keeps the original behaviour so existing callers are unaffected.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Prompt cannot be empty.")
    payload = {"model": MODEL_NAME, "prompt": prompt, "stream": False,
               "options": {"temperature": 0.0, "seed": 7}}
    if json_mode:
        payload["format"] = "json"
    try:
        response = requests.post(OLLAMA_URL, json=payload, timeout=OLLAMA_TIMEOUT_SECONDS)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise LLMUnavailableError(
            f"Could not get a response from local Ollama ({MODEL_NAME} at {OLLAMA_URL}): {exc}"
        ) from exc
    text = response.json().get("response")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Ollama returned an empty or invalid response.")
    return text.strip()
