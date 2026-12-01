#!/usr/bin/env python3
"""PR & code-review audit - command line.

  python audit.py collect  --repos org/a org/b --months 3      # pull GitHub data into audit.db (safe to re-run)
  python audit.py pending  --months 3 [--repos ...]            # write review bundles for PRs not yet evaluated
  python audit.py diff     org/a 123                           # print a PR diff (used by the evaluator)
  python audit.py ingest                                       # load evals/*.json produced by Claude
  python audit.py serve    [--port 8765] [--open]              # run the dashboard
  python audit.py status                                       # counts + what still needs evaluation
  python audit.py merge-users email:x@y.com gh:12345           # manual identity fix
  python audit.py repos    --org myorg --months 3              # repos with pushes in the period
  python audit.py collect  --org myorg --months 3              # collect every repo pushed in the period
  python audit.py people                                       # identity check: who is who, unlinked emails
  python audit.py score    --engine heuristic --months 3       # score pending PRs, rule-based, no LLM / token
  python audit.py score    --engine llm --collect --repos o/a  # collect, then score via ANTHROPIC_API_KEY (routing + skill)
  python audit.py score    --engine llm --estimate             # what would be scored, and the estimated cost
  python audit.py backup   --out audit-backup.db               # consistent copy of the database
  python audit.py report   --people login1 login2 --out exports   # PDF report per person (+ --eml --email login=addr --cc addr: unsent drafts)
Environment: AUDIT_DB, GITHUB_TOKEN, GITHUB_ORG, ANTHROPIC_API_KEY, HOST, PORT, PUBLIC_URL, GITHUB_OAUTH_CLIENT_ID /
             GITHUB_OAUTH_CLIENT_SECRET, AUDIT_SESSION_SECRET, ADMIN_USERS, VIEWER_USERS, VIEWER_PASSWORD,
             DASHBOARD_USERS / DASHBOARD_PASSWORD (basic login = admin), AUDIT_READONLY=1 (see README.md).
"""
import argparse, datetime, json, os, re, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True   # keep the folder free of __pycache__
sys.path.insert(0, str(HERE))
import store, control  # noqa: E402

MAX_DIFF_CHARS = 100_000


def window(args):
    until = args.until or datetime.date.today().isoformat()
    if args.since:
        return args.since, until
    d = datetime.date.fromisoformat(until)
    m = d.month - args.months
    y = d.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return datetime.date(y, m, day).isoformat(), until


def parse_repo(s):
    s = s.strip().rstrip("/")
    if s.endswith(".git"):
        s = s[:-4]
    if "github.com" in s:
        s = s.split("github.com", 1)[1].lstrip(":/")
    return s


