import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_official_docs as checker
import mimo_audio_common as common


class MiMoDocCheckTests(unittest.TestCase):
    def test_no_models_skips_credentials_and_model_requests(self):
        with patch.object(checker, "check_docs", return_value=([], {"tts": {}})) as docs, patch.object(
            checker, "resolve_api_key", return_value="mock-only",
        ) as key, patch.object(checker, "resolve_base_url") as base_url, patch.object(
            checker, "list_models", return_value=["mock-model"],
        ) as models, patch.object(checker, "DocCache", return_value=Mock()), patch.object(
            sys, "argv", ["check_official_docs.py", "--no-models", "--format", "json"],
        ), redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(checker.main(), 0)
        docs.assert_called_once()
        key.assert_not_called()
        base_url.assert_not_called()
        models.assert_not_called()
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["remote_models"], [])
        self.assertEqual(report["extracted"], {"tts": {}})

    def test_cli_fail_on_critical(self):
        for severity, expected in (("WARNING", 0), ("critical", 1)):
            with self.subTest(severity=severity), patch.object(
                checker, "run_check", return_value=([{
                    "severity": severity, "section": "docs", "message": "test issue",
                }], {}, []),
            ), patch.object(
                sys, "argv", ["check_official_docs.py", "--fail-on", "critical"],
            ), redirect_stdout(io.StringIO()):
                self.assertEqual(checker.main(), expected)

    def test_missing_dotenv_loader_is_not_silent(self):
        with patch.dict(sys.modules, {"dotenv": None}), patch.object(
            Path, "is_file", return_value=True,
        ), self.assertWarnsRegex(RuntimeWarning, "python-dotenv.*not installed"):
            common._load_skill_env()
