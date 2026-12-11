"""Find the completed PR test job for the exact tree checked out on a push."""
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote


def github(path):
    response = subprocess.run(
        ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"],
        capture_output=True, text=True, check=True, timeout=20,
    )
    return json.loads(response.stdout)


def timestamp(value):
    """Parse an ISO-8601 API timestamp, failing closed to None when unusable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def safe_url(value):
    """Accept only an https URL without newline or control characters."""
    return (isinstance(value, str) and value.startswith("https://")
            and not any(ord(char) < 0x20 or ord(char) == 0x7F for char in value))


def passed_pr_run(api, repository, sha, tree, branch, workflow, job_name, test_step):
    matches = [
        pr for pr in api(f"commits/{sha}/pulls")
        if pr["merged_at"] and pr["merge_commit_sha"] == sha
        and pr["base"]["ref"] == branch and pr["head"]["repo"]
        and pr["head"]["repo"]["full_name"] == repository
    ]
    if len(matches) != 1:
        return None
    pr = matches[0]
    merged_at = timestamp(pr["merged_at"])
    if merged_at is None:
        return None
    head = pr["head"]["sha"]
    runs = api(f"actions/workflows/{quote(workflow, safe='')}/runs?event=pull_request&head_sha={head}&per_page=20")["workflow_runs"]
    for run in runs:
        head_repository = run.get("head_repository")
        if not head_repository or head_repository.get("full_name") != repository:
            return None
        if (run.get("status") != "completed" or run.get("conclusion") not in ("success", "failure")
                or run.get("event") != "pull_request" or run.get("head_sha") != head):
            continue
        listing = api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
        if listing["total_count"] != len(listing["jobs"]):
            return None
        suites = [job for job in listing["jobs"] if job["name"] == job_name]
        if len(suites) != 1:
            return None
        job = suites[0]
        completed = timestamp(job.get("completed_at"))
        if completed is None:
            return None
        if completed > merged_at:
            continue  # post-merge run on head_sha; ignore it even if its job failed
        if job["conclusion"] != "success":
            return None
        tests = [step for step in job["steps"] if step["name"] == test_step]
        if len(tests) != 1 or tests[0]["conclusion"] != "success":
            return None
        started = timestamp(tests[0].get("started_at"))
        finished = timestamp(tests[0].get("completed_at"))
        if started is None or finished is None:
            return None
        duration = (finished - started).total_seconds()
        if duration < 0:
            return None
        pattern = rf"Verified PR {pr['number']} checkout ([0-9a-f]{{40}})"
        tested = [m[1] for step in job["steps"] if step["conclusion"] == "success"
                  and (m := re.fullmatch(pattern, step["name"]))]
        if len(tested) != 1:
            return None
        commit = api(f"git/commits/{tested[0]}")
        parents = commit["parents"]
        if len(parents) != 2 or parents[1]["sha"] != head or commit["tree"]["sha"] != tree:
            return None
        if not safe_url(job.get("html_url")):
            return None
        return dict(schema="plumbline.test-proof.v1", repository=repository, pr=pr["number"],
                    workflow=run["path"], run_id=run["id"], attempt=run["run_attempt"],
                    job=job_name, job_id=job["id"], url=job["html_url"], test_step=test_step,
                    test_seconds=duration, head=head, tested_commit=tested[0],
                    tree=tree, merged_commit=sha)
    return None


def main():
    proof = None
    env = os.environ
    if env["GITHUB_EVENT_NAME"] == "push" and env["GITHUB_REF_TYPE"] == "branch":
        try:
            checkout, tree = subprocess.check_output(
                ["git", "rev-parse", "HEAD", "HEAD^{tree}"], text=True).split()
            if checkout == env["GITHUB_SHA"]:
                proof = passed_pr_run(github, env["GITHUB_REPOSITORY"], checkout, tree,
                                      env["GITHUB_REF_NAME"], env["PROOF_WORKFLOW"],
                                      env["PROOF_JOB"], env["PROOF_STEP"])
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
                AttributeError) as error:
            print(f"PR test evidence unavailable ({type(error).__name__}).")
    with open(env["GITHUB_OUTPUT"], "a") as output:
        if proof:
            directory = Path(tempfile.mkdtemp(dir=env["RUNNER_TEMP"]))
            receipt = directory / "test-proof.json"
            receipt.write_text(json.dumps(proof, indent=2) + "\n")
            print(f"receipt={receipt}", file=output)
        print(f"reuse={'true' if proof else 'false'}", file=output)
    message = (f"Reused [PR test job]({proof['url']}) for Git tree `{proof['tree']}`."
               if proof else "Run the full suite on this checkout.")
    with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(message, file=summary)


if __name__ == "__main__":
    main()