# ------------------------------------------------------------------ collect
def collect(db, gh, full_name, since, until):
    import github
    stats = {"new": 0, "updated": 0, "unchanged": 0, "direct_pushes": 0}
    repo_id = None
    for repo, n in github.iter_prs(gh, full_name, since):
        if repo_id is None:
            repo_id = store.upsert_repo(db, full_name, repo["url"], (repo["defaultBranchRef"] or {}).get("name"))
        commits = github.all_pr_commits(gh, full_name, n)
        # any activity inside the window counts: opened, merged, closed, or commits pushed
        dates = [d for d in [n["createdAt"], n["mergedAt"], n["closedAt"], *[c["authoredDate"] for c in commits]] if d]
        if not any(since <= d[:10] <= until for d in dates):
            continue
        activity_at = max(d for d in dates if d[:10] <= until)
        last = commits[-1] if commits else None
        pr = {"title": n["title"], "body": n["body"], "author_uid": store.actor_uid(db, n["author"]),
              "state": n["state"].lower(), "base_branch": n["baseRefName"], "head_branch": n.get("headRefName"),
              "head_sha": n["headRefOid"],
              "created_at": n["createdAt"], "merged_at": n["mergedAt"], "closed_at": n["closedAt"],
              "merged_by_uid": store.actor_uid(db, n["mergedBy"]) if n.get("mergedBy") else None,
              "activity_at": activity_at,
              "additions": n["additions"], "deletions": n["deletions"], "changed_files": n["changedFiles"],
              "ci_status": ((last or {}).get("statusCheckRollup") or {}).get("state", "unknown"),
              "files": json.dumps([f["path"] for f in (n.get("files") or {}).get("nodes", [])]), "url": n["url"]}
        pr_id, status = store.upsert_pr(db, repo_id, n["number"], pr)
        stats[status] += 1
        for c in commits:
            row = commit_row(db, c)
            if row["author_uid"].startswith("email:") and pr["author_uid"].startswith("gh:"):
                row["author_uid"] = store.link_email_to_author(db, row["author_uid"], pr["author_uid"], (c.get("author") or {}).get("name"))
            store.upsert_commit(db, repo_id, {**row, "pr_id": pr_id})
            store.set_coauthors(db, repo_id, row["sha"], row["coauthors"], row["author_uid"])
        for r in n["reviews"]["nodes"]:
            store.upsert_review(db, pr_id, {"host_id": f"rv{r['databaseId']}", "reviewer_uid": store.actor_uid(db, r["author"]),
                                            "state": r["state"], "body": r["body"], "submitted_at": r["submittedAt"]})
        for t in n["reviewThreads"]["nodes"]:
            store.upsert_thread(db, pr_id, {"thread_id": t["id"], "path": t["path"], "line": t["line"],
                                            "is_resolved": t["isResolved"], "is_outdated": t["isOutdated"],
                                            "resolved_by_uid": store.actor_uid(db, t["resolvedBy"]) if t["resolvedBy"] else None})
            for c in t["comments"]["nodes"]:
                store.upsert_comment(db, pr_id, {"host_id": f"c{c['databaseId']}", "thread_id": t["id"], "kind": "review",
                                                 "author_uid": store.actor_uid(db, c["author"]), "body": c["body"],
                                                 "created_at": c["createdAt"]})
        for c in n["comments"]["nodes"]:
            store.upsert_comment(db, pr_id, {"host_id": f"ic{c['databaseId']}", "kind": "conversation",
                                             "author_uid": store.actor_uid(db, c["author"]), "body": c["body"],
                                             "created_at": c["createdAt"]})
        db.commit()     # per PR: the web app's other writers (jobs, settings) must not wait for a whole repo
    if repo_id is None:
        repo_id = store.upsert_repo(db, full_name)
    default_branch = db.execute("SELECT default_branch FROM repos WHERE id=?", (repo_id,)).fetchone()[0]
    for c in github.iter_default_branch_commits(gh, full_name, since, until):
        prs = (c["associatedPullRequests"].get("nodes") or [])
        # only PRs *from* a feature branch count; a promotion PR (dev -> uat/prod) doesn't make it reviewed
        via_feature_pr = any(p.get("headRefName") != default_branch for p in prs) if prs else c["associatedPullRequests"]["totalCount"] > 0
        if not via_feature_pr and not c["message"].startswith("Merge "):
            row = commit_row(db, c)
            store.upsert_commit(db, repo_id, {**row, "direct_push": 1})
            store.set_coauthors(db, repo_id, row["sha"], row["coauthors"], row["author_uid"])
            stats["direct_pushes"] += 1
    stats["reclassified"] = store.reclassify_direct(db, repo_id)
    collect_branches(db, gh, full_name, repo_id, since, until)
    store.classify_promotions(db, repo_id)
    stats["promotions"] = db.execute("SELECT count(*) FROM pull_requests WHERE repo_id=? AND kind='promotion'", (repo_id,)).fetchone()[0]
    stats["rework_candidates"] = store.propose_rework(db, repo_id)
    stats["shared_prs"] = db.execute("SELECT count(DISTINCT c.pr_id) FROM commits c JOIN pull_requests p ON p.id=c.pr_id "
                                     "WHERE p.repo_id=? AND c.message NOT LIKE 'Merge %' AND c.author_uid != p.author_uid",
                                     (repo_id,)).fetchone()[0]
    db.commit()
    return stats


