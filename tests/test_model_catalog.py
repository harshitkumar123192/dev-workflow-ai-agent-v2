import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from model_catalog import ModelCatalogError, list_available_models


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code
        self.ok = status_code < 400

    def json(self) -> dict:
        return self.payload


class ModelCatalogTests(unittest.TestCase):
    @patch("model_catalog.requests.get")
    def test_openai_models_use_saved_key_and_normalize_catalog(self, get):
        get.return_value = FakeResponse({"data": [{"id": "gpt-z"}, {"id": "gpt-a"}]})

        result = list_available_models({"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "private-key"})

        self.assertEqual([model["id"] for model in result["models"]], ["gpt-a", "gpt-z"])
        self.assertEqual(result["field"], "OPENAI_MODEL")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer private-key")
        self.assertNotIn("private-key", get.call_args.args[0])

    @patch("model_catalog.requests.get")
    def test_openai_compatible_catalog_follows_cursor_pages(self, get):
        get.side_effect = [
            FakeResponse({"data": [{"id": "first"}], "has_more": True, "last_id": "first"}),
            FakeResponse({"data": [{"id": "second"}], "has_more": False}),
        ]

        result = list_available_models({
            "LLM_PROVIDER": "openai_compatible", "LLM_BASE_URL": "https://llm.example/v1",
        })

        self.assertEqual([model["id"] for model in result["models"]], ["first", "second"])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs["params"], {"after": "first"})

    @patch("model_catalog.requests.get")
    def test_gemini_lists_only_generate_content_models(self, get):
        get.return_value = FakeResponse({"models": [
            {"name": "models/gemini-chat", "baseModelId": "gemini-chat", "displayName": "Gemini Chat", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/embed-only", "supportedGenerationMethods": ["embedContent"]},
        ]})

        result = list_available_models({"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "private-key"})

        self.assertEqual(result["models"], [{"id": "gemini-chat", "label": "Gemini Chat"}])
        self.assertEqual(get.call_args.kwargs["headers"]["x-goog-api-key"], "private-key")
        self.assertNotIn("private-key", get.call_args.args[0])

    @patch("model_catalog.requests.get")
    def test_databricks_lists_serving_endpoint_names(self, get):
        get.return_value = FakeResponse({"endpoints": [{"name": "chat-prod"}, {"name": "chat-dev"}]})

        result = list_available_models({
            "LLM_PROVIDER": "databricks", "DATABRICKS_HOST": "https://workspace.example",
            "DATABRICKS_TOKEN": "private-token",
        })

        self.assertEqual([model["id"] for model in result["models"]], ["chat-dev", "chat-prod"])
        self.assertEqual(get.call_args.args[0], "https://workspace.example/api/2.0/serving-endpoints")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer private-token")

    @patch("model_catalog.requests.get")
    def test_anthropic_uses_display_names(self, get):
        get.return_value = FakeResponse({"data": [{"id": "claude-model", "display_name": "Claude Model"}]})

        result = list_available_models({"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "private-key"})

        self.assertEqual(result["models"], [{"id": "claude-model", "label": "Claude Model"}])
        self.assertEqual(get.call_args.kwargs["headers"]["anthropic-version"], "2023-06-01")

    @patch("model_catalog.requests.get")
    def test_openrouter_filters_non_text_models(self, get):
        get.return_value = FakeResponse({"data": [
            {"id": "provider/chat", "name": "Chat", "architecture": {"output_modalities": ["text"]}},
            {"id": "provider/image", "name": "Image", "architecture": {"output_modalities": ["image"]}},
        ]})

        result = list_available_models({"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "private-key"})

        self.assertEqual(result["models"], [{"id": "provider/chat", "label": "Chat"}])
        self.assertEqual(get.call_args.kwargs["params"]["output_modalities"], "text")

    @patch("model_catalog.requests.get")
    def test_ollama_uses_native_local_model_endpoint(self, get):
        get.return_value = FakeResponse({"models": [{"name": "llama3"}, {"name": "qwen"}]})

        result = list_available_models({"LLM_PROVIDER": "ollama", "OLLAMA_BASE_URL": "http://localhost:11434/v1"})

        self.assertEqual([model["id"] for model in result["models"]], ["llama3", "qwen"])
        self.assertEqual(get.call_args.args[0], "http://localhost:11434/api/tags")

    @patch("model_catalog.requests.get")
    def test_openai_compatible_uses_configured_catalog_url(self, get):
        get.return_value = FakeResponse({"data": [{"id": "custom-model"}]})

        result = list_available_models({
            "LLM_PROVIDER": "openai_compatible", "LLM_BASE_URL": "https://llm.example/v1",
            "LLM_API_KEY": "private-key",
        })

        self.assertEqual(result["models"], [{"id": "custom-model", "label": "custom-model"}])
        self.assertEqual(get.call_args.args[0], "https://llm.example/v1/models")

    @patch("model_catalog.requests.get")
    def test_authentication_failure_does_not_echo_provider_response(self, get):
        get.return_value = FakeResponse({"error": "private-key leaked by provider"}, status_code=401)

        with self.assertRaisesRegex(ModelCatalogError, "rejected the credentials") as raised:
            list_available_models({"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "private-key"})

        self.assertNotIn("private-key", str(raised.exception))

    def test_azure_openai_explains_manual_deployment_entry(self):
        result = list_available_models({"LLM_PROVIDER": "azure_openai", "AZURE_OPENAI_ENDPOINT": "https://resource.example"})

        self.assertEqual(result["models"], [])
        self.assertEqual(result["field"], "AZURE_OPENAI_DEPLOYMENT")
        self.assertIn("Enter the deployment name manually", result["message"])


if __name__ == "__main__":
    unittest.main()