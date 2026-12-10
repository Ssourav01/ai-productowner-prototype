"""Robust parsing of JSON returned by a local LLM."""
import json
import re


def parse_json_object(response_text: str) -> dict:
    """Return the JSON object contained in a model response.

    Accepts Markdown fences and a one-item list wrapping the object.
    Raises ValueError for anything else.
    """
    if not isinstance(response_text, str) or not response_text.strip():
        raise ValueError("The AI returned an empty response.")
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", response_text.strip(), flags=re.IGNORECASE).strip()
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("No JSON object was found in the AI response.")
        try:
            result = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError as error:
            raise ValueError("The AI returned invalid JSON.") from error
    if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
        result = result[0]
    if not isinstance(result, dict):
        raise ValueError("AI response must be a JSON object.")
    return result