def collect_branches(db, gh, full_name, repo_id, since, until):
    """Repos that keep one long-lived branch per app/deployment: read the commits of each such branch.
    A commit counts as reviewed when a PR from a feature branch contains it; a PR between two deployment branches is a promotion."""
    import github
    wanted = [b for b in control.list_branches(db, full_name) if b["enabled"]]
    if not wanted:
        return
    deploy = {b["branch"] for b in wanted} | {db.execute("SELECT default_branch FROM repos WHERE id=?", (repo_id,)).fetchone()[0]}
    for b in wanted:
        name = b["branch"]
        db.execute("DELETE FROM branch_commits WHERE repo_id=? AND branch=? AND authored_at>=? AND authored_at<=?", (repo_id, name, f"{since}T00:00:00Z", f"{until}T23:59:59Z"))
        n = 0
        for c in github.iter_branch_commits(gh, full_name, name, since, until):
            prs = (c["associatedPullRequests"].get("nodes") or [])
            feature = [p for p in prs if p.get("headRefName") not in deploy]
            is_merge = c["message"].startswith("Merge ")
            row = commit_row(db, c)
            db.execute("INSERT OR REPLACE INTO branch_commits(repo_id, branch, sha, author_uid, authored_at, message, is_merge, via_pr) VALUES (?,?,?,?,?,?,?,?)",
                       (repo_id, name, row["sha"], row["author_uid"], row["authored_at"], row["message"], int(is_merge), feature[0]["number"] if feature else None))
            if not feature and not is_merge:
                store.upsert_commit(db, repo_id, {**row, "direct_push": 1})
                store.set_coauthors(db, repo_id, row["sha"], row["coauthors"], row["author_uid"])
            n += 1
        print(f"  {full_name}@{name}: {n} commit(s) in the window", flush=True)
    db.commit()


def commit_row(db, c):
    a = c.get("author") or {}
    u = a.get("user") or {}
    uid = store.resolve_user(db, gh_id=u.get("databaseId"), login=u.get("login"), name=a.get("name"), email=a.get("email"))
    co = []
    for x in ((c.get("authors") or {}).get("nodes") or [])[1:]:     # first entry is the main author
        xu = x.get("user") or {}
        co.append(store.resolve_user(db, gh_id=xu.get("databaseId"), login=xu.get("login"), name=x.get("name"), email=x.get("email")))
    return {"sha": c["oid"], "author_uid": uid, "authored_at": c["authoredDate"], "message": c["message"],
            "additions": c.get("additions"), "deletions": c.get("deletions"), "coauthors": co}


# ------------------------------------------------------------------ evaluation bundles
def bundle_name(full_name, number):
    return f"{full_name.replace('/', '__')}__{number}.json"


def make_bundle(db, pr_id, diff_text, gh=None):
    p = store.pr_detail(db, pr_id)
    people = store.pr_people(db, pr_id)
    shared = sum(1 for d in people if d["commits"]) > 1 or any(d["commits"] and not d["is_owner"] for d in people)
    commits = p["commits"]
    if shared and gh is not None:            # who changed what: needed to hold each committer to their own code
        for c in commits:
            if not (c["message"] or "").startswith("Merge "):
                c["files"] = gh.commit_files(p["repo"], c["sha"])
    cands = [dict(r) for r in db.execute(
        "SELECT o.number original_pr, o.title, COALESCE(u.login,u.name) original_author, rl.kind kind_guess, rl.reason "
        "FROM rework_links rl JOIN pull_requests o ON o.id=rl.original_pr LEFT JOIN users u ON u.uid=o.author_uid "
        "WHERE rl.pr_id=?", (pr_id,))]
    truncated = len(diff_text) > MAX_DIFF_CHARS
    return {
        "instructions": "Evaluate against skills/pr-scoring/rubric.md. Write the result JSON to evals/<same file name>.",
        "repo": p["repo"], "number": p["number"], "head_sha": p["head_sha"], "url": p["url"],
        "title": p["title"], "body": p["body"], "author": p["author_login"], "state": p["state"],
        "base_branch": p["base_branch"], "head_branch": p.get("head_branch"),
        "created_at": p["created_at"], "merged_at": p["merged_at"], "closed_at": p["closed_at"], "merged_by": p["merged_by"], "ci_status": p["ci_status"],
        "size": {"additions": p["additions"], "deletions": p["deletions"], "files": p["changed_files"]},
        "commits": commits,
        "people": [{"login": d["login"], "role": "owner" if d["is_owner"] else "contributor", "commits": d["commits"],
                    "additions": d["additions"], "deletions": d["deletions"], "shas": d["shas"]} for d in people],
        "shared_pr": shared,
        "reviews": p["reviews"],
        "threads": [{"comment_id": t["comments"][0]["host_id"] if t["comments"] else None, "path": t["path"],
                     "line": t["line"], "is_resolved": bool(t["is_resolved"]), "is_outdated": bool(t["is_outdated"]),
                     "comments": [{k: c[k] for k in ("author", "created_at", "body")} for c in t["comments"]]}
                    for t in p["threads"]],
        "conversation": p["conversation"],
        "rework_candidates": cands,
        "direct_commits_after_merge": [dict(r) for r in db.execute(
            "SELECT c.sha, c.authored_at, COALESCE(u.login,u.name) author, c.message FROM commits c "
            "LEFT JOIN users u ON u.uid=c.author_uid WHERE c.repo_id=(SELECT repo_id FROM pull_requests WHERE id=?) "
            "AND c.direct_push=1 AND ? IS NOT NULL AND c.authored_at >= ? AND julianday(c.authored_at) - julianday(?) <= 14 "
            "ORDER BY c.authored_at", (pr_id, p["merged_at"], p["merged_at"] or "", p["merged_at"] or ""))],
        "diff_truncated": truncated,
        "diff": diff_text[:MAX_DIFF_CHARS],
    }


