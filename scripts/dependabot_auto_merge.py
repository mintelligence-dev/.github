#!/usr/bin/env python3
"""Merge at most one low-risk Dependabot PR in a repository.

Every rule is checked in code. Anything that does not clearly pass is left for a person.
Uses the GitHub CLI for API calls (GH_TOKEN) and only the standard library.

  dependabot_auto_merge.py OWNER/REPO [--built "examples/a tools/b"] [--merge] [--pr N]

Without --merge it only reports.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

BOT = "dependabot[bot]"
HOLD_LABEL = "hold"
LOCKFILES = {"package-lock.json", "pnpm-lock.yaml"}
# Raising eve raises the minimum eve that users of the extensions need: a maintainer decides.
NEVER = {"eve"}
SAFE_UPDATES = {"version-update:semver-minor", "version-update:semver-patch"}
OK_CONCLUSIONS = {"success", "skipped", "neutral"}


def gh(path, *args):
    out = subprocess.run(["gh", "api", path, *args], capture_output=True, text=True)
    if out.returncode:
        raise RuntimeError(f"gh api {path}: {out.stderr.strip()}")
    return json.loads(out.stdout) if out.stdout.strip() else None


def pages(path, key=None):
    items, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        data = gh(f"{path}{sep}per_page=100&page={page}")
        batch = data[key] if key else data
        items += batch
        if len(batch) < 100:
            return items
        page += 1


def read_json(repo, path, ref):
    out = subprocess.run(
        ["gh", "api", f"repos/{repo}/contents/{path}?ref={ref}", "-H", "Accept: application/vnd.github.raw"],
        capture_output=True, text=True)
    if out.returncode:
        raise RuntimeError(f"cannot read {path} at {ref}")
    return json.loads(out.stdout)


def parse_updates(message):
    """The 'updated-dependencies' block Dependabot writes in its signed commit message."""
    updates = []
    for block in re.split(r"^- dependency-name: ", message, flags=re.M)[1:]:
        def field(name):
            m = re.search(rf"^  {name}: (.+)$", block, flags=re.M)
            return m.group(1).strip().strip("\"'") if m else ""
        updates.append({"name": block.splitlines()[0].strip().strip("\"'"),
                        "version": field("dependency-version"), "type": field("update-type")})
    return updates


def check_updates(updates):
    if not updates:
        return ["no update metadata in the commit message"]
    why = []
    for u in updates:
        if u["name"] in NEVER:
            why.append(f"updates {u['name']}")
        elif u["type"] not in SAFE_UPDATES:
            why.append(f"{u['name']} is not marked as a minor or patch update")
        elif u["version"].startswith("0.") and u["type"].endswith("minor"):
            why.append(f"{u['name']} is a 0.x minor update, which may be breaking")
    return why


def check_manifest(path, old, new, built):
    """package.json: a published package may change only its devDependencies."""
    changed = {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}
    if not (old.get("private") is True and new.get("private") is True):
        extra = changed - {"devDependencies"}
        return [f"{path}: changes {', '.join(sorted(extra))} of a published package"] if extra else []
    extra = changed - {"dependencies", "devDependencies"}
    if extra:
        return [f"{path}: changes {', '.join(sorted(extra))}"]
    folder = os.path.dirname(path)
    covered = folder == "" or folder.startswith("packages/") or any(
        folder == b or folder.startswith(b + "/") for b in built)
    return [] if covered else [f"{path}: CI does not build this folder"]


def check_files(repo, pr, built):
    why = []
    head = pr["head"]["sha"]
    base = gh(f"repos/{repo}/compare/{pr['base']['sha']}...{head}")["merge_base_commit"]["sha"]
    for f in pages(f"repos/{repo}/pulls/{pr['number']}/files"):
        path, name = f["filename"], os.path.basename(f["filename"])
        folder = os.path.dirname(path)
        if f["status"] != "modified":
            why.append(f"{path}: file {f['status']}")
        elif name == "package.json":
            why += check_manifest(path, read_json(repo, path, base), read_json(repo, path, head), built)
        elif name in LOCKFILES:
            if folder and folder not in built:
                why.append(f"{path}: CI does not build this folder")
        else:
            why.append(f"{path}: not a package manifest or lockfile")
    return why


def check_ci(repo, sha):
    runs = pages(f"repos/{repo}/commits/{sha}/check-runs", "check_runs")
    bad = sorted({r["name"] for r in runs if r["status"] != "completed" or r["conclusion"] not in OK_CONCLUSIONS})
    if bad:
        return [f"checks not green: {', '.join(bad)}"]
    if not any(r["conclusion"] == "success" for r in runs):
        return ["no successful check"]
    return []


def check_main(repo, branch):
    """The latest ci.yml run on the newest commit must be green.

    Other checks on main do not test the code: this workflow's own job and Dependabot's update jobs.
    """
    sha = gh(f"repos/{repo}/commits/{branch}")["sha"]
    runs = gh(f"repos/{repo}/actions/workflows/ci.yml/runs?branch={branch}&head_sha={sha}&per_page=1")["workflow_runs"]
    if not runs:
        return ["CI has not run on the newest commit"]
    if runs[0]["conclusion"] != "success":
        return [f"CI is {runs[0]['conclusion'] or runs[0]['status']}"]
    return []


def get_pr(repo, number, tries=6, wait=5):
    """GitHub works out 'mergeable' in the background and answers null until it is done."""
    for attempt in range(tries):
        pr = gh(f"repos/{repo}/pulls/{number}")
        if pr["mergeable"] is not None or pr["state"] != "open":
            break
        if attempt < tries - 1:
            time.sleep(wait)
    return pr


def evaluate(repo, number, built, min_age):
    pr = get_pr(repo, number)
    default = pr["base"]["repo"]["default_branch"]
    why = []
    if pr["user"]["login"] != BOT or (pr["head"]["repo"] or {}).get("full_name") != repo:
        return pr, ["not a Dependabot PR from this repository"]
    if pr["draft"] or pr["base"]["ref"] != default:
        why.append(f"draft, or not into {default}")
    if any(label["name"] == HOLD_LABEL for label in pr["labels"]):
        why.append(f"has the '{HOLD_LABEL}' label")
    if pr["mergeable"] is not True:
        why.append("not mergeable, or GitHub has not worked it out yet")
    commits = pages(f"repos/{repo}/pulls/{number}/commits")
    if any((c["author"] or {}).get("login") != BOT or not c["commit"]["verification"]["verified"] for c in commits):
        why.append("has a commit that is not a signed Dependabot commit")
    pushed = max(datetime.fromisoformat(c["commit"]["committer"]["date"].replace("Z", "+00:00")) for c in commits)
    if datetime.now(timezone.utc) - pushed < timedelta(days=min_age):
        why.append(f"newer than {min_age} days")
    why += check_updates([u for c in commits for u in parse_updates(c["commit"]["message"])])
    why += check_files(repo, pr, built)
    why += check_ci(repo, pr["head"]["sha"])
    return pr, why


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("--built", default="", help="app folders that CI builds")
    ap.add_argument("--min-age", type=int, default=3, help="days since the last push")
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--pr", type=int, action="append")
    a = ap.parse_args()
    built = a.built.split()

    lines, ready = [], []
    numbers = a.pr or [p["number"] for p in pages(f"repos/{a.repo}/pulls?state=open&sort=created&direction=asc")
                       if p["user"]["login"] == BOT]
    for n in numbers:
        try:
            pr, why = evaluate(a.repo, n, built, a.min_age)
        except (RuntimeError, KeyError, ValueError) as e:   # unsure means no
            lines.append(f"| #{n} | leave | could not check: {e} |")
            continue
        if not why:
            ready.append(pr)
        lines.append(f"| #{n} {pr['title'].replace('|', '/')} | {'LOW RISK' if not why else 'leave'} | {'; '.join(why) or 'all rules pass'} |")

    result = "Nothing to merge."
    if ready:
        pr = ready[0]
        main_ci = check_main(a.repo, pr["base"]["repo"]["default_branch"])
        if main_ci:
            result = f"#{pr['number']} qualifies, but main is not healthy ({main_ci[0]})."
        elif not a.merge:
            result = f"Dry run: would merge #{pr['number']}."
        else:
            # 'sha' makes GitHub refuse if the branch moved after the checks above.
            gh(f"repos/{a.repo}/pulls/{pr['number']}/merge", "-X", "PUT",
               "-f", "merge_method=merge", "-f", f"sha={pr['head']['sha']}")
            result = f"Merged #{pr['number']}."
            if os.environ.get("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                    f.write("merged=true\n")
    text = f"### {a.repo}\n\n**{result}**\n"
    if lines:
        text += "\n| PR | Result | Why |\n|---|---|---|\n" + "\n".join(lines) + "\n"
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text)


if __name__ == "__main__":
    sys.exit(main())
