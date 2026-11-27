"""
src/pipeline/llm_fallback.py — Fail-safe Gemini model routing with automatic fallback.
"""
from google import genai
from google.genai import types


def generate_with_fallback(
    client: genai.Client,
    models: list[str],
    contents: str,
    config: types.GenerateContentConfig,
    label: str = "llm",
) -> tuple[str, str]:
    """
    Call Gemini generate_content across an ordered list of models.

    Returns (response_text, model_used) for the first model that succeeds.
    Logs each failure and raises the last error if all models fail.
    """
    seen: set[str] = set()
    ordered_models = [m for m in models if not (m in seen or seen.add(m))]
    if not ordered_models:
        raise ValueError(f"[{label}] No models configured for fallback.")

    last_error: Exception | None = None
    for model in ordered_models:
        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
            if response.text:
                return response.text, model
            raise ValueError(f"Empty response from {model}")
        except Exception as e:
            last_error = e
            print(f"[fallback:{label}] {model} failed ({type(e).__name__}): {e}", flush=True)

    assert last_error is not None
    raise last_error