def cmd_score(db, args, db_path=None):
    """Score pending PRs from the command line with the same pipeline the web app runs as a job:
    rule-based (free, no LLM) or the Anthropic API (ANTHROPIC_API_KEY, routing + skill from skills/pr-scoring)."""
    import control, jobs
    repos = [parse_repo(r) for r in args.repos] if args.repos else [r[0] for r in db.execute("SELECT full_name FROM repos")]
    params = {"repos": repos, "months": args.months, "since": args.since, "until": args.until, "collect": args.collect,
              "score": "llm" if args.engine in ("anthropic", "llm") else "heuristic", "max_prs": args.limit or None,
              "max_usd": args.max_usd, "batch": args.batch}
    if args.estimate:
        print(json.dumps(jobs.estimate(db, params), indent=1))
        return
    job_id = control.create_job(db, "refresh", params, "cli")
    db.commit()
    jobs.JobRunner(db_path or args.db).execute(db, job_id)
    job = control.get_job(db, job_id)
    for e in job["events"]:
        print(f"{e['ts'][11:19]} {e['level']:5} {e['message']}")
    print(json.dumps({"status": job["status"], "error": job["error"], "cost_usd": job["cost_usd"], **(job["summary"] or {})}, indent=1))
    if job["status"] == "failed":
        raise SystemExit(1)


def cmd_report(db, args):
    """PDF report per person (strict feedback + scorecard), and optionally unsent e-mail drafts (.eml) to open in Outlook."""
    import re, feedback, report
    since, until = window(args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    emails = dict(x.split("=", 1) for x in (args.email or []))
    greet = dict(x.split("=", 1) for x in (args.greet or []))
    replies = dict(x.split("=", 1) for x in (args.reply_id or []))
    page_rows = []
    for who in args.people:
        row = db.execute("SELECT uid FROM users WHERE lower(login)=lower(?) OR uid=?", (who, who)).fetchone()
        f = feedback.build(db, row[0], since, until) if row else None
        if not f or not f["process"]["scored_prs"]:
            print(f"{who}: nothing to report (unknown person or no scored PRs in the period)")
            continue
        unscored = f["process"]["owned_prs"] - f["process"]["scored_prs"]
        pdf = report.build_pdf(f, unscored, org=os.environ.get("GITHUB_ORG"))
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f["person"]["name"])
        fname = f"Code_review_report_{safe}_{until}.pdf"
        (out / fname).write_bytes(pdf)
        line = f"{who}: {fname} ({len(pdf) // 1024} KB, {f['process']['scored_prs']} scored PRs, {unscored} not scored yet)"
        if args.eml and emails.get(who):
            to = [emails[who]]
            cc = [c for c in (args.cc or []) if c.lower() not in {t.lower() for t in to}]
            first = greet.get(who) or f["person"]["name"].split()[0]
            body = (f"Hi {first},\n\nThe attachment was missing from my earlier email, \"Code review report: {first} ({since} to {until})\". Your code review report is attached to this one. "
                    "It sets out the mistakes found, where you are below the team, and what must change by the next review, with a target for each.\n\n"
                    "Please read it before we meet and come ready to answer the questions at the end.\n\nRegards,\n" + (args.from_name or "")
                    if args.followup and not args.body_text else args.body_text if args.body_text else
                    f"Hi {first},\n\nAttached is your code review report for {since} to {until}, based on the automated review of your pull requests. "
                    "It sets out the mistakes found, where you are below the team, and what must change by the next review, with a target for each.\n\n"
                    "Please read it before we meet and come ready to answer the questions at the end.\n\nRegards,\n" + (args.from_name or ""))
            draft = report.write_eml(out / f"DRAFT_{safe}.eml", to, cc, f"Code review report: {first} ({since} to {until})" + (" - attachment" if args.followup and not args.body_text else ""), body, pdf, fname,
                                     in_reply_to=replies.get(who))
            line += f" -> draft to {to[0]}, cc {len(cc)}"
            page_rows.append({"name": f["person"]["name"], "to": to[0], "cc": cc, "pdf": fname,
                              "subject": f"Code review report: {first} ({since} to {until})" + (" - attachment" if args.followup and not args.body_text else ""), "body": body})
        print(line)
    if page_rows and not args.followup:                  # the mailto page cannot attach the PDF: never use it for a follow-up
        print("send page:", report.write_mailto_page(out / "SEND_DRAFTS.html", page_rows))


