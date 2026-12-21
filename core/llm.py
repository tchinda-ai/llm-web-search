"""
core/llm.py — LLM interaction via NVIDIA NIM (OpenAI-compatible API).

No UI framework imports. call_llm() is a generator for streaming; both
clients handle the stream differently (Streamlit: write_stream, Flask: join).
extract_events() returns a plain dict — each client renders it as needed.
"""

import json
import time
from datetime import date
from typing import Generator

from openai import OpenAI

from .config import NVIDIA_API_KEY, NVIDIA_FALLBACK_MODELS, NVIDIA_MODEL
from .prompts import event_system_prompt, system_prompt, query_expansion_prompt

# Event-related keywords used to detect whether a query targets events.
_EVENT_KEYWORDS: frozenset[str] = frozenset({
    "event", "events", "conference", "summit", "meetup", "hackathon",
    "workshop", "seminar", "forum", "expo", "congress", "webinar",
    "festival", "bootcamp", "upcoming", "schedule", "hackaton","agenda","hackatons"
})


def is_event_query(prompt: str) -> bool:
    """Returns True when the prompt is requesting events / schedules.

    Simple keyword intersection — fast and requires no external call.

    Args:
        prompt (str): The user's raw query.

    Returns:
        bool: True if the query appears to be about events.
    """
    return bool(set(prompt.lower().split()) & _EVENT_KEYWORDS)


def _nvidia_client() -> OpenAI:
    """Returns an OpenAI client pointed at the NVIDIA NIM endpoint.

    With stream=True, timeout=45.0 acts as the per-chunk read timeout:
    active streams can run longer than 45s, while stalled/queued backends
    fail fast enough to fail over cleanly within Gunicorn's worker timeout.
    """
    return OpenAI(
        base_url="https://integrate.api.nvidia.com/v1",
        api_key=NVIDIA_API_KEY,
        timeout=45.0,
    )


def _candidate_models() -> list[str]:
    """Returns the ordered, deduplicated list of primary + fallback NVIDIA models."""
    models: list[str] = []
    for m in [NVIDIA_MODEL, *NVIDIA_FALLBACK_MODELS]:
        if m and m not in models:
            models.append(m)
    return models


def _create_completion_with_retry(client: OpenAI, **kwargs):
    """Executes a chat completion with retry backoff for transient connection errors or 5xx."""
    max_retries = 3
    for attempt in range(max_retries):
        try:
            return client.chat.completions.create(**kwargs)
        except Exception as exc:
            err_str = str(exc)
            is_transient = any(msg in err_str for msg in [
                "Connection", "RemoteDisconnected", "timeout", "timed out", 
                "500", "502", "503", "504", "RateLimitError", "429"
            ])
            if attempt < max_retries - 1 and is_transient:
                sleep_secs = 2 * (attempt + 1)
                print(f"NVIDIA API transient error ({err_str}). Retrying in {sleep_secs}s (attempt {attempt + 1}/{max_retries})...")
                time.sleep(sleep_secs)
                continue
            raise


def call_llm(
    prompt: str,
    with_context: bool = True,
    context: str | None = None,
) -> Generator[str, None, None]:
    """Streams an LLM answer via NVIDIA NIM.

    Args:
        prompt (str): The user question.
        with_context (bool): Whether to attach a system prompt + context.
        context (str | None): Pre-assembled context string from the web pipeline.

    Yields:
        str: Token chunks as they arrive from the API.

    Notes:
        Callers that need the full answer as a string can do:
            answer = "".join(call_llm(...))
    """
    if not NVIDIA_API_KEY:
        yield "❌ NVIDIA_API_KEY is not set. Add it to your .env file."
        return

    if with_context:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Context:\n{context}\n\nQuestion: {prompt}"},
        ]
    else:
        messages = [{"role": "user", "content": prompt}]

    last_exc: Exception | None = None
    for idx, model_name in enumerate(_candidate_models()):
        yielded = False
        try:
            response = _nvidia_client().chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.2,
                top_p=0.7,
                max_tokens=1024,
                stream=True,
            )
            for chunk in response:
                if chunk.choices and chunk.choices[0].delta.content is not None:
                    yielded = True
                    yield chunk.choices[0].delta.content
            return
        except Exception as exc:
            last_exc = exc
            if yielded:
                raise
            print(f"LLM stream failed on '{model_name}' ({exc}). Failing over ({idx + 1}/{len(_candidate_models())})...")
            continue

    if last_exc:
        raise last_exc


