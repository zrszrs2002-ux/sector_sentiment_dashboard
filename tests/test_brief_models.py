"""Check the production request and attribution without sending news to an API."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.llm_summary import _attempt_brief_models, _brief_credentials, _short_error, generate_llm_brief


class BriefModelsTests(unittest.TestCase):
    def test_project_dotenv_is_scoped_and_does_not_override_process_configuration(self):
        with tempfile.TemporaryDirectory() as folder, patch("src.llm_summary.PROJECT_ROOT", Path(folder)), \
                patch.dict(os.environ, {}, clear=True):
            (Path(folder) / ".env").write_text(
                'OPENAI_API_KEY="dummy-key"\nHTTPS_PROXY=http://localhost:1234\nUNRELATED=ignored\n',
                encoding="utf-8-sig",
            )
            self.assertEqual(_brief_credentials(), ("dummy-key", "http://localhost:1234"))
            self.assertNotIn("UNRELATED", os.environ)
            self.assertNotIn("OPENAI_API_KEY", os.environ)
            os.environ["OPENAI_API_KEY"] = "explicit"
            self.assertEqual(_brief_credentials(), ("explicit", None))

    def test_manual_generation_fails_closed_without_secondary_model_or_template(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}), self.assertRaises(ValueError):
            generate_llm_brief({}, primary_only=True)
        for model, status in [("gpt-5.5", "completed"), ("gpt-6-luna", "incomplete")]:
            client = Mock()
            client.responses.create.return_value = Mock(model=model, status=status)
            with self.assertRaises(ValueError):
                _attempt_brief_models(client, "brief input", primary_only=True)
            self.assertEqual(client.responses.create.call_count, 1)
        self.assertNotIn("dummy-key", _short_error(RuntimeError("invalid key: dummy-key")))

    def test_primary_only_uses_returned_model_snapshot(self):
        client = Mock()
        client.responses.create.return_value = Mock(model="gpt-6-luna-2026-10-01", status="completed")
        result = _attempt_brief_models(client, "brief input", primary_only=True)
        self.assertEqual(result["model_id"], "gpt-6-luna-2026-10-01")

    def test_luna_is_called_first_even_if_not_listed(self):
        client = Mock()
        client.models.list.return_value.data = []
        result = _attempt_brief_models(client, "brief input")
        request = client.responses.create.call_args.kwargs
        self.assertEqual(request["model"], "gpt-6-luna")
        self.assertEqual(request["input"], "brief input")
        self.assertEqual(result["model_id"], "gpt-6-luna")
        self.assertEqual(client.responses.create.call_count, 1)

    def test_retry_and_backup_report_the_model_that_succeeded(self):
        client = Mock()
        client.models.list.return_value.data = []
        limited = RuntimeError("rate limit")
        client.responses.create.side_effect = [limited, limited, Mock()]
        with patch("src.llm_summary.time.sleep") as wait:
            result = _attempt_brief_models(client, "brief input")
        self.assertEqual([call.kwargs["model"] for call in client.responses.create.call_args_list],
                         ["gpt-6-luna", "gpt-6-luna", "gpt-5.5"])
        self.assertEqual(result["model_id"], "gpt-5.5")
        wait.assert_called_once()

    def test_offline_template_is_not_attributed_to_a_model(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            result = generate_llm_brief({})
        self.assertEqual(result["model_id"], "")
        self.assertEqual(result["source"], "Rule template")