GENERATED = re.compile(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|Pipfile\.lock|composer\.lock|Gemfile\.lock|go\.sum|bun\.lockb)$|\.snap$|\.min\.(js|css)$|\.map$|\.(svg|png|jpe?g|gif|ico|woff2?|ttf|pdf)$|(^|/)(dist|build|\.next|__generated__)/|\.generated\.", re.I)


def cmd_sizes(db, args):
    """For big PRs that touch generated files, ask GitHub for the per-file line counts and store the size without them."""
    import github
    gh = github.GitHub(github.load_token())
    done = 0
    for r in db.execute("SELECT p.id, p.number, p.head_sha, p.files, p.additions + p.deletions total, rp.full_name repo FROM pull_requests p JOIN repos rp ON rp.id=p.repo_id "
                        "WHERE p.additions + p.deletions > 800 AND COALESCE(p.kind,'change')='change' "
                        "AND NOT EXISTS (SELECT 1 FROM pr_sizes s WHERE s.pr_id=p.id AND s.head_sha=p.head_sha)").fetchall():
        paths = json.loads(r["files"] or "[]")
        if not any(GENERATED.search(x) for x in paths):
            db.execute("INSERT OR REPLACE INTO pr_sizes VALUES (?,?,?,?,?)", (r["id"], r["head_sha"], r["total"], r["total"], "[]"))
            continue
        files, page = [], 1
        while page <= 30:
            st, body = gh.probe(f"/repos/{r['repo']}/pulls/{r['number']}/files?per_page=100&page={page}")
            if st != 200:
                files = None
                break
            batch = json.loads(body)
            files += batch
            if len(batch) < 100:
                break
            page += 1
        if files is None:
            print(f"{r['repo']}#{r['number']}: could not read the file list; left as is", flush=True)
            continue
        ex = [{"file": f["filename"], "lines": f["additions"] + f["deletions"]} for f in files if GENERATED.search(f["filename"])]
        total = sum(f["additions"] + f["deletions"] for f in files)
        db.execute("INSERT OR REPLACE INTO pr_sizes VALUES (?,?,?,?,?)", (r["id"], r["head_sha"], total, total - sum(e["lines"] for e in ex), json.dumps(ex[:10])))
        db.commit(); done += 1
        print(f"{r['repo']}#{r['number']}: {total} lines, {total - sum(e['lines'] for e in ex)} without generated files", flush=True)
    db.commit()
    print(f"sized {done} PR(s)")


def cmd_backup(db_path, out):
    """Consistent copy of the database (safe while the dashboard or a scoring run is using it)."""
    import sqlite3
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(out)
    with dst:
        src.backup(dst)
    dst.close(); src.close()
    print(f"backup written to {out} ({Path(out).stat().st_size // 1024} KB)")


