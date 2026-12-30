"""Reuse only a proven push qualification for an identical same-repository PR tree."""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path


def qualified_push(runs, *, head_sha, branch, workflow):
    matching = [
        r for r in runs
        if r["head_sha"] == head_sha
        and r["head_branch"] == branch
        and r["path"] == workflow
        and r["event"] == "push"
    ]
    if not matching:
        return False
    latest = max(matching, key=lambda r: (r["id"], r.get("run_attempt", 1)))
    return latest["status"] == "completed" and latest["conclusion"] == "success"


def command(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def can_reuse(event, repository, workflow):
    pr = event["pull_request"]
    head = pr["head"]
    if head["repo"]["full_name"] != repository:
        return False
    sha = head["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return False
    # The PR checkout is a synthetic merge commit. Same head SHA alone
    # is insufficient: compare the actual checked-out tree to the push tree.
    if command("git", "rev-parse", "HEAD^{tree}") != command(
        "git", "rev-parse", f"{sha}^{{tree}}"
    ):
        return False
    data = json.loads(command(
        "gh", "api",
        f"repos/{repository}/actions/runs?head_sha={sha}&event=push&per_page=100"
    ))
    return qualified_push(data["workflow_runs"], head_sha=sha,
                          branch=head["ref"], workflow=workflow)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow", required=True)
    args = parser.parse_args()
    reuse = False
    try:
        if os.environ.get("GITHUB_EVENT_NAME") == "pull_request":
            event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
            reuse = can_reuse(event, os.environ["GITHUB_REPOSITORY"], args.workflow)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        # No evidence, no reuse; let the full tests run instead.
        print(f"Push qualification cannot be reused: {type(error).__name__}")
    print("Reuse green push of identical tree" if reuse else "Run full qualification")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"reuse={str(reuse).lower()}\n")


if __name__ == "__main__":
    main()
