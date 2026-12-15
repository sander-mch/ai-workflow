#!/usr/bin/env python3
"""Collects the facts behind a todo list: GitHub PRs, local branches, Jira tickets, Orca bot items and own notes.

Read-only towards all of them. It writes only its own snapshots, to tell what changed since the last day.
Settings: ~/.claude/todo/config.json (see SKILL.md). A source that fails is named, never shown as empty.
"""
import concurrent.futures
import datetime as dt
import fnmatch
import json
import pathlib
import re
import shutil
import subprocess
import sys

HOME = pathlib.Path.home() / ".claude/todo"
CONFIG = HOME / "config.json"
NOTES = HOME / "notes.md"
SNAPSHOTS = HOME / "snapshots"
SNAPSHOTS_KEPT = 14
BRANCH_MAX_AGE_DAYS = 30
DEFAULT_JQL = (
    'assignee = currentUser() AND statusCategory != Done AND updated >= -21d ORDER BY priority DESC, updated DESC'
)
PR_FIELDS = (
    "number,url,title,body,author,isDraft,createdAt,headRefName,baseRefName,mergeable,additions,deletions,"
    "reviewDecision,reviewRequests,reviews,comments,commits,statusCheckRollup"
)

NOW = dt.datetime.now(dt.timezone.utc)
TODAY = dt.date.today().isoformat()
problems = []


def run(args, cwd=None):
    done = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=90)
    if done.returncode != 0:
        raise RuntimeError(" ".join((done.stderr or done.stdout).split())[:200])
    return done.stdout


def source(name, read):
    """Reads one source. A failure is reported and gives None, so it can't be mistaken for "nothing there"."""
    try:
        return read()
    except Exception as error:  # one broken source must not hide the others
        problems.append(f"{name}: {error}")
        return None


def keys_in(*texts):
    return {f"{prefix.upper()}-{number}" for text in texts
            for prefix, number in re.findall(r"\b([a-z]{2,10})[-_ ](\d{2,6})\b", text or "", re.I)}


def days(iso):
    return (NOW - dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))).days


def short(repo):
    return repo.split("/")[-1]


def pr_name(pr):
    return f"{short(pr['repo'])} #{pr['number']}"


def pull_requests(repo, search):
    """Open PRs matching a search. Details are read per PR: GitHub refuses them all in one query."""
    numbers = [str(pr["number"]) for pr in json.loads(run(
        ["gh", "pr", "list", "-R", repo, "--state", "open", "--limit", "60", "--search", search, "--json", "number"]))]
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        return list(pool.map(lambda number: pull_request(repo, number), numbers))


def pull_request(repo, number):
    asked = run(["gh", "api", f"repos/{repo}/issues/{number}/timeline", "--paginate", "--jq",
                 '.[] | select(.event == "review_requested") | [.requested_reviewer.login // .requested_team.name, .created_at] | @tsv'])
    return dict(json.loads(run(["gh", "pr", "view", number, "-R", repo, "--json", PR_FIELDS])), repo=repo,
                asked=dict(line.split("\t") for line in asked.splitlines()))  # a later request overwrites an earlier one


def ending(repos, name):
    """How a PR left the list."""
    repo_name, number = name.split(" #")
    repo = next(full for full in repos if short(full) == repo_name)
    state = json.loads(run(["gh", "pr", "view", number, "-R", repo, "--json", "state"]))["state"]
    return {"MERGED": "merged", "CLOSED": "closed without merging"}.get(state, "still open, no longer on this list")


def ticket_facts(keys, tickets):
    return [f"{key} is {tickets[key]['priority']}, {tickets[key]['status']}" + (" (TICKET FINISHED)" if tickets[key]["finished"] else "") for key in sorted(keys) if key in tickets]


def describe(pr, me, tickets):
    failing = [check.get("name") or check.get("context") for check in pr["statusCheckRollup"] or []
               if (check.get("conclusion") or check.get("state")) == "FAILURE"]
    reviewers = [reviewer.get("login") or reviewer.get("name") for reviewer in pr["reviewRequests"]]
    reviewers = [f"{name} (asked {days(pr['asked'][name])}d ago)" if name in pr["asked"] else name for name in reviewers]
    activity = [(review["author"]["login"], review["state"].lower(), review["submittedAt"])
                for review in pr["reviews"] if review.get("author") and review.get("submittedAt")]
    activity += [(comment["author"]["login"], "comment", comment["createdAt"]) for comment in pr["comments"] if comment.get("author")]
    activity = sorted((item for item in activity if not re.search(r"sonar|\bbot\b", item[0], re.I)), key=lambda item: item[2])
    my_last = max((when for who, _, when in activity if who == me), default=None)
    last_commit = max((commit["committedDate"] for commit in pr["commits"]), default="")

    parts = [
        f"[{pr_name(pr)}]({pr['url']}) {pr['title']}",
        f"by {pr['author']['login']}, opened {days(pr['createdAt'])}d ago, +{pr['additions']}/-{pr['deletions']}",
        f"into {pr['baseRefName']}",
        f"waiting for review by: {', '.join(reviewers) or 'nobody'}",
    ]
    parts += ticket_facts(keys_in(pr["title"], pr["headRefName"]), tickets)
    if pr["isDraft"]:
        parts.append("draft")
    if pr["reviewDecision"] in ("APPROVED", "CHANGES_REQUESTED"):
        parts.append(pr["reviewDecision"].lower().replace("_", " "))
    if pr["mergeable"] == "CONFLICTING":
        parts.append("merge conflict")
    if failing:
        parts.append(f"failing: {', '.join(failing)}")
    if activity:
        who, what, when = activity[-1]
        parts.append(f"last activity: {who}, {what}, {days(when)}d ago")
    if pr["author"]["login"] != me and my_last and last_commit > my_last:
        parts.append("NEW COMMITS since your last review or comment")
    return " | ".join(parts)