def cmd_pending(db, args):
    import github
    store.backfill_contributions(db)
    db.commit()
    since, until = window(args)
    todo = store.prs_needing_evaluation(db, since, until, [parse_repo(r) for r in args.repos] if args.repos else None)
    out = HERE / "bundles"
    out.mkdir(exist_ok=True)
    gh = None
    written = []
    for row in todo[: args.limit or None]:
        f = out / bundle_name(row["full_name"], row["number"])
        if f.exists() and json.loads(f.read_text(encoding="utf-8")).get("head_sha") == row["head_sha"]:
            written.append(f.name)
            continue
        gh = gh or github.GitHub(github.load_token())
        f.write_text(json.dumps(make_bundle(db, row["id"], gh.pr_diff(row["full_name"], row["number"]), gh), indent=1), encoding="utf-8")
        written.append(f.name)
    print(json.dumps({"window": [since, until], "pending": len(todo), "bundles": written}, indent=1))


def cmd_ingest(db, args):
    src = HERE / "evals"
    done = src / "done"
    done.mkdir(parents=True, exist_ok=True)
    report = {"saved": 0, "rejected": []}
    report["owner_rows_backfilled"] = store.backfill_contributions(db)
    for f in sorted(src.glob(getattr(args, "match", "*") + ".json" if not getattr(args, "match", "*").endswith(".json") else args.match)):
        try:
            ok, msg = store.save_evaluation(db, json.loads(f.read_text(encoding="utf-8")))
        except (KeyError, ValueError, TypeError) as e:
            ok, msg = False, f"bad file: {e}"
        if ok:
            report["saved"] += 1
            f.replace(done / f.name)
            (HERE / "bundles" / f.name).unlink(missing_ok=True)
        else:
            report["rejected"].append({"file": f.name, "reason": msg})
    store.log_run(db, "ingest", [], "", "", report)
    db.commit()
    print(json.dumps(report, indent=1))


def active_repos(gh, org, since, verbose=False):
    """Non-archived repos of the org with a push on or after `since`."""
    out = []
    for r in gh.org_repos(org):
        if r["archived"] or (r["pushed_at"] or "")[:10] < since:
            continue
        if verbose:
            print(f"# pushed {r['pushed_at'][:10]}  default branch {r['default_branch']}{'  (fork)' if r['fork'] else ''}", file=sys.stderr)
        out.append(r["full_name"])
    return out


def cmd_people(db):
    """Identity check: every person with their aliases and activity, and identities that look unlinked
    (commit emails GitHub doesn't map to an account, or two records sharing a name)."""
    people = [dict(r) for r in db.execute("""SELECT u.uid, u.login, u.name, u.is_bot,
        (SELECT count(*) FROM commits c WHERE c.author_uid=u.uid AND c.message NOT LIKE 'Merge %') commits,
        (SELECT count(*) FROM commit_coauthors ca WHERE ca.uid=u.uid) coauthored,
        (SELECT count(*) FROM pull_requests p WHERE p.author_uid=u.uid) prs,
        (SELECT group_concat(alias, ', ') FROM user_aliases a WHERE a.uid=u.uid) aliases
        FROM users u ORDER BY u.is_bot, commits DESC""")]
    names = {}
    for p in people:
        for k in {x.lower() for x in (p["login"], p["name"]) if x}:
            names.setdefault(k, set()).add(p["uid"])
    for p in people:
        p["flags"] = [f for f in [
            "unlinked email - merge into the right person" if p["uid"].startswith("email:") and not p["is_bot"] else None,
            "no GitHub id" if p["uid"].startswith("login:") and not p["is_bot"] else None,
            "same name as " + ", ".join(sorted(o for k in {x.lower() for x in (p["login"], p["name"]) if x} for o in names[k] if o != p["uid"]))
            if any(len(names[k]) > 1 for k in {x.lower() for x in (p["login"], p["name"]) if x}) else None] if f]
    print(json.dumps({"people": people,
                      "needs_attention": [p for p in people if p["flags"] and not p["is_bot"]]}, indent=1))


