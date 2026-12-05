"""Find the context of a configured deployment without sending chat content."""

from http.client import HTTPException
from threading import Lock
from time import monotonic
from urllib.parse import quote, urlsplit

from .agent import completion_address, request_headers
from .context_window import DEFAULT_CONTEXT_WINDOW, DEFAULT_RESPONSE_RESERVE, MAX_CONTEXT_WINDOW, context_profile
from .http import json_http


# Hosted model specifications: https://docs.z.ai/guides/vlm/glm-5.3-flash
# and https://docs.z.ai/guides/llm/{model}. The API's deployment limit wins.
ZAI_WINDOWS = {
    "glm-4.6": 200_000, "glm-5": 200_000, "glm-5.1": 200_000,
    "glm-5.2": 1_000_000, "glm-5.3": 1_000_000, "glm-5.3-flash": 1_000_000,
    "glm-5.3-flashx": 1_000_000, "glm-5.3-flashx-legal": 1_000_000,
}


def window_mode(profile):
    mode = profile.get("context_mode")
    if mode is None:
        # 1.0.4 wrote 65536 even when the user never set a window.
        return "auto" if profile.get("context_window", DEFAULT_CONTEXT_WINDOW) == DEFAULT_CONTEXT_WINDOW else "manual"
    if mode not in ("auto", "manual"):
        raise ValueError("Выберите автоматическое или ручное определение окна.")
    return mode


def profile_diagnostics(profile):
    # The hostname identifies the provider without retaining URL path, query or credentials.
    return {"model": profile["model"], "provider": urlsplit(profile.get("url", "")).hostname,
            "context_mode": window_mode(profile), "context_source": profile.get("context_source"), **context_profile(profile)}


def metadata_window(data, model):
    records = data.get("data", data) if isinstance(data, dict) else data
    if not isinstance(records, list):
        records = [records]
    for record in records:
        if not isinstance(record, dict) or record.get("id") != model:
            continue
        values = [record.get(k) for k in ("max_model_len", "context_length", "context_window", "max_context_length")]
        route = record.get("top_provider")
        if isinstance(route, dict):
            values.append(route.get("context_length"))
        valid = [v for v in values if type(v) is int and 256 <= v <= MAX_CONTEXT_WINDOW]
        if valid:
            return min(valid)


def discover(base, model, headers):
    endpoints = [base + "/models"]
    # OpenRouter's detail endpoint uses singular /model and a two-part slug.
    if all(part not in ("", ".", "..") for part in model.split("/")):
        if base == "https://openrouter.ai/api/v1":
            endpoints.insert(0, base + "/model/" + quote(model, safe="/"))
        else:
            endpoints.append(base + "/models/" + quote(model, safe=""))
    for url in endpoints:
        try:
            data = json_http(url, headers=headers, timeout=3, max_bytes=8 * 1024 * 1024)
        except (OSError, ValueError, HTTPException):
            continue
        if window := metadata_window(data, model):
            return window, "provider"
    if base in ("https://api.z.ai/api/paas/v4", "https://api.z.ai/api/coding/paas/v4"):
        if window := ZAI_WINDOWS.get(model.lower()):
            return window, "catalog"
    return DEFAULT_CONTEXT_WINDOW, "fallback"


class ModelWindows:
    def __init__(self):
        self.cache = {}
        self.lock = Lock()

    def resolve(self, profile, refresh=False):
        mode = window_mode(profile)
        if mode == "manual":
            return {**profile, **context_profile(profile), "context_mode": mode, "context_source": "manual"}
        base = completion_address(profile).removesuffix("/chat/completions")
        model = profile["model"]
        identity = (base, model, profile.get("key", ""))
        preset = profile.get("preset", "custom")
        with self.lock:
            entry = self.cache.get(preset)
            if refresh or not entry or entry[0] != identity or entry[1] <= monotonic():
                headers = {**request_headers(profile), "Accept": "application/json"}
                window, source = discover(base, model, headers)
                ttl = 3600 if source == "provider" else 300
                self.cache[preset] = identity, monotonic() + ttl, window, source
            else:
                _, _, window, source = entry
        result = {**profile, "context_mode": mode, "context_source": source, "context_window": window}
        reserve = result.get("response_reserve", DEFAULT_RESPONSE_RESERVE)
        if type(reserve) is int and reserve >= window:
            result["response_reserve"] = window // 8
        return {**result, **context_profile(result)}
