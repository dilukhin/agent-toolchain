from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import setup_model_advice as advice

MODEL = "openai/gpt-6.2-sol"
NEXT = "openai/gpt-6.3-sol"
OPTIONS = {"plan": {"current": MODEL, "candidate": NEXT}}


class AdviceTests(unittest.TestCase):
    def test_closed_without_tty_or_fresh_verified_catalog(self):
        with mock.patch.object(advice, "_request") as send, \
                mock.patch.object(advice, "_interactive", return_value=False) as interactive, \
                mock.patch.object(advice.catalog, "_read") as read:
            with self.assertRaises(ValueError):
                advice.advise(Path(), MODEL, {}, mock.Mock())
            read.assert_not_called()
            interactive.return_value = True
            for record in [None, {"checked": time.time() - 86401}, {"checked": time.time() + 7200},
                           {"checked": time.time(), "available": [NEXT]}]:
                read.return_value = record
                with self.assertRaises(ValueError):
                    advice.advise(Path(), MODEL, {"plan": MODEL}, mock.Mock())
            send.assert_not_called()

    def test_untrusted_response_is_data_only(self):
        item = {"role": "plan", "model": NEXT, "reason": "Тест"}
        invalid = [dict(item, role="build"), dict(item, model="other/model"),
                   dict(item, role=[]), dict(item, reason="bad\x1b[0m"),
                   dict(item, reason="line\nnext"), dict(item, command="apply")]
        for data in ([entry] for entry in invalid):
            with self.assertRaises(ValueError):
                advice._parse(json.dumps({"proposals": data}), OPTIONS)
        for raw in ['{"proposals":[],"proposals":[]}', '[]', 'not json', None, 'a'*4097,
                    '{"proposals":[],"tools":[]}', json.dumps({"proposals": [item, item]})]:
            with self.assertRaises(ValueError):
                advice._parse(raw, OPTIONS)

    def test_no_direct_fallback_on_proxy_or_version_error(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(advice.catalog, "checked_command", side_effect=OSError("secret")) as cmd, \
                mock.patch.object(advice, "server") as server:
            with self.assertRaises(ValueError) as raised:
                advice._request(Path(), MODEL, OPTIONS, mock.Mock())
            self.assertNotIn("secret", str(raised.exception))
            cmd.side_effect = None
            cmd.return_value = contextlib.nullcontext((["verified"], "2.5.1", {}))
            with self.assertRaises(ValueError):
                advice._request(Path(), MODEL, OPTIONS, mock.Mock())
            server.assert_not_called()

    def test_no_prompt_on_missing_models_plugins_or_changed_state(self):
        models = [{"providerID": "openai", "id": m.split("/")[1], "enabled": True,
                   "settings": {"apiKey": "must-not-be-sent"}} for m in [MODEL, NEXT]]
        with mock.patch.object(time, "monotonic", side_effect=[0, 20]):
            api = mock.Mock(return_value={"data": models[:1]})
            with self.assertRaises(ValueError):
                advice._generate(api, Path(), MODEL, OPTIONS, mock.Mock())
            self.assertEqual(api.call_count, 1)
        for plugins in [[], [{"source": {"type": "custom"}}]]:
            api = mock.Mock(side_effect=[{"data": models}, {"data": plugins}])
            with self.assertRaises(ValueError):
                advice._generate(api, Path(), MODEL, OPTIONS, mock.Mock(side_effect=ValueError()))
            self.assertEqual(api.call_count, 2)
        api = mock.Mock(side_effect=[{"data": models}, {"data": []}, {"data": {"text": "OK"}}])
        self.assertEqual(advice._generate(api, Path(), MODEL, OPTIONS, mock.Mock()), "OK")
        url, data = api.call_args.args
        self.assertEqual(url, "/api/experimental/generate/text")
        self.assertEqual(data["model"], {"providerID": "openai", "id": "gpt-6.2-sol"})
        self.assertNotIn("must-not-be-sent", str(data))
        self.assertEqual(set(data), {"model", "prompt"})