def cmd_status(db, args):
    print(json.dumps({**store.meta(db),
                      "users": db.execute("SELECT count(*) FROM users WHERE is_bot=0").fetchone()[0],
                      "prs": db.execute("SELECT count(*) FROM pull_requests").fetchone()[0],
                      "commits": db.execute("SELECT count(*) FROM commits").fetchone()[0]}, indent=1))


# ------------------------------------------------------------------ dashboard server (see server.py)
def cmd_serve(db_path, port, open_browser=False, host="127.0.0.1", readonly=False, public=False):
    import server
    server.serve(db_path, port, open_browser, host, readonly, public)


def main():
    import envfile
    envfile.load(HERE / ".env")          # settings from .env (real environment variables win)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.environ.get("AUDIT_DB") or str(HERE / "audit.db"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("collect", "pending"):
        p = sub.add_parser(name)
        p.add_argument("--repos", nargs="+", help="org/repo or GitHub URLs")
        if name == "collect":
            p.add_argument("--org", help="collect every repo of this org pushed in the period")
        p.add_argument("--months", type=int, default=3)
        p.add_argument("--since")
        p.add_argument("--until")
        if name == "pending":
            p.add_argument("--limit", type=int, default=0)
    d = sub.add_parser("diff"); d.add_argument("repo"); d.add_argument("number", type=int)
    ig = sub.add_parser("ingest"); ig.add_argument("--match", default="*", help="only eval files matching this glob, e.g. *instapract-api*")
    sub.add_parser("status"); sub.add_parser("people")
    rp = sub.add_parser("repos"); rp.add_argument("--org", required=True); rp.add_argument("--months", type=int, default=3)
    rp.add_argument("--since"); rp.add_argument("--until")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    s.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"), help="0.0.0.0 to accept connections from other machines")
    s.add_argument("--open", action="store_true")
    s.add_argument("--readonly", action="store_true", default=os.environ.get("AUDIT_READONLY") == "1",
                   help="open the database read-only (hosted dashboard)")
    s.add_argument("--public", action="store_true", help="allow a network address without a login (not recommended)")
    sc = sub.add_parser("score", help="score pending PRs (optionally collect first) without Claude Code")
    sc.add_argument("--engine", choices=["heuristic", "anthropic", "llm"], default="heuristic",
                    help="heuristic = rule-based, free, no LLM; anthropic/llm = LLM review via ANTHROPIC_API_KEY")
    sc.add_argument("--repos", nargs="+"); sc.add_argument("--months", type=int, default=3)
    sc.add_argument("--since"); sc.add_argument("--until"); sc.add_argument("--limit", type=int, default=0)
    sc.add_argument("--collect", action="store_true", help="pull the repos from GitHub first")
    sc.add_argument("--batch", action="store_true", help="Message Batches API: half price, results within hours")
    sc.add_argument("--max-usd", type=float, default=None, help="stop once this much has been spent")
    sc.add_argument("--estimate", action="store_true", help="only print what would be scored and the estimated cost")
    b = sub.add_parser("backup", help="consistent copy of the database"); b.add_argument("--out", required=True)
    rp2 = sub.add_parser("report", help="PDF report per person (and unsent e-mail drafts)")
    rp2.add_argument("--people", nargs="+", required=True, help="GitHub logins")
    rp2.add_argument("--months", type=int, default=3); rp2.add_argument("--since"); rp2.add_argument("--until")
    rp2.add_argument("--out", default="exports"); rp2.add_argument("--eml", action="store_true", help="also write an unsent .eml draft per person")
    rp2.add_argument("--email", action="append", help="login=address (repeat)"); rp2.add_argument("--cc", action="append", help="address to copy on every draft (repeat)")
    rp2.add_argument("--greet", action="append", help="login=First name used in the greeting (repeat)"); rp2.add_argument("--from-name", default="")
    rp2.add_argument("--followup", action="store_true", help="drafts say the attachment was missing from the earlier email")
    rp2.add_argument("--body-text", help="use exactly this as the whole message body (e.g. PFA); the subject then stays exactly as in the earlier email")
    rp2.add_argument("--reply-id", action="append", help="login=<Message-ID of the earlier email> so the draft joins that conversation (repeat)")
    bp = sub.add_parser("branches", help="repos that keep one branch per app/deployment: list or set the branches to review")
    bp.add_argument("--repo"); bp.add_argument("--set", nargs="*", metavar="Label=branch", help="replace the list, e.g. Hayat=HayatAppSubmit")
    sub.add_parser("sizes", help="PR sizes without lockfiles and other generated files (read-only GitHub calls)")
    ra = sub.add_parser("repo-audit", help="check repos for branch rules, CI, security and hygiene (read-only GitHub calls)")
    ra.add_argument("--repos", nargs="*", help="owner/name (default: every repo already in the database)"); ra.add_argument("--days", type=int, default=90)
    ra.add_argument("--show", action="store_true", help="print the to-do list afterwards")
    m = sub.add_parser("merge-users"); m.add_argument("from_uid"); m.add_argument("into_uid")
    args = ap.parse_args()

    if args.cmd == "serve":
        if not args.readonly:
            store.connect(args.db).close()          # create / migrate the schema
        return cmd_serve(args.db, args.port, args.open, args.host, args.readonly, args.public)
    if args.cmd == "backup":
        return cmd_backup(args.db, args.out)
    db = store.connect(args.db)
    if args.cmd == "collect":
        import github
        gh = github.GitHub(github.load_token())
        since, until = window(args)
        if not args.repos and not args.org:
            raise SystemExit("collect needs --repos or --org")
        targets = list(args.repos or []) + (active_repos(gh, args.org, since) if args.org else [])
        all_stats = {}
        for r in dict.fromkeys(targets):
            name = parse_repo(r)
            all_stats[name] = collect(db, gh, name, since, until)
            print(f"{name}: {all_stats[name]}", flush=True)
        store.log_run(db, "collect", list(all_stats), since, until, all_stats)
        db.commit()
    elif args.cmd == "repos":
        import github
        since, _ = window(args)
        for r in active_repos(github.GitHub(github.load_token()), args.org, since, verbose=True):
            print(r)
    elif args.cmd == "branches":
        if args.set is not None:
            if not args.repo:
                raise SystemExit("--set needs --repo owner/name")
            control.set_branches(db, parse_repo(args.repo), [{"label": x.split("=", 1)[0], "branch": x.split("=", 1)[-1]} for x in args.set])
            db.commit()
        for b in control.list_branches(db, parse_repo(args.repo) if args.repo else None):
            print(f"{b['full_name']}  {b['label']:<12} {b['branch']}")
    elif args.cmd == "sizes":
        cmd_sizes(db, args)
    elif args.cmd == "repo-audit":
        import github, repo_audit
        gh = github.GitHub(github.load_token())
        names = [parse_repo(r) for r in args.repos] if args.repos else [r[0] for r in db.execute("SELECT full_name FROM repos ORDER BY full_name")]
        for name in names:
            try:
                facts = repo_audit.collect(gh, db, name, args.days)
                res = repo_audit.evaluate(facts)
                repo_audit.save(db, facts, res)
                db.commit()
                print(f"{name}: {res['grade']} {res['score']}  coverage {res['coverage']}%  failing {res['counts']}", flush=True)
            except (Exception, SystemExit) as e:
                db.rollback()
                print(f"{name}: FAILED {e}", flush=True)
        if args.show:
            for g in repo_audit.latest(db)["todo"]:
                print(f"[{g['severity']}] {g['title']} - {len(g['repos'])} repo(s): {g['action'] or ''}")
    elif args.cmd == "people":
        cmd_people(db)
    elif args.cmd == "report":
        cmd_report(db, args)
    elif args.cmd == "pending":
        cmd_pending(db, args)
    elif args.cmd == "score":
        cmd_score(db, args, args.db)
    elif args.cmd == "diff":
        import github
        # full diff (bundles hold the capped copy); raw UTF-8 so Windows consoles don't choke on non-ASCII
        sys.stdout.buffer.write(github.GitHub(github.load_token()).pr_diff(parse_repo(args.repo), args.number).encode("utf-8"))
    elif args.cmd == "ingest":
        cmd_ingest(db, args)
    elif args.cmd == "status":
        cmd_status(db, args)
    elif args.cmd == "merge-users":
        store.merge_users(db, args.from_uid, args.into_uid)
        db.commit()
        print("merged")


if __name__ == "__main__":
    main()