def local_branches(repo, path, prefix, ignored, history):
    """Own recent branches with commits that never had a PR."""
    out = run(["git", "for-each-ref", f"refs/heads/{prefix}", "--format=%(refname:short)|%(committerdate:iso-strict)|%(subject)"], cwd=path)
    with_pr = {pr["headRefName"].lower() for pr in history if pr["repo"] == repo}
    found = []
    for line in filter(None, out.split("\n")):
        name, when, subject = line.split("|", 2)
        if days(when) > BRANCH_MAX_AGE_DAYS or name.lower() in with_pr or any(fnmatch.fnmatch(name, pattern) for pattern in ignored):
            continue
        if "+" not in run(["git", "cherry", "origin/HEAD", name], cwd=path):
            continue
        pushed = bool(run(["git", "for-each-ref", f"refs/remotes/origin/{name}"], cwd=path))
        parts = [f"{short(repo)} {name}", subject, f"{days(when)}d old", "pushed" if pushed else "only on this computer"]
        if run(["git", "log", "origin/HEAD", "-1", "--format=%h", "--fixed-strings", f"--grep={subject}"], cwd=path):
            parts.append("CHECK: the default branch already has a commit with this title")
        same_ticket = [f"{pr_name(pr)} {pr['state'].lower()}" for pr in history if keys_in(name) & keys_in(pr["title"], pr["headRefName"])]
        if same_ticket:
            parts.append(f"same ticket already has: {', '.join(same_ticket)}")
        found.append({"name": f"{short(repo)} {name}", "title": subject, "keys": keys_in(name), "line": " | ".join(parts)})
    return found


def jira(jql):
    issues = json.loads(run(["orca", "jira", "search", jql, "--limit", "60", "--json"]))["result"]
    return [{"key": issue["key"], "url": issue["url"], "status": issue["status"]["name"], "finished": issue["status"].get("categoryKey") == "done", "priority": (issue.get("priority") or {}).get("name", "-"),
             "title": issue["title"], "type": issue["issueType"]["name"]} for issue in issues]


def bot_items(bot):
    items = json.loads(run(["orca", "bot", "item", "list", "--bot", bot, "--json"]))["result"]["items"]
    lines = []
    for item in items:
        if item["status"] in ("done", "canceled"):
            continue
        question = item.get("question")
        question = " ".join(str(question.get("text") if isinstance(question, dict) else question or "").split())
        lines.append({"title": item["title"], "line": f"{item['status']} | {item['title']}" + (f" | asks: {question[:250]}" if question else "")})
    return lines


def changes_since(before, now, repos):
    lines = []
    for name, label in (("reviews", "review"), ("mine", "own PR"), ("branches", "local work"), ("tickets", "ticket")):
        old, new = before.get(name), now[name]
        if old is None or new is None:
            continue
        lines += [f"new {label}: {key} {value}" for key, value in new.items() if key not in old]
        for key, value in old.items():
            if key not in new:
                how = source(f"how {key} ended", lambda: ending(repos, key)) if name in ("reviews", "mine") else None
                lines.append(f"gone {label}: {key} {value}" + (f" ({how})" if how else ""))
            elif name == "tickets" and new[key] != value:
                lines.append(f"ticket {key}: {value} -> {new[key]}")
    return lines


def section(title, lines):
    print(f"\n## {title}")
    if lines is None:
        print("COULD NOT READ")
    else:
        print("\n".join(f"- {line}" for line in lines) or "none")


