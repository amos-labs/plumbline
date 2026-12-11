import copy
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import proof
from proof import passed_pr_run


class EvidenceTest(unittest.TestCase):
    head, checkout, merge, tree = (c * 40 for c in "1234")
    repo = "example/project"
    runs_key = (f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}"
                "&per_page=20")

    def setUp(self):
        self.pr = dict(number=7, base={"ref": "main"}, head={"sha": self.head, "repo": {"full_name": self.repo}},
                       merge_commit_sha=self.merge, merged_at="2026-01-14T12:00:00Z")
        self.run = dict(id=15, run_attempt=2, path=".github/workflows/ci.yml", head_sha=self.head,
                        head_repository={"full_name": self.repo}, event="pull_request", status="completed", conclusion="failure")
        self.test = dict(name="Full suite", conclusion="success", started_at="2026-01-14T11:40:00Z",
                         completed_at="2026-01-14T11:45:00Z")
        self.marker = dict(name=f"Verified PR 7 checkout {self.checkout}", conclusion="success")
        self.job = dict(id=99, name="tests", conclusion="success", completed_at="2026-01-14T11:50:00Z",
                        html_url="https://example.com/job", steps=[self.test, self.marker])
        self.commit = dict(parents=[{"sha": "base"}, {"sha": self.head}], tree={"sha": self.tree})
        self.jobs = {"jobs": [self.job], "total_count": 1}
        self.api = {
            f"commits/{self.merge}/pulls": [self.pr],
            self.runs_key: {"workflow_runs": [self.run]},
            "actions/runs/15/attempts/2/jobs?per_page=100": self.jobs,
            f"git/commits/{self.checkout}": self.commit,
        }

    def prove(self):
        return passed_pr_run(self.api.__getitem__, self.repo, self.merge, self.tree, "main", "ci.yml", "tests", "Full suite")

    def test_provenance_from_succeeded_job_despite_separate_governance_failure(self):
        receipt = self.prove()
        self.assertEqual(receipt["tested_commit"], self.checkout)
        self.assertEqual(receipt["attempt"], 2)
        self.assertEqual(receipt["job_id"], 99)
        self.assertEqual(receipt["test_seconds"], 300)

    def test_fallback(self):
        for obj, key, value in [
            (self.pr["base"], "ref", "other"), (self.pr["head"]["repo"], "full_name", "fork/project"),
            (self.run, "status", "in_progress"), (self.run, "event", "push"), (self.run, "head_sha", self.merge),
            (self.job, "conclusion", "failure"), (self.job, "completed_at", "2026-01-14T12:01:00Z"),
            (self.jobs, "total_count", 101), (self.job, "steps", [self.test, self.test, self.marker]),
            (self.test, "conclusion", "skipped"), (self.marker, "conclusion", "skipped"),
            (self.marker, "name", f"Verified PR 8 checkout {self.checkout}"),
            (self.commit["tree"], "sha", self.merge), (self.commit, "parents", [{"sha": self.head}]),
        ]:
            with self.subTest(key=key, value=value):
                old = obj[key]
                obj[key] = copy.deepcopy(value)
                try:
                    self.assertIsNone(self.prove())
                finally:
                    obj[key] = old

    def test_skips_cancelled_and_post_merge_runs_before_valid_pre_merge_run(self):
        cancelled = dict(self.run, id=17, run_attempt=1, status="cancelled", conclusion="cancelled")
        in_progress = dict(self.run, id=18, run_attempt=1, status="in_progress", conclusion=None)
        post_merge = dict(self.run, id=19, run_attempt=1, conclusion="failure")
        post_merge_job = dict(self.job, id=100, conclusion="failure",
                              completed_at="2026-01-14T13:00:00Z",
                              html_url="https://example.com/post-merge",
                              steps=[dict(name="Full suite", conclusion="failure",
                                          started_at="2026-01-14T12:50:00Z",
                                          completed_at="2026-01-14T12:55:00Z")])
        self.api["actions/workflows/ci.yml/runs?event=pull_request&head_sha="
                  f"{self.head}&per_page=20"] = {
            "workflow_runs": [cancelled, in_progress, post_merge, self.run]}
        self.api["actions/runs/19/attempts/1/jobs?per_page=100"] = {
            "jobs": [post_merge_job], "total_count": 1}
        receipt = self.prove()
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["run_id"], 15)
        self.assertEqual(receipt["job_id"], 99)
        self.assertEqual(receipt["test_seconds"], 300.0)
        self.assertEqual(receipt["url"], "https://example.com/job")

    def test_head_repository_none_fails_closed(self):
        self.run["head_repository"] = None
        self.assertIsNone(self.prove())

    def test_head_repository_mismatch_fails_closed(self):
        self.run["head_repository"] = {"full_name": "fork/project"}
        self.assertIsNone(self.prove())

    def test_missing_step_timestamps_fail_closed(self):
        for key in ("started_at", "completed_at"):
            with self.subTest(key=key):
                old = self.test.pop(key)
                try:
                    self.assertIsNone(self.prove())
                finally:
                    self.test[key] = old

    def test_missing_job_completed_at_fails_closed(self):
        old = self.job.pop("completed_at")
        try:
            self.assertIsNone(self.prove())
        finally:
            self.job["completed_at"] = old

    def test_fractional_second_offsets_compare_across_timezones(self):
        self.test["started_at"] = "2026-01-14T11:40:00.500+00:00"
        self.test["completed_at"] = "2026-01-14T12:45:00.250+01:00"
        receipt = self.prove()
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["test_seconds"], 299.75)

    def test_negative_clock_skew_rejected(self):
        self.test["started_at"] = "2026-01-14T11:46:00Z"
        self.test["completed_at"] = "2026-01-14T11:45:00Z"
        self.assertIsNone(self.prove())

    def test_unsafe_html_url_rejected(self):
        for url in ["http://example.com/job", "https://example.com/\njob",
                    "https://example.com/job\r\nX-Injected: 1", None]:
            with self.subTest(url=url):
                old = self.job["html_url"]
                self.job["html_url"] = url
                try:
                    self.assertIsNone(self.prove())
                finally:
                    self.job["html_url"] = old


class MainFallbackTest(unittest.TestCase):
    def run_main(self, github_side_effect):
        environment = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF_TYPE": "branch",
                       "GITHUB_REF_NAME": "main", "GITHUB_SHA": "a" * 40,
                       "GITHUB_REPOSITORY": "example/project", "PROOF_WORKFLOW": "ci.yml",
                       "PROOF_JOB": "tests", "PROOF_STEP": "Full suite"}
        with tempfile.TemporaryDirectory() as directory:
            environment["RUNNER_TEMP"] = directory
            output = Path(directory) / "output"
            summary = Path(directory) / "summary"
            output.touch()
            summary.touch()
            environment["GITHUB_OUTPUT"] = str(output)
            environment["GITHUB_STEP_SUMMARY"] = str(summary)
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(proof, "github", side_effect=github_side_effect), \
                    mock.patch.object(subprocess, "check_output",
                                      return_value=f"{'a' * 40} {'b' * 40}\n"):
                proof.main()
            self.assertIn("reuse=false", output.read_text())
            self.assertIn("Run the full suite on this checkout.", summary.read_text())

    def test_main_survives_attribute_error_from_malformed_response(self):
        self.run_main(AttributeError("'str' object has no attribute 'keys'"))