def extract_events(context: str, prompt: str) -> dict:
    """Extracts structured event data from context using the event system prompt.

    Non-streaming call — the full response must arrive before JSON parsing.
    Returns a safe dict in all cases; never raises.

    Args:
        context (str): Assembled web context (output of build_context_from_crawl).
        prompt (str): The original user query.

    Returns:
        dict: {
            "events": [ <event objects matching the schema in event_system_prompt> ],
            "error":  <str if something went wrong, otherwise absent>
        }
    """
    if not NVIDIA_API_KEY:
        return {"events": [], "error": "NVIDIA_API_KEY is not set."}

    today_str = date.today().isoformat()
    messages = [
        {"role": "system", "content": event_system_prompt},
        {"role": "user", "content": f"Today's date: {today_str}\n\nContext:\n{context}\n\nQuery: {prompt}"},
    ]

    import re

    candidates = _candidate_models()
    last_error = "No candidate models configured."

    for idx, model_name in enumerate(candidates):
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason = None

        try:
            # Use streaming internally to keep the HTTP connection alive and prevent
            # NVIDIA NIM API gateway HTTP 504 timeouts. Disable verbose thinking traces
            # so models emit direct JSON instead of exhausting max_tokens in prose.
            stream = _nvidia_client().chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.1,   # deterministic JSON output
                top_p=0.7,
                max_tokens=6144,   # enough headroom for multi-event bilingual JSON
                stream=True,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            )
            for chunk in stream:
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
                delta = choice.delta
                if getattr(delta, "content", None):
                    content_parts.append(delta.content)
                if getattr(delta, "reasoning_content", None):
                    reasoning_parts.append(delta.reasoning_content)

            content_text = "".join(content_parts).strip()
            reasoning_text = "".join(reasoning_parts).strip()
            raw: str = content_text or (reasoning_text if '"events"' in reasoning_text else "")
            if not raw:
                last_error = f"Model '{model_name}' returned empty content (finish_reason={finish_reason})"
                print(f"Event extractor warning: {last_error}")
                if idx < len(candidates) - 1:
                    print(f"Failing over to next model ({candidates[idx + 1]})...")
                continue

            print(f"Event extractor [{model_name}] raw ({len(raw)} chars): {raw[:200]}")

            # Strip <think>...</think> blocks if a model emits inline thinking tags
            raw_clean = re.sub(r'<think>[\s\S]*?</think>', '', raw).strip()

            # Robustly extract JSON if wrapped in markdown code fences or conversational text
            json_match = re.search(r'\{\s*"events"[\s\S]*\}', raw_clean)
            if not json_match:
                json_match = re.search(r'\{.*\}', raw_clean, re.DOTALL)
            if json_match:
                raw_json = json_match.group(0)
            elif raw_clean.startswith("```"):
                raw_json = raw_clean.split("```")[1]
                if raw_json.startswith("json"):
                    raw_json = raw_json[4:]
                raw_json = raw_json.strip()
            else:
                raw_json = raw_clean

            data = json.loads(raw_json)
            events = data.get("events", [])
            if isinstance(events, list) and len(events) > 1:
                data["events"] = deduplicate_events(events)
            return data

        except json.JSONDecodeError as exc:
            last_error = f"Model '{model_name}' returned invalid JSON: {exc}"
            print(f"JSON parse error on '{model_name}': {exc}")
            if idx < len(candidates) - 1:
                print(f"Failing over to next model ({candidates[idx + 1]})...")
            continue
        except Exception as exc:
            last_error = f"{model_name}: {exc}"
            print(f"Event extraction API error on '{model_name}': {exc}")
            if idx < len(candidates) - 1:
                print(f"Failing over to next model ({candidates[idx + 1]})...")
                time.sleep(1)
            continue

    return {"events": [], "error": f"All models failed. Last error: {last_error}"}

def deduplicate_events(events: list[dict]) -> list[dict]:
    """In-memory deduplication of extracted events within a search response.
    
    Clusters events by normalized core English title and start month/year.
    If duplicates exist, preserves the record with the longest description/highest confidence.
    """
    import re
    seen: dict[str, dict] = {}
    for ev in events:
        title = ev.get("title", "")
        # Extract English part if formatted as [en] ... [fr] ...
        en_part = title.split("[fr]")[0].replace("[en]", "").strip() if "[en]" in title else title
        # Strip marketing slogans, themes, subtitles, and edition suffixes (e.g. "7th Edition", "8ème édition")
        core_title = en_part.split(" - ")[0].split(" — ")[0].split(":")[0].strip().lower()
        core_title = re.sub(r'\b\d+(?:st|nd|rd|th|e|er|re|ème|eme)?\s+[ée]dition\b', '', core_title, flags=re.IGNORECASE)
        core_title = re.sub(r'\s+', ' ', core_title).strip(" -–—")
        # Extract YYYY-MM
        starts_at = ev.get("starts_at_raw", "")
        month_key = starts_at[:7] if len(starts_at) >= 7 else starts_at

        dedup_key = f"{core_title}|{month_key}"

        if dedup_key not in seen:
            seen[dedup_key] = ev
        else:
            existing = seen[dedup_key]
            existing_desc_len = len(existing.get("description") or "")
            new_desc_len = len(ev.get("description") or "")
            if new_desc_len > existing_desc_len or ev.get("confidence", 0) > existing.get("confidence", 0):
                seen[dedup_key] = ev

    return list(seen.values())

from .variants import generate_deterministic_variants

def generate_search_variants(prompt: str) -> list[str]:
    """Generates nuanced subcategory search queries based on the user's prompt.
    
    Uses calibrated deterministic query generation to guarantee:
    - 0ms latency (instant)
    - 0 hallucinated thinking/commentary text
    - Exact geographic & linguistic alignment (Cameroon cities, Central Africa, Online)
    
    Args:
        prompt (str): The original user query.

    Returns:
        list[str]: A list of variant search queries.
    """
    import re
    variants = generate_deterministic_variants(prompt)
    if variants:
        print(f"Generated {len(variants)} search variants for '{prompt}': {variants}")
        return variants

    clean_prompt = re.sub(r'\b(upcoming|latest|current)\b', '', prompt, flags=re.IGNORECASE).strip()
    return [f"{clean_prompt} 2026", f"{clean_prompt} schedule 2026"]
