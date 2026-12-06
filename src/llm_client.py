from __future__ import annotations

import os
from typing import Mapping, Optional, Protocol

from openai import AzureOpenAI, BadRequestError, OpenAI

# Providers that speak the OpenAI chat.completions API share one backend class;
# only Anthropic needs its own SDK.
SUPPORTED_PROVIDERS = (
    "databricks",
    "azure_openai",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "ollama",
    "openai_compatible",
)

# Order used when LLM_PROVIDER is not set: first provider with credentials wins.
_AUTODETECT = (
    ("databricks", ("DATABRICKS_HOST", "DATABRICKS_TOKEN")),
    ("azure_openai", ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY")),
    ("openai", ("OPENAI_API_KEY",)),
    ("anthropic", ("ANTHROPIC_API_KEY",)),
    ("gemini", ("GEMINI_API_KEY",)),
    ("openrouter", ("OPENROUTER_API_KEY",)),
    ("openai_compatible", ("LLM_BASE_URL",)),
)
AUTODETECT_ORDER = _AUTODETECT


class _Backend(Protocol):
    model: str

    def complete(self, prompt: str, max_tokens: int, temperature: float) -> str: ...


def _as_text(content: object) -> str:
    # Some providers return a list of content blocks instead of a string.
    if isinstance(content, list):
        return "".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in content
        ).strip()
    return str(content or "").strip()


class _OpenAIChat:
    def __init__(self, client: OpenAI, model: str) -> None:
        self.client = client
        self.model = model

    def complete(self, prompt: str, max_tokens: int, temperature: float) -> str:
        kwargs: dict = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        # Newer OpenAI models reject max_tokens / temperature; adapt and retry.
        for attempt in range(3):
            try:
                resp = self.client.chat.completions.create(**kwargs)
                break
            except BadRequestError as e:
                msg = str(e)
                changed = False
                if "max_tokens" in kwargs and "max_completion_tokens" in msg:
                    kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
                    changed = True
                if "temperature" in kwargs and "temperature" in msg:
                    kwargs.pop("temperature")
                    changed = True
                if not changed or attempt == 2:
                    raise
        return _as_text(resp.choices[0].message.content)


class _AnthropicChat:
    def __init__(self, api_key: str, model: str) -> None:
        try:
            import anthropic
        except ImportError as e:
            raise ImportError("Anthropic provider needs: pip install anthropic") from e
        self.client = anthropic.Anthropic(api_key=api_key)
        self.model = model

    def complete(self, prompt: str, max_tokens: int, temperature: float) -> str:
        resp = self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            temperature=temperature,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(
            b.text for b in resp.content if getattr(b, "type", "") == "text"
        ).strip()


def _require(provider: str, **values: str) -> None:
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise EnvironmentError(f"LLM_PROVIDER={provider} requires: {', '.join(missing)}")


