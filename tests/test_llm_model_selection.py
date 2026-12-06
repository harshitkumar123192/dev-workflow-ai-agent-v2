import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_client import LLMClient
from settings_store import missing_required


class LLMModelSelectionTests(unittest.TestCase):
    def test_provider_model_selection_precedes_shared_fallback(self) -> None:
        env = {
            "USE_LLM": "true", "LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "key",
            "GEMINI_MODEL": "gemini-selected", "LLM_MODEL": "shared-fallback",
        }
        with patch("llm_client.OpenAI"):
            client = LLMClient(env, quiet=True)

        self.assertEqual(client.model, "gemini-selected")

    def test_shared_model_is_used_when_provider_model_is_blank(self) -> None:
        env = {
            "USE_LLM": "true", "LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "key",
            "LLM_MODEL": "shared-fallback",
        }
        with patch("llm_client.OpenAI"):
            client = LLMClient(env, quiet=True)

        self.assertEqual(client.model, "shared-fallback")

    def test_openai_compatible_settings_can_be_saved_before_model_choice(self) -> None:
        env = {"USE_LLM": "true", "LLM_PROVIDER": "openai_compatible", "LLM_BASE_URL": "https://llm.example/v1"}

        self.assertEqual(missing_required("llm", env), [])

        with self.assertRaisesRegex(EnvironmentError, "LLM_MODEL"):
            LLMClient(env, quiet=True)


if __name__ == "__main__":
    unittest.main()