def main():
    if not CONFIG.exists():
        sys.exit(f"NO CONFIG: {CONFIG} does not exist. Set it up first, see 'First use' in SKILL.md.")
    config = json.loads(CONFIG.read_text())
    repos = {repo: pathlib.Path(path).expanduser() for repo, path in config["repos"].items()}
    review_repos = config.get("review_repos", list(repos))
    has_orca = shutil.which("orca") is not None
    me = run(["gh", "api", "user", "--jq", ".login"]).strip()

    def prs(where, search):
        return [pr for repo in where for pr in pull_requests(repo, search)]

    to_review = source("review requests", lambda: prs(review_repos, f"review-requested:{me}"))
    reviewed = source("PRs you reviewed", lambda: prs(review_repos, f"reviewed-by:{me} -author:{me} -review-requested:{me}"))
    unassigned = source("PRs without a reviewer", lambda: [
        pr for pr in prs(review_repos, f"review:none draft:false -author:{me}") if not pr["reviewRequests"]])
    mine = source("your own PRs", lambda: prs(repos, f"author:{me}"))
    history = source("your PR history", lambda: [dict(pr, repo=repo) for repo in repos for pr in json.loads(run(
        ["gh", "pr", "list", "-R", repo, "--author", me, "--state", "all", "--limit", "150", "--json", "number,state,headRefName,title"]))])
    branches = None if history is None else source("local branches", lambda: [  # without history, finished work looks new
        branch for repo, path in repos.items()
        for branch in local_branches(repo, path, config["branch_prefix"], config.get("ignore_branches", []), history)])
    jql = config.get("jql", DEFAULT_JQL)
    tickets = source("Jira", lambda: jira(jql)) if has_orca else None
    bots = {bot: source(f"bot {bot}", lambda: bot_items(bot)) for bot in config.get("bots", [])} if has_orca else {}

    # Tickets named by a PR or bot item are often someone else's: read their priority and status too.
    listed = [pr for group in (to_review, reviewed, unassigned, mine) for pr in group or []]
    pr_keys = {pr_name(pr): keys_in(pr["title"], pr["headRefName"], pr["body"] if pr["author"]["login"] == me else "") for pr in listed}
    projects = {ticket["key"].split("-")[0] for ticket in tickets or []}
    named = set().union(*pr_keys.values(), *[keys_in(item["title"]) for items in bots.values() for item in items or []])
    named = sorted(key for key in named if key.split("-")[0] in projects)
    others = source("tickets named in PRs and bot items", lambda: jira(f"key in ({', '.join(named)})")) if named else []
    by_key = {ticket["key"]: ticket for ticket in (others or []) + (tickets or [])}

    now = {
        "reviews": None if to_review is None else {pr_name(pr): pr["title"] for pr in to_review},
        "mine": None if mine is None else {pr_name(pr): pr["title"] for pr in mine},
        "branches": None if branches is None else {branch["name"]: branch["title"] for branch in branches},
        "tickets": None if tickets is None else {ticket["key"]: ticket["status"] for ticket in tickets},
    }
    SNAPSHOTS.mkdir(parents=True, exist_ok=True)
    earlier = sorted(path for path in SNAPSHOTS.glob("*.json") if path.stem < TODAY)
    changes = changes_since(json.loads(earlier[-1].read_text()), now, repos) if earlier else ["no earlier day to compare with yet"]

    print(f"# Facts for the todo list, {dt.datetime.now():%A %Y-%m-%d %H:%M}")
    if problems:
        section("COULD NOT READ, say this in the list", problems)
    print(f"\n## Own notes ({NOTES})\n{NOTES.read_text().strip() if NOTES.exists() else 'none'}")
    for title, pull_request_list in (
        ("Reviews requested from you", to_review),
        ("Open PRs you already reviewed", reviewed),
        (f"Open PRs without a reviewer in {', '.join(map(short, review_repos))}", unassigned),
        ("Your own open PRs", mine),
    ):
        section(title, None if pull_request_list is None else [describe(pr, me, by_key) for pr in pull_request_list])
    section("Local work without a PR", None if branches is None else [branch["line"] for branch in branches])

    if has_orca:
        in_branch = {key for branch in branches or [] for key in branch["keys"]}
        section("Your open Jira tickets", None if tickets is None else [
            " | ".join([f"[{ticket['key']}]({ticket['url']})", ticket["priority"], ticket["status"], ticket["type"], ticket["title"]]
                       + [f"open PR: {name}" for name, keys in pr_keys.items() if ticket["key"] in keys]
                       + (["has local work"] if ticket["key"] in in_branch else []))
            for ticket in tickets])
    else:
        print(f"\n## Your open Jira tickets\nNOT READ: run this JQL with the Jira MCP search tool: {jql}")
    for bot, items in bots.items():
        section(f"Open items of bot {bot}", None if items is None else [
            " | ".join([item["line"]] + ticket_facts(keys_in(item["title"]), by_key)
                       + [f"open PR: {name}" for name, keys in pr_keys.items() if keys & keys_in(item["title"])])
            for item in items])
    section(f"Changed since {earlier[-1].stem}" if earlier else "Changed", changes)

    today = SNAPSHOTS / f"{TODAY}.json"
    known = json.loads(today.read_text()) if today.exists() else {}
    today.write_text(json.dumps({**known, **{name: value for name, value in now.items() if value is not None}}, indent=1))
    for path in sorted(SNAPSHOTS.glob("*.json"))[:-SNAPSHOTS_KEPT]:
        path.unlink()


if __name__ == "__main__":
    main()
