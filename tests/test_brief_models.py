"""Check the production request and attribution without sending news to an API."""

import unittest
from unittest.mock import Mock, patch

from src.llm_summary import _attempt_brief_models, generate_llm_brief


class BriefModelsTests(unittest.TestCase):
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
