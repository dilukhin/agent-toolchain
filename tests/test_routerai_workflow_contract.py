from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / ".github" / "workflows" / "routerai_catalog.yml"
WATCHDOG = ROOT / ".github" / "workflows" / "routerai_watchdog.yml"


class RouterAiWorkflowContractTests(unittest.TestCase):
    def test_existing_candidate_resumes_pr_and_validation_without_new_push(self) -> None:
        text = CATALOG.read_text(encoding="utf-8")
        self.assertIn("run-name: RouterAI catalog refresh contract-v1", text)
        self.assertEqual(text.count("if: steps.commit.outputs.candidate_required == '1'"), 1)
        self.assertNotIn("if: steps.commit.outputs.push_required == '1'", text)
        self.assertIn("Published RouterAI candidate read-back mismatch", text)
        self.assertIn("existing_run_id=", text)
        self.assertIn(r'.status == \"completed\" and .conclusion == \"success\"', text)
        self.assertIn(".databaseId > $before_max", text)

    def test_publication_keeps_exact_branch_even_without_config_diff(self) -> None:
        text = CATALOG.read_text(encoding="utf-8")
        self.assertIn('--write --prices-output', text)
        self.assertLess(text.index('candidate_required=0'), text.index('git push origin'))
        self.assertIn('target_ref="$BRANCH"', text)
        self.assertIn('check_jobs "$existing_run_id"', text)
        self.assertIn('check_jobs "$run_id"', text)
        self.assertIn('validation_evidence(GitHub(', text)
        self.assertIn('--validation-run "${{ steps.validation.outputs.run_id }}"', text)
        self.assertIn('PRICES_OUTCOME: ${{ steps.prices.outcome }}', text)
        self.assertIn('phase="publish-prices"', text)

    def test_price_ceiling_keeps_catalog_checks_but_forbids_price_publication(self) -> None:
        text = CATALOG.read_text(encoding="utf-8")
        refresh = text.split("        id: refresh\n")[1].split("        id: anomalies")[0]
        self.assertIn("--keep-catalog-on-price-ceiling || rc=$?", refresh)
        self.assertIn('0) echo "prices=ready"', refresh)
        self.assertIn('3) echo "prices=over-ceiling"', refresh)
        self.assertIn('*) exit "$rc"', refresh)
        self.assertIn("id: prices\n        if: steps.refresh.outputs.prices == 'ready'", text)
        self.assertIn("PRICE_BUILD: ${{ steps.refresh.outputs.prices }}", text)
        self.assertIn('elif [[ "$PRICE_BUILD" == "over-ceiling" ]]; then\n            status="failed"', text)
        self.assertIn('code="price-ceiling"', text)

    def test_full_success_requires_status_publication(self) -> None:
        text = CATALOG.read_text(encoding="utf-8")
        self.assertIn("name: Confirm complete RouterAI refresh", text)
        self.assertIn('STATUS_RESULT: ${{ needs.publish-status.result }}', text)
        self.assertIn('ATTEMPT_STATUS: ${{ needs.refresh.outputs.attempt_status }}', text)
        self.assertIn('cmp "$status_out" "$RUNNER_TEMP/routerai-status-readback.json"', text)
        self.assertLess(text.index("Publish managed status branch"), text.index("Update RouterAI PR summary"))

    def test_delayed_pr_view_never_repeats_creation_or_accepts_another_sha(self) -> None:
        text = CATALOG.read_text(encoding="utf-8")
        step = text.split("        id: pr\n")[1].split("        id: validation")[0]
        before, retry = step.split("for delay in 0 2 5 10 20")
        self.assertIn("gh pr create", before)
        self.assertNotIn("gh pr create", retry)
        self.assertIn("gh pr view", retry)
        self.assertIn('if [[ "$verified" != "$candidate_sha" ]]', retry)
        self.assertLess(retry.index("exit 4"), retry.index("number=$number"))

    def test_delayed_issue_visibility_retries_only_reads(self) -> None:
        text = WATCHDOG.read_text(encoding="utf-8")
        write, verify = text.split("      - name: Verify issue reconciliation by read-back")
        self.assertEqual(write.count('gh api --method "$method"'), 1)
        self.assertIn('for delay in 0 2 5 10 20', verify)
        self.assertEqual(verify.count('gh api'), 1)
        self.assertIn('gh api --method GET', verify)
        self.assertIn('"$actual" == "$expected"', verify)
        self.assertIn('exit 3', verify)

    def test_watchdog_is_independent_and_narrowly_privileged(self) -> None:
        text = WATCHDOG.read_text(encoding="utf-8")
        self.assertIn("workflow_run:", text)
        self.assertIn("schedule:", text)
        self.assertIn("actions: read", text)
        self.assertIn("issues: write", text)
        self.assertNotIn("contents: write", text)
        self.assertIn("--paginate --slurp", text)
        self.assertIn("routerai_operational_watchdog.py", text)
        self.assertIn("Verify issue reconciliation by read-back", text)
        self.assertIn("verifying actual state by read-back", text)


if __name__ == "__main__":
    unittest.main()
