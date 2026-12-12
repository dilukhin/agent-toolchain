from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import check_routerai_anomalies as guard


class Anomalies(unittest.TestCase):
    def setUp(self):
        self.old = {"models": {f"a/{i}": {"pricing": {
            "prompt": "0.00001", "completion": "0.00002", "input_cache_read": "0.000001",
        }} for i in range(100)}}
        self.policy = {"models": {"a/0": {}, "a/1": {}}}
        self.new = copy.deepcopy(self.old)

    def evaluate(self):
        return guard.assess(self.old, self.new, self.policy)

    def test_unchanged_small_price_change_and_large_increase_or_decrease(self):
        self.assertEqual(self.evaluate()[0], "ok")
        for value, level in [("0.000011", "ok"), ("0.00002", "warning"),
                             ("0.0002", "blocking"), ("0.0000005", "blocking")]:
            self.new["models"]["a/0"]["pricing"]["prompt"] = value
            result, report = self.evaluate()
            self.assertEqual(result, level)
            if value == "0.00002":
                self.assertIn("a/0 | prompt | изменение цены | 10 | 20 | 10 | +100.00%", report)

    def test_cache_ratio_absolute_delta_and_zero(self):
        prices = self.new["models"]["a/0"]["pricing"]
        for value, level in [("0.000045", "warning"), ("0.0001", "blocking"), ("0", "warning")]:
            prices["input_cache_read"] = value
            self.assertEqual(self.evaluate()[0], level)
        self.old["models"]["a/0"]["pricing"]["input_cache_read"] = "0"
        prices["input_cache_read"] = "0.000001"
        self.assertIn("переход через ноль", self.evaluate()[1])
        for models in (self.old, self.new):
            models["models"]["a/0"]["pricing"]["input_cache_read"] = "0.000001"
        self.old["models"]["a/0"]["pricing"]["completion"] = "0.005"
        for value, level in [("0.00525", "warning"), ("0.009", "blocking")]:
            prices["completion"] = value
            self.assertEqual(self.evaluate()[0], level)

    def test_mixed_missing_and_incomplete_counts_each_model_once(self):
        del self.new["models"]["a/0"]
        self.assertEqual(self.evaluate()[0], "warning")
        del self.new["models"]["a/1"]["pricing"]["completion"]
        result, report = self.evaluate()
        self.assertEqual(result, "blocking")
        self.assertIn("отсутствуют 1, с неполной ценой 1", report)
        self.assertIn("из них новых 2", report)

    def test_one_missing_model_in_a_small_sample_is_only_a_warning(self):
        old = {"models": {k: self.old["models"][k] for k in self.policy["models"]}}
        new = {"models": {"a/1": old["models"]["a/1"]}}
        self.assertEqual(guard.assess(old, new, self.policy)[0], "warning")

    def test_mass_disappearance_or_zero_prices(self):
        for model in self.policy["models"]:
            self.new["models"][model]["pricing"]["prompt"] = "0"
        self.assertEqual(self.evaluate()[0], "blocking")
        for model in self.policy["models"]:
            del self.new["models"][model]
        self.assertEqual(self.evaluate()[0], "blocking")

    def test_mass_loss_outside_manual_selection_and_drop_boundaries(self):
        for prices_only in (True, False):
            self.new = copy.deepcopy(self.old)
            for i in range(1, 11):
                key = f"a/{100-i}"
                if prices_only:
                    del self.new["models"][key]["pricing"]
                else:
                    del self.new["models"][key]
                self.assertEqual(self.evaluate()[0], "ok" if i < 3 else "warning" if i < 10 else "blocking")

    def test_cli_blocks_before_publication_without_dumping_source(self):
        with tempfile.TemporaryDirectory() as d, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            paths = [Path(d) / name for name in ("main", "candidate", "policy")]
            self.new["models"]["a/0"]["name"] = "PRIVATE_PAYLOAD"
            self.new["models"]["a/0"]["pricing"]["prompt"] = "0.00002"
            for path, obj in zip(paths, (self.old, self.new, self.policy)):
                path.write_text(json.dumps(obj), encoding="utf-8")
            args = list(map(str, paths))
            self.assertEqual(guard.main(args), 0)
            self.new["models"]["a/0"]["pricing"]["prompt"] = "1"
            paths[1].write_text(json.dumps(self.new), encoding="utf-8")
            self.assertEqual(guard.main(args), 1)
            paths[0].write_text("{}", encoding="utf-8")
            self.assertEqual(guard.main(args), 2)
            self.assertNotIn("PRIVATE_PAYLOAD", out.getvalue())
        workflow = (ROOT / ".github/workflows/routerai_catalog.yml").read_text(encoding="utf-8")
        self.assertIn("git show origin/main:templates/routerai_catalog.generated.json", workflow)
        self.assertIn('tee -a "$GITHUB_STEP_SUMMARY"', workflow)
        self.assertLess(workflow.index("id: anomalies"), workflow.index("git push origin"))
        self.assertLess(workflow.index("id: anomalies"), workflow.index("id: prices"))
        self.assertIn('phase="catalog-anomalies"', workflow)