def _build_backend(provider: str, model_override: str, env_map: Mapping[str, str]) -> _Backend:
    def env(name: str, default: str = "") -> str:
        return env_map.get(name) or default

    if provider == "databricks":
        host, token = env("DATABRICKS_HOST", "").rstrip("/"), env("DATABRICKS_TOKEN", "")
        _require(provider, DATABRICKS_HOST=host, DATABRICKS_TOKEN=token)
        model = env("DATABRICKS_MODEL_ENDPOINT") or model_override or "databricks-claude-sonnet-5"
        return _OpenAIChat(OpenAI(api_key=token, base_url=f"{host}/serving-endpoints"), model)

    if provider == "azure_openai":
        endpoint, key = env("AZURE_OPENAI_ENDPOINT", ""), env("AZURE_OPENAI_API_KEY", "")
        _require(provider, AZURE_OPENAI_ENDPOINT=endpoint)
        kwargs: dict = {
            "azure_endpoint": endpoint,
            "api_version": env("AZURE_OPENAI_API_VERSION", "2024-10-21"),
        }
        if key:
            kwargs["api_key"] = key
        else:
            # No key set: authenticate with Entra ID (az login, managed identity, etc.).
            from azure.identity import DefaultAzureCredential, get_bearer_token_provider

            kwargs["azure_ad_token_provider"] = get_bearer_token_provider(
                DefaultAzureCredential(), "https://cognitiveservices.azure.com/.default"
            )
        model = env("AZURE_OPENAI_DEPLOYMENT") or model_override or "gpt-4o-mini"
        return _OpenAIChat(AzureOpenAI(**kwargs), model)

    if provider == "openai":
        key = env("OPENAI_API_KEY", "")
        _require(provider, OPENAI_API_KEY=key)
        # OpenAI() also honours OPENAI_BASE_URL from the environment.
        return _OpenAIChat(OpenAI(api_key=key), env("OPENAI_MODEL") or model_override or "gpt-4o-mini")

    if provider == "anthropic":
        key = env("ANTHROPIC_API_KEY", "")
        _require(provider, ANTHROPIC_API_KEY=key)
        return _AnthropicChat(key, env("ANTHROPIC_MODEL") or model_override or "claude-sonnet-4-5")

    if provider == "gemini":
        key = env("GEMINI_API_KEY", "")
        _require(provider, GEMINI_API_KEY=key)
        client = OpenAI(
            api_key=key,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        )
        return _OpenAIChat(client, env("GEMINI_MODEL") or model_override or "gemini-3.5-flash")

    if provider == "openrouter":
        key = env("OPENROUTER_API_KEY", "")
        _require(provider, OPENROUTER_API_KEY=key)
        client = OpenAI(api_key=key, base_url="https://openrouter.ai/api/v1")
        return _OpenAIChat(client, env("OPENROUTER_MODEL") or model_override or "openai/gpt-4o-mini")

    if provider == "ollama":
        base_url = env("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        # Ollama ignores the key but the SDK requires a non-empty one.
        return _OpenAIChat(
            OpenAI(api_key="ollama", base_url=base_url),
            env("OLLAMA_MODEL") or model_override or "llama3.1",
        )

    # openai_compatible: vLLM, LM Studio, LiteLLM, Groq, Together, Mistral, DeepSeek, ...
    base_url, model = env("LLM_BASE_URL", ""), model_override
    _require(provider, LLM_BASE_URL=base_url, LLM_MODEL=model)
    return _OpenAIChat(OpenAI(api_key=env("LLM_API_KEY", "") or "none", base_url=base_url), model)


def _detect_provider(env: Mapping[str, str]) -> str:
    for name, required in _AUTODETECT:
        if all(env.get(v) for v in required):
            return name
    raise EnvironmentError(
        "USE_LLM=true but no LLM credentials found. Set LLM_PROVIDER to one of "
        f"{', '.join(SUPPORTED_PROVIDERS)} and the matching variables (see .env.example)."
    )


class LLMClient:
    """Provider-agnostic text completion. Selected via LLM_PROVIDER, or auto-detected."""

    def __init__(self, env: Optional[Mapping[str, str]] = None, quiet: bool = False) -> None:
        env = env if env is not None else os.environ
        self.use_llm = (env.get("USE_LLM") or "false").lower() == "true"
        self.provider = "none"
        self.model = ""
        self._backend: Optional[_Backend] = None

        if not self.use_llm:
            return

        provider = (env.get("LLM_PROVIDER") or "").strip().lower() or _detect_provider(env)
        if provider not in SUPPORTED_PROVIDERS:
            raise EnvironmentError(
                f"Unsupported LLM_PROVIDER '{provider}'. Choose one of: {', '.join(SUPPORTED_PROVIDERS)}"
            )
        self._backend = _build_backend(provider, env.get("LLM_MODEL") or "", env)
        self.provider = provider
        self.model = self._backend.model
        if not quiet:
            print(f"[LLM] Using {self.provider}: {self.model}")

    @property
    def available(self) -> bool:
        return self._backend is not None

    def complete(self, prompt: str, max_tokens: int = 1000, temperature: float = 0.0) -> str:
        if self._backend is None:
            raise RuntimeError("LLM not configured (set USE_LLM=true and provider credentials).")
        return self._backend.complete(prompt, max_tokens, temperature)
