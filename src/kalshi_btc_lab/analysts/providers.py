"""Three small REST adapters with fixed endpoints. No tools, redirects, proxies or fallbacks.

`send` never raises and never returns or logs an error body. It separates confirmed
failures, which may be retried once, from ambiguous ones, which must not be resent.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re
import time

import httpx

from .catalog import MODELS

MAX_REPLY = 512_000
MAX_SECONDS = 240
ENDPOINTS = {
    "openai": "https://api.openai.com/v1/responses",
    "anthropic": "https://api.anthropic.com/v1/messages",
    "google": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
}


@dataclass(frozen=True)
class Reply:
    kind: str  # answer, retry, failed, unknown or withheld. Withheld means nothing was sent.
    reason: str | None = None
    text: str | None = None
    version: str | None = None  # Set only after it was confirmed to be the requested model.
    usage: dict | None = None
    http: int | None = None
    retry_after: int | None = None
    latency_ms: int = 0
    free: bool = False  # The provider refused the request before running the model.


def body(model, instructions, assignment, schema, max_output, reasoning):
    """Build the provider's own request format around one identical assignment.

    Each sheet is sent once a day, so a cache write would cost extra and never pay off. OpenAI and
    Google may write one on their own unless told not to. Anthropic writes one only on request.
    """
    provider = MODELS[model].provider
    if provider == "openai":
        # Explicit mode without any breakpoint means no cache is read or written.
        data = dict(model=model, instructions=instructions, input=assignment, max_output_tokens=max_output, store=False,
                    prompt_cache_options=dict(mode="explicit"),
                    text=dict(format=dict(type="json_schema", name="analyst_answer", strict=True, schema=schema)))
        if reasoning:
            data["reasoning"] = dict(effort=reasoning)
    elif provider == "anthropic":
        data = dict(model=model, system=instructions, max_tokens=max_output,
                    messages=[dict(role="user", content=assignment)],
                    output_config=dict(format=dict(type="json_schema", schema=schema)))
        if reasoning:
            data["output_config"]["effort"] = reasoning
    else:
        config = dict(maxOutputTokens=max_output, candidateCount=1, responseMimeType="application/json",
                      responseJsonSchema=schema)
        if reasoning:
            config["thinkingConfig"] = dict(thinkingLevel=reasoning)
        data = dict(systemInstruction=dict(parts=[dict(text=instructions)]),
                    contents=[dict(role="user", parts=[dict(text=assignment)])], cacheControl=dict(mode="OFF"),
                    generationConfig=config)
    return json.dumps(data, separators=(",", ":")).encode()


def _headers(provider, key):
    auth = {"openai": {"Authorization": "Bearer " + key},
            "anthropic": {"x-api-key": key, "anthropic-version": "2023-06-01"},
            "google": {"x-goog-api-key": key}}[provider]
    return {"Content-Type": "application/json", "Accept": "application/json", "Accept-Encoding": "identity",
            "User-Agent": "practice-analyst/1", **auth}


def _count(data, key):
    """A required count. A missing or malformed one makes the whole charge unknown."""
    value = data[key]
    if type(value) is not int or not 0 <= value <= 10**8:
        raise ValueError("Bad usage")
    return value


def _optional(data, key):
    """A category providers leave out or set to null when it does not apply."""
    return 0 if data.get(key) is None else _count(data, key)


def _google_output(use, prompt):
    """Thinking is billed as output, so the visible answer alone is not a complete count."""
    parts = _optional(use, "candidatesTokenCount") + _optional(use, "thoughtsTokenCount")
    if use.get("totalTokenCount") is None:
        if use.get("candidatesTokenCount") is None or use.get("thoughtsTokenCount") is None:
            raise ValueError("Bad usage")
        return parts
    total = _count(use, "totalTokenCount")
    if total < prompt + parts:
        raise ValueError("Bad usage")
    return total - prompt


def _usage(provider, data):
    """Normalize billable categories. Return None unless input and output are both confirmed."""
    try:
        if provider == "openai":
            use = data["usage"]
            detail = use.get("input_tokens_details") or {}
            cached, write = _optional(detail, "cached_tokens"), _optional(detail, "cache_write_tokens")
            total, output = _count(use, "input_tokens"), _count(use, "output_tokens")
        elif provider == "anthropic":
            use = data["usage"]
            cached, write = _optional(use, "cache_read_input_tokens"), _optional(use, "cache_creation_input_tokens")
            total, output = _count(use, "input_tokens") + cached, _count(use, "output_tokens")
        else:
            use = data["usageMetadata"]
            cached, write = _optional(use, "cachedContentTokenCount"), 0
            total = _count(use, "promptTokenCount")
            output = _google_output(use, total)
        if not total or cached > total:
            return None
        return dict(input=total - cached, cached=cached, cache_write=write, output=output)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _content(provider, data):
    """Return (answer text, failure reason)."""
    if provider == "openai":
        if data.get("status") == "incomplete":
            return None, "The answer hit the output limit"
        parts = [p for item in data["output"] if item.get("type") == "message" for p in item["content"]]
        if any(p.get("type") == "refusal" for p in parts):
            return None, "The model declined the assignment"
        text = "".join(p["text"] for p in parts if p.get("type") == "output_text")
        return (text, None) if data.get("status") == "completed" and text else (None, "The reply was incomplete")
    if provider == "anthropic":
        stop = data.get("stop_reason")
        text = "".join(p["text"] for p in data["content"] if p.get("type") == "text")
        limits = {"max_tokens": "The answer hit the output limit", "refusal": "The model declined the assignment"}
    else:
        if not data.get("candidates"):
            return None, "The model declined the assignment"
        first = data["candidates"][0]
        stop = first.get("finishReason")
        text = "".join(p.get("text", "") for p in (first.get("content") or {}).get("parts", []) if not p.get("thought"))
        limits = {"MAX_TOKENS": "The answer hit the output limit", "SAFETY": "The model declined the assignment"}
    if stop in ("end_turn", "STOP") and text:
        return text, None
    return None, limits.get(stop, "The reply was incomplete")


# A release tag on the exact requested ID. Words such as mini or lite name a different model.
RELEASE = r"(?:-(?:\d{2,8}|preview|stable|v\d{1,3}))+"


def is_release(requested, reported):
    """Could this be another name for the requested model, and never another analyst?"""
    return reported not in MODELS and bool(re.fullmatch(re.escape(requested) + RELEASE, reported, re.ASCII))


def _same_model(requested, reported, accepted):
    """Accept the exact ID, its dated snapshots, or a release tag the operator reviewed."""
    if reported == requested:
        return True
    dated = re.escape(requested) + r"(-\d{4}-\d{2}-\d{2}|-\d{8})"
    return is_release(requested, reported) and (reported in accepted or bool(re.fullmatch(dated, reported, re.ASCII)))


def read_reply(model, raw, accepted=()):
    """Parse a complete successful response."""
    provider = MODELS[model].provider
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Not an object")
    except (ValueError, RecursionError):
        return Reply("failed", "The reply was not readable")
    usage = _usage(provider, data)
    version = data.get("modelVersion" if provider == "google" else "model")
    if not isinstance(version, str) or not re.fullmatch(r"[\w./-]{1,80}", version, re.ASCII):
        return Reply("failed", "The reply did not name its model", usage=usage)
    version = version.removeprefix("models/")
    if not _same_model(model, version, accepted):
        # The other name belongs to the provider, not to this analyst's history. Do not keep it.
        return Reply("failed", "A different model answered", usage=usage)
    try:
        text, problem = _content(provider, data)
    except (KeyError, TypeError, AttributeError, IndexError):
        text, problem = None, "The reply was not readable"
    return Reply("failed" if problem else "answer", problem, text, version, usage)


def _refusal(provider, status, headers):
    # Only a rate limit or Anthropic's own overload code confirms that no work was done.
    # A plain 503 can come from a gateway after the model already ran.
    if status == 429 or (status == 529 and provider == "anthropic"):
        after = headers.get("retry-after", "")
        return Reply("retry", "The provider was busy", retry_after=int(after) if re.fullmatch(r"\d{1,6}", after) else None, free=True)
    if status in (401, 403):
        return Reply("failed", "The provider refused the credential", free=True)
    if status == 404:
        return Reply("failed", "This model is not available to the account", free=True)
    if 300 <= status < 400:
        return Reply("failed", "The provider tried to redirect the request", free=True)
    if 400 <= status < 500 and status not in (408, 409):
        return Reply("failed", "The provider rejected the request", free=True)
    return Reply("unknown", "The provider failed without confirming the outcome")


def send(model, key, content, *, accepted=(), seconds=MAX_SECONDS, transport=None):
    provider = MODELS[model].provider
    started = time.monotonic()
    status = None

    def finish(reply):
        return replace(reply, http=status, latency_ms=round(1000 * (time.monotonic() - started)))
    try:
        timeout = httpx.Timeout(connect=10, read=seconds, write=30, pool=10)
        with httpx.Client(transport=transport, follow_redirects=False, trust_env=False, timeout=timeout) as client:
            with client.stream("POST", ENDPOINTS[provider].format(model=model), content=content,
                               headers=_headers(provider, key)) as response:
                status = response.status_code
                if status != 200:
                    return finish(_refusal(provider, status, response.headers))
                if response.headers.get("content-encoding", "identity") != "identity":
                    return finish(Reply("unknown", "The reply used an unexpected encoding"))
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw += chunk
                    if len(raw) > MAX_REPLY or time.monotonic() - started > seconds:
                        return finish(Reply("unknown", "The reply was too large or too slow"))
        return finish(read_reply(model, bytes(raw), accepted))
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        # No connection was made, so the request cannot have been processed.
        return finish(Reply("retry", "The provider could not be reached", free=True))
    except Exception:  # noqa: BLE001 - Any other failure is ambiguous. Provider text must not escape.
        return finish(Reply("unknown", "The connection ended before a complete reply"))
