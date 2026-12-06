from __future__ import annotations

from typing import Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

import requests

from llm_client import _detect_provider

_TIMEOUT = 20
MODEL_FIELDS = {
    "databricks": "DATABRICKS_MODEL_ENDPOINT",
    "azure_openai": "AZURE_OPENAI_DEPLOYMENT",
    "openai": "OPENAI_MODEL",
    "anthropic": "ANTHROPIC_MODEL",
    "gemini": "GEMINI_MODEL",
    "openrouter": "OPENROUTER_MODEL",
    "ollama": "OLLAMA_MODEL",
    "openai_compatible": "LLM_MODEL",
}


class ModelCatalogError(ValueError):
    pass


def _required(env: Mapping[str, str], provider: str, *keys: str) -> list[str]:
    missing = [key for key in keys if not env.get(key, "").strip()]
    if missing:
        raise ModelCatalogError(f"Save the required {provider} settings first: {', '.join(missing)}.")
    return [env[key].strip() for key in keys]


def _get_json(
    url: str,
    provider: str,
    *,
    headers: Optional[dict[str, str]] = None,
    params: Optional[dict[str, str]] = None,
) -> dict:
    try:
        response = requests.get(url, headers=headers, params=params, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise ModelCatalogError(f"Could not reach the {provider} model catalog ({type(exc).__name__}).") from None
    if response.status_code in (401, 403):
        raise ModelCatalogError(f"{provider} rejected the credentials ({response.status_code}). Check the saved settings.")
    if response.status_code == 404:
        raise ModelCatalogError(f"{provider} does not expose a model list at this endpoint. Enter a model name manually.")
    if not response.ok:
        raise ModelCatalogError(f"{provider} model discovery failed (HTTP {response.status_code}).")
    try:
        data = response.json()
    except ValueError:
        raise ModelCatalogError(f"{provider} returned an unreadable model-list response.") from None
    if not isinstance(data, dict):
        raise ModelCatalogError(f"{provider} returned an unexpected model-list response.")
    return data


def _choice(model_id: object, label: object = "") -> Optional[dict[str, str]]:
    model_id = str(model_id or "").strip()
    if not model_id:
        return None
    label = str(label or "").strip()
    return {"id": model_id, "label": label if label and label != model_id else model_id}


def _normalized(choices: list[Optional[dict[str, str]]]) -> list[dict[str, str]]:
    unique = {choice["id"]: choice for choice in choices if choice}
    return sorted(unique.values(), key=lambda choice: (choice["label"].casefold(), choice["id"].casefold()))


def _openai_compatible_models(base_url: str, api_key: str, provider: str) -> list[dict[str, str]]:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    url = f"{base_url.rstrip('/')}/models"
    choices: list[Optional[dict[str, str]]] = []
    params: Optional[dict[str, str]] = None
    cursors: set[str] = set()
    for _ in range(100):
        data = _get_json(url, provider, headers=headers, params=params)
        rows = data.get("data")
        if not isinstance(rows, list):
            raise ModelCatalogError(f"{provider} returned an unexpected model-list response. Enter a model name manually.")
        choices.extend(_choice(row.get("id"), row.get("name")) for row in rows if isinstance(row, dict))
        if not data.get("has_more"):
            break
        cursor = str(data.get("last_id") or (rows[-1].get("id") if rows and isinstance(rows[-1], dict) else ""))
        if not cursor or cursor in cursors:
            break
        cursors.add(cursor)
        params = {"after": cursor}
    return _normalized(choices)


def _gemini_models(api_key: str) -> list[dict[str, str]]:
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    params = {"pageSize": "100"}
    choices: list[Optional[dict[str, str]]] = []
    for _ in range(100):
        data = _get_json(url, "Gemini", headers={"x-goog-api-key": api_key}, params=params)
        for model in data.get("models", []):
            if not isinstance(model, dict):
                continue
            methods = model.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            model_id = model.get("baseModelId") or model.get("name", "").removeprefix("models/")
            choices.append(_choice(model_id, model.get("displayName")))
        token = data.get("nextPageToken")
        if not token:
            break
        params = {"pageSize": "100", "pageToken": str(token)}
    return _normalized(choices)


def _databricks_models(host: str, token: str) -> list[dict[str, str]]:
    url = f"{host.rstrip('/')}/api/2.0/serving-endpoints"
    headers = {"Authorization": f"Bearer {token}"}
    choices: list[Optional[dict[str, str]]] = []
    params: Optional[dict[str, str]] = None
    for _ in range(100):
        data = _get_json(url, "Databricks", headers=headers, params=params)
        for endpoint in data.get("endpoints", []):
            if isinstance(endpoint, dict):
                choices.append(_choice(endpoint.get("name")))
        next_token = data.get("next_page_token")
        if not next_token:
            break
        params = {"page_token": str(next_token)}
    return _normalized(choices)


def _ollama_models(base_url: str) -> list[dict[str, str]]:
    parsed = urlsplit(base_url.rstrip("/"))
    path = parsed.path[:-3] if parsed.path.endswith("/v1") else parsed.path
    api_url = urlunsplit((parsed.scheme, parsed.netloc, f"{path.rstrip('/')}/api/tags", "", ""))
    data = _get_json(api_url, "Ollama")
    return _normalized([
        _choice(model.get("name"))
        for model in data.get("models", [])
        if isinstance(model, dict)
    ])


def list_available_models(env: Mapping[str, str]) -> dict:
    """List models/deployments using saved settings; secrets are never supplied by the browser."""
    configured = (env.get("LLM_PROVIDER") or "").strip().lower()
    if configured in ("", "auto"):
        try:
            provider = _detect_provider(env)
        except EnvironmentError as exc:
            raise ModelCatalogError(str(exc)) from None
    else:
        provider = configured

    if provider not in MODEL_FIELDS:
        raise ModelCatalogError("Choose a language-model provider before loading models.")

    if provider == "azure_openai":
        return {
            "provider": provider,
            "field": MODEL_FIELDS[provider],
            "models": [],
            "message": "Azure OpenAI uses deployments created in your Azure resource. Enter the deployment name manually; this app does not have Azure management-plane access to list deployments.",
        }
    if provider == "databricks":
        host, token = _required(env, "Databricks", "DATABRICKS_HOST", "DATABRICKS_TOKEN")
        models = _databricks_models(host, token)
    elif provider == "gemini":
        (api_key,) = _required(env, "Gemini", "GEMINI_API_KEY")
        models = _gemini_models(api_key)
    elif provider == "anthropic":
        (api_key,) = _required(env, "Anthropic", "ANTHROPIC_API_KEY")
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        params = {"limit": "1000"}
        choices: list[Optional[dict[str, str]]] = []
        cursors: set[str] = set()
        for _ in range(100):
            data = _get_json("https://api.anthropic.com/v1/models", "Anthropic", headers=headers, params=params)
            rows = data.get("data", [])
            choices.extend(
                _choice(model.get("id"), model.get("display_name"))
                for model in rows if isinstance(model, dict)
            )
            if not data.get("has_more"):
                break
            cursor = str(data.get("last_id") or "")
            if not cursor or cursor in cursors:
                break
            cursors.add(cursor)
            params = {"limit": "1000", "after_id": cursor}
        models = _normalized(choices)
    elif provider == "openrouter":
        (api_key,) = _required(env, "OpenRouter", "OPENROUTER_API_KEY")
        headers = {"Authorization": f"Bearer {api_key}"}
        offset = 0
        choices: list[Optional[dict[str, str]]] = []
        for _ in range(100):
            data = _get_json(
                "https://openrouter.ai/api/v1/models", "OpenRouter", headers=headers,
                params={"output_modalities": "text", "limit": "1000", "offset": str(offset)},
            )
            rows = data.get("data", [])
            choices.extend(
                _choice(model.get("id"), model.get("name"))
                for model in rows
                if isinstance(model, dict)
                and (not isinstance(model.get("architecture"), dict)
                     or "text" in model["architecture"].get("output_modalities", []))
            )
            if not (data.get("links") or {}).get("next") or not rows:
                break
            offset += len(rows)
        models = _normalized(choices)
    elif provider == "ollama":
        base_url = env.get("OLLAMA_BASE_URL", "http://localhost:11434/v1").strip()
        models = _ollama_models(base_url)
    elif provider == "openai":
        (api_key,) = _required(env, "OpenAI", "OPENAI_API_KEY")
        base_url = (env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip()
        models = _openai_compatible_models(base_url, api_key, "OpenAI")
    elif provider == "openai_compatible":
        (base_url,) = _required(env, "OpenAI-compatible provider", "LLM_BASE_URL")
        api_key = env.get("LLM_API_KEY", "").strip()
        models = _openai_compatible_models(base_url, api_key, "OpenAI-compatible provider")
    else:
        raise ModelCatalogError(f"Model discovery is not implemented for provider '{provider}'. Enter a model name manually.")

    return {
        "provider": provider,
        "field": MODEL_FIELDS[provider],
        "models": models,
        "message": f"Found {len(models)} available model(s)." if models else "No models were returned. Enter a model name manually.",
    }