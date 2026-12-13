"""Gemini LLM client for SelfGraph extraction and answer generation.

One model for every arm (extraction, RAG answering, graph answering) so the
comparison is same-text, same-LLM: gemini-2.5-flash, temperature 0.

Responses are cached on disk (eval/llm_cache.json, committed) keyed by a
hash of model + system + user prompt, so `make eval` reruns deterministically
without re-calling the API. Delete the cache file to force fresh calls.

Credentials: GEMINI_API_KEY / GOOGLE_API_KEY from the environment if set;
otherwise the local Muse connector surrogate injects the stored key (the
script never sees it). No key is ever printed or written to the cache.

Cost accounting uses Google's published standard-tier prices for
gemini-2.5-flash: $0.30 per 1M input tokens, $2.50 per 1M output tokens
(ai.google.dev/gemini-api/docs/pricing, checked December 2026; note Google
routes gemini-2.5-flash requests to gemini-3.5-flash-lite at the same rates
since 1 December 2026).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MODEL = "gemini-2.5-flash"
PRICE_INPUT_PER_1M = 0.30
PRICE_OUTPUT_PER_1M = 2.50
PRICE_SOURCE = ("Google Gemini API pricing page (ai.google.dev/gemini-api/docs/pricing), "
                "standard tier, checked December 2026")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE = ROOT / "eval" / "llm_cache.json"


def cost_usd(usage: dict) -> float:
    return (usage.get("input_tokens", 0) * PRICE_INPUT_PER_1M
            + usage.get("output_tokens", 0) * PRICE_OUTPUT_PER_1M) / 1_000_000


class GeminiError(RuntimeError):
    pass


class GeminiClient:
    """Sync + async (SelfGraph LLMClient protocol) Gemini access with cache."""

    def __init__(self, model: str = MODEL, cache_path: Path = DEFAULT_CACHE):
        self.model = model
        self.cache_path = Path(cache_path)
        self._lock = threading.Lock()
        self._cache: dict = {}
        if self.cache_path.exists():
            self._cache = json.loads(self.cache_path.read_text())
        self.calls_made = 0
        self.calls_cached = 0

    # -- cache -----------------------------------------------------------
    def _key(self, system: str, user: str) -> str:
        raw = f"{self.model}\n{system}\n{user}".encode()
        return hashlib.sha256(raw).hexdigest()

    def _save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._cache, indent=1, sort_keys=True) + "\n")
        tmp.replace(self.cache_path)

    # -- transport -------------------------------------------------------
    def _call_api(self, system: str, user: str) -> tuple[str, dict]:
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{self.model}:generateContent")
        body = json.dumps({
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }).encode()
        last_err = None
        for attempt in range(8):
            req = urllib.request.Request(url, data=body, method="POST")
            req.add_header("Content-Type", "application/json")
            api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            if api_key:
                req.add_header("x-goog-api-key", api_key)
            else:
                try:
                    import sys
                    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
                    from dynamic_credentials import add_surrogate_to_request
                    add_surrogate_to_request(
                        req, "custom.google-gemini",
                        allowed_hosts=["generativelanguage.googleapis.com"])
                except Exception as exc:  # no key anywhere
                    raise GeminiError(
                        "No GEMINI_API_KEY in environment and no local "
                        f"connector credential available ({exc})") from exc
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    data = json.loads(resp.read().decode())
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                meta = data.get("usageMetadata", {})
                usage = {
                    "input_tokens": meta.get("promptTokenCount", 0),
                    "output_tokens": meta.get("candidatesTokenCount", 0)
                    + meta.get("thoughtsTokenCount", 0),
                }
                return text, usage
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                last_err = GeminiError(f"HTTP {e.code} from Gemini: {detail}")
                if e.code not in (429, 500, 502, 503, 504):
                    raise last_err from e
            except Exception as e:  # network hiccup: retry
                last_err = GeminiError(f"Gemini call failed: {e}")
            time.sleep(min(2 ** attempt * 5, 90))
        raise last_err

    # -- public sync API -------------------------------------------------
    def generate_text(self, system: str, user: str) -> dict:
        """Return {text, usage, latency_s, cached, cost_usd}."""
        key = self._key(system, user)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            self.calls_cached += 1
            return {**hit, "cached": True, "cost_usd": cost_usd(hit["usage"])}
        t0 = time.time()
        text, usage = self._call_api(system, user)
        latency = time.time() - t0
        entry = {"model": self.model, "system": system, "user": user,
                 "text": text, "usage": usage, "latency_s": round(latency, 3)}
        with self._lock:
            self._cache[key] = entry
            self._save_cache()
        self.calls_made += 1
        return {**entry, "cached": False, "cost_usd": cost_usd(usage)}

    # -- SelfGraph LLMClient protocol ------------------------------------
    async def generate(self, *, system: str, user: str, output):
        """Structured extraction: prompt for JSON matching `output` schema."""
        schema = json.dumps(output.model_json_schema())
        full_system = (
            system + "\n\nReply with a single JSON object only, no markdown, "
            f"matching this JSON schema exactly:\n{schema}")
        result = await asyncio.to_thread(self.generate_text, full_system, user)
        text = result["text"].strip()
        if text.startswith("```"):
            text = text.strip("`")
            text = text[text.find("{"):]
        try:
            return output.model_validate_json(text)
        except Exception:
            # One repair attempt: hand the model its own output + the error.
            repair_user = (f"Your previous reply did not validate:\n{text}\n\n"
                           f"Original request:\n{user}\n\nReply again with "
                           "only a valid JSON object matching the schema.")
            retry = await asyncio.to_thread(
                self.generate_text, full_system, repair_user)
            return output.model_validate_json(retry["text"].strip())
