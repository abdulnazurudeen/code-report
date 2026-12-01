"""Feedback summary for one person: what to praise, what to improve, with evidence, and a 1:1 agenda.

Built only from what the audit already stored (scores, code issues, review talking points, rework, review habits), so it
costs nothing and gives the same answer every time. Nothing here is invented: every point cites the PRs behind it.
Talking points are grouped by simple keyword themes, so read the examples before sharing them.
"""
import json, re
import store

DIM_LABELS = {"commit_msg": "Commit messages", "code_quality": "Code quality", "validation": "Tests and validation",
              "review_response": "Handling review feedback"}
DIM_ACTIONS = {
    "commit_msg": "Write each commit as `type(scope): summary` in the imperative (max 72 characters) and use the body to say why. Avoid one-word messages such as \"fix\", \"wip\" or \"changes\", and keep each commit to one logical change.",
    "code_quality": "Before opening a PR, re-read your own diff for secrets, unvalidated input, missing error handling and leftover debug code, and add a test for any new logic.",
    "validation": "Add or update tests for what you change, get CI green before asking for review, and fill in the PR description (what changed, why, how you tested it).",
    "review_response": "Answer every review comment, push the fix and mention the commit before resolving the thread, and wait for an approval before merging.",
}
# keyword themes for recurring points (first column is the label shown to the manager)
THEMES = [
    ("Security and secrets", r"secret|credential|token|password|\bauth|xss|inject|sql|ssrf|csrf|cors|sanitis|sanitiz|hard-?cod|tls|encrypt|vulnerab|expos|unauthori|permission|public endpoint|open proxy|trusted types|\bcsp\b|cookie"),
    ("Tests and validation", r"\btests?\b|testing|coverage|regression|unit test|\bci\b|\blint|build fail|green"),
    ("Error handling and reliability", r"error handling|swallow|exception|\bcatch|retry|timeout|null|crash|race|transaction|idempot|fail loudly|fallback|rollback|data loss"),
    ("PR size and scope", r"too large|large pr|\bsplit|separate pr|several changes|unrelated|mixed concerns|scope creep|out of scope|\d+k? lines|lines changed|reviewable|one commit|too big"),
    ("Commit messages and PR description", r"commit message|conventional|description|wip|vague|subject|squash|body"),
    ("Review follow-through", r"review|approval|approve|merged without|resolve|dismiss|unresolved|feedback|reviewer"),
    ("Code clarity and upkeep", r"duplicat|dead code|commented|console\.log|debug|naming|refactor|readab|magic number|todo|unused|in one place|single source"),
    ("Performance and data access", r"performance|n\+1|\bquery|index|pagination|memory|cache|slow|lazy|bundle|render"),
]
THEME_RX = [(n, re.compile(rx, re.I)) for n, rx in THEMES]
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)(/|$)|\.(test|spec)\.[a-z]+$|_test\.(py|go)$|test_[^/]+\.py$", re.I)   # same rule the scorer uses
REWORK_WORDS = {"self_fix": "fixed by its author", "fixed_by_other": "fixed by another person", "revert": "reverted"}
STATE_WORDS = {"merged": "merged", "open": "still open", "closed": "closed without merge"}
POSITIVE = re.compile(r"^\s*(good|great|nice|well done|strong|solid|excellent|positive|credit|kudos|appreciat|commend)\b|went well|\bwell[- ]done\b", re.I)
WEIGHT = {"blocker": 4.0, "major": 3.0, "minor": 1.2, "nit": 0.4}


def _short(repo):
    return repo.split("/")[-1]


def _clip(text, n=260):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _sentence(text, n):
    """The first sentence if it is a sensible length, otherwise a clipped version."""
    text = " ".join((text or "").split())
    first = text
    for m in re.finditer(r"[.!?]\s+(?=[A-Z0-9`'\"(])", text):               # end of the first real sentence, not after "e.g." / "i.e." / "vs."
        head = text[: m.end()].rstrip()
        if re.search(r"\b(e\.g|i\.e|vs|etc|approx|cf)\.$", head, re.I) or len(head) < 50:
            continue
        first = head
        break
    return first if 50 <= len(first) <= n else _clip(text, n)


def _themes_of(text):
    return [name for name, rx in THEME_RX if rx.search(text)]


def _uniq(refs):
    seen, out = set(), []
    for r in refs:
        if r["id"] not in seen:
            seen.add(r["id"]); out.append(r)
    return out


def _ref(p):
    return {"id": p["id"], "label": f"{_short(p['repo'])} #{p['number']}", "title": p["title"]}


def _fmt(v):
    return "–" if v is None else f"{v:.1f}"


def build(db, uid, since, until, repo=None, team_rows=None, detail=None):
    d = detail if detail is not None else store.user_detail(db, uid, since, until, repo, team_rows=team_rows)
    if not d:
        return None
    u, s = d["user"], d["summary"]
    name = u.get("name") or u.get("login") or uid
    team = team_rows if team_rows is not None else store.team(db, since, until, repo)
    ranked = sorted([t for t in team if t.get("overall") is not None], key=lambda t: -t["overall"])
    rank = next((i + 1 for i, t in enumerate(ranked) if t["uid"] == uid), None)

    def tavg(k):
        vals = [t[k] for t in team if t.get(k) is not None]
        return round(sum(vals) / len(vals), 2) if vals else None

    dims = {}
    for k, label in DIM_LABELS.items():
        v, t = s.get(k), tavg(k)
        dims[k] = {"label": label, "value": v, "team": t, "delta": round(v - t, 2) if v is not None and t is not None else None}
    team_overall = tavg("overall")

    owned = [p for p in d["prs"] if p["role"] == "owner" and p["kind"] != "promotion"]
    scored = [p for p in owned if p["overall"] is not None]
    ids = [p["id"] for p in scored]
    notes = {}
    if ids:
        q = ",".join("?" * len(ids))
        for r in db.execute(f"SELECT id, talking_points, commit_notes, validation_notes, tests_added, ci_status, state, additions, deletions, files "
                            f"FROM v_pr WHERE id IN ({q})", ids):
            notes[r["id"]] = dict(r)
    # Merges without a prior approval, split by WHO merged, because the merger answers for it, not the author:
    #   self_merged   - this person's own PR, merged by this person
    #   merged_others - someone else's PR, merged by this person
    #   shipped       - this person's PR that someone else merged without approval (a fact to raise, not their mistake)
    # An approval counts only if it is by someone other than the author and was submitted before the merge.
    NOAPP = ("NOT EXISTS (SELECT 1 FROM reviews rv WHERE rv.pr_id=p.id AND rv.state='APPROVED' AND rv.reviewer_uid IS NOT p.author_uid "
             "AND rv.submitted_at <= p.merged_at)")
    def _row(r, why):
        late = db.execute("SELECT min(submitted_at) FROM reviews WHERE pr_id=? AND state='APPROVED' AND reviewer_uid IS NOT ?", (r["id"], r["author_uid"])).fetchone()[0]
        return {"id": r["id"], "label": f"{_short(r['repo'])} #{r['number']}", "title": r["title"], "author": r["author"], "merged_by": r["merger"],
                "merged_at": (r["merged_at"] or "")[:10], "why": why + (f"; approved only on {late[:10]}, after the merge" if late else "; no approval at all")}
    BASE = ("SELECT p.id, p.number, p.title, p.author_uid, p.merged_at, r.full_name repo, COALESCE(ua.login, ua.name) author, COALESCE(um.login, um.name) merger "
            "FROM pull_requests p JOIN repos r ON r.id=p.repo_id LEFT JOIN users ua ON ua.uid=p.author_uid LEFT JOIN users um ON um.uid=p.merged_by_uid "
            "WHERE p.state='merged' AND COALESCE(p.kind,'change')='change' AND " + NOAPP)
    self_merged, shipped, merged_others = [], [], []
    if ids:
        q = ",".join("?" * len(ids))
        for r in db.execute(BASE + f" AND p.id IN ({q}) ORDER BY p.merged_at", ids):
            if r["merger"] is None:
                continue                                           # merger unknown: do not blame anyone
            mine = db.execute("SELECT merged_by_uid FROM pull_requests WHERE id=?", (r["id"],)).fetchone()[0] == uid
            (self_merged if mine else shipped).append(_row(r, "merged by you" if mine else f"merged by {r['merger']}"))
    sql = BASE + " AND p.merged_by_uid=? AND p.author_uid IS NOT ? AND substr(p.merged_at,1,10) BETWEEN ? AND ?"
    args = [uid, uid, since, until]
    if repo:
        sql += " AND r.full_name=?"; args.append(repo)
    for r in db.execute(sql + " ORDER BY p.merged_at", args):
        merged_others.append(_row(r, f"written by {r['author']}"))
    unapproved = self_merged + merged_others

    # ---- everything said about this person's PRs, split into praise and points to improve
    praise, points = [], []                                    # (weight, text, pr_ref, severity)
    for p in scored:
        n, ref = notes.get(p["id"], {}), _ref(p)
        for t in json.loads(n.get("talking_points") or "[]"):
            (praise if POSITIVE.search(t) else points).append({"text": t, "ref": ref, "weight": 1.0 + (3 - min(p["overall"], 3)) * 0.2, "severity": None})
    for i in d["my_issues"]:
        points.append({"text": i["issue"], "ref": {"id": i["pr_id"], "label": f"{_short(i['repo'])} #{i['number']}", "title": i["title"]},
                       "weight": WEIGHT.get(i["severity"], 1.0), "severity": i["severity"], "file": i.get("file")})

    themes = {}
    for it in points:
        found = _themes_of(it["text"])
        if found:                                              # one theme per point (the first in the list above), so counts are not inflated
            themes.setdefault(found[0], []).append(it)
    theme_list = []
    for th, items in sorted(themes.items(), key=lambda kv: -sum(i["weight"] for i in kv[1])):
        items = sorted(items, key=lambda i: -i["weight"])
        seen, ex = set(), []
        for i in items:
            key = i["text"][:60]
            if key in seen:
                continue
            seen.add(key); ex.append({"text": _clip(i["text"]), "pr": i["ref"], "severity": i["severity"]})
            if len(ex) == 3:
                break
        theme_list.append({"theme": th, "count": len({(i["ref"]["id"], i["text"][:40]) for i in items}), "prs": len({i["ref"]["id"] for i in items}), "examples": ex})
    theme_list = theme_list[:5]

    serious = sorted((i for i in d["my_issues"] if i["severity"] in ("blocker", "major")),
                     key=lambda i: (0 if i["severity"] == "blocker" else 1, i["number"]))
    first, rest, seen_pr = [], [], set()                      # show different PRs first, then more from the same PR
    for i in serious:
        (rest if i["pr_id"] in seen_pr else first).append(i)
        seen_pr.add(i["pr_id"])
    serious = first + rest
    serious_out = [{"severity": i["severity"], "text": _clip(i["issue"], 300), "file": i.get("file"), "line": i.get("line"), "state": i.get("state"), "caught": bool(i.get("caught_by_reviewer")),
                    "pr": {"id": i["pr_id"], "label": f"{_short(i['repo'])} #{i['number']}", "title": i["title"]}} for i in serious[:6]]
    blockers = sum(1 for i in d["my_issues"] if i["severity"] == "blocker")
    lowest = [{**_ref(p), "overall": p["overall"], "state": p["state"]} for p in sorted(scored, key=lambda p: p["overall"])[:3] if p["overall"] < 3]

    # ---- process facts (every number below has a list of PRs or commits behind it)
    sizes = {}
    if ids:
        sizes = {r[0]: r[1] for r in db.execute(f"SELECT s.pr_id, s.reviewable FROM pr_sizes s JOIN pull_requests p ON p.id=s.pr_id AND p.head_sha=s.head_sha WHERE s.pr_id IN ({','.join('?' * len(ids))})", ids)}
    lines = lambda p: sizes.get(p["id"], (p.get("additions") or 0) + (p.get("deletions") or 0))        # without lockfiles and other generated files when known
    has_tests = lambda p: any(TEST_PATH.search(x) for x in json.loads(notes.get(p["id"], {}).get("files") or "[]"))
    big = [p for p in scored if lines(p) > 800]
    small = [p for p in scored if lines(p) <= 300]
    with_tests = [p for p in scored if has_tests(p)]
    no_tests = [p for p in scored if not has_tests(p) and lines(p) > 50]
    ci_red = sum(1 for p in scored if notes.get(p["id"], {}).get("ci_status") in ("FAILURE", "ERROR"))
    defb = {r[0]: r[1] for r in db.execute("SELECT full_name, default_branch FROM repos")}
    seen_dp, direct_list = set(), []
    where = {}
    if d["direct_pushes"]:
        marks = ",".join("?" * len(d["direct_pushes"]))
        for r in db.execute(f"SELECT sha, group_concat(DISTINCT branch) bs FROM branch_commits WHERE sha IN ({marks}) GROUP BY sha", [c["sha"] for c in d["direct_pushes"]]):
            where[r["sha"]] = r["bs"].replace(",", ", ")
    for c in d["direct_pushes"]:                                      # the same commit re-pushed under new SHAs counts once
        key = (c["authored_at"], (c["message"] or "").split("\n")[0])
        if key in seen_dp:
            continue
        seen_dp.add(key)
        direct_list.append({"repo": _short(c["repo"]), "branch": where.get(c["sha"]) or defb.get(c["repo"]) or "default branch", "sha": c["sha"][:8], "date": (c["authored_at"] or "")[:10], "msg": _clip((c["message"] or "").split("\n")[0], 70)})
    rework_list = []
    if ids:
        rework_list = [{"id": r["id"], "label": f"{_short(r['repo'])} #{r['number']}", "title": r["title"], "kind": r["kind"], "by": r["fixer"], "fix": f"{_short(r['repo'])} #{r['fnum']}"}
                       for r in db.execute("SELECT o.id, o.number, o.title, ro.full_name repo, rl.kind, COALESCE(fu.login, fu.name) fixer, f.number fnum FROM rework_links rl JOIN pull_requests o ON o.id=rl.original_pr "
                                           "JOIN repos ro ON ro.id=o.repo_id JOIN pull_requests f ON f.id=rl.pr_id LEFT JOIN users fu ON fu.uid=f.author_uid "
                                           f"WHERE rl.confirmed=1 AND o.author_uid=? AND o.id IN ({','.join('?' * len(ids))}) ORDER BY o.number", [uid, *ids])]
    process = {"scored_prs": len(scored), "owned_prs": len(owned), "projects": len(d["projects"]),
               "tests_pct": round(100 * len(with_tests) / len(scored)) if scored else None, "avg_lines": round(sum(lines(p) for p in scored) / len(scored)) if scored else None,
               "big_prs": len(big), "small_pct": round(100 * len(small) / len(scored)) if scored else None, "no_tests": len(no_tests),
               "reworked": len(rework_list), "rework_list": rework_list, "direct_pushes": len(direct_list), "direct_list": direct_list, "ignored_comments": s.get("ignored_comments") or 0,
               "merged_without_approval": len(unapproved), "self_merged_unapproved": self_merged, "merged_others_unapproved": merged_others,
               "shipped_unreviewed": shipped, "ci_red": ci_red, "blockers": blockers, "major": sum(1 for i in d["my_issues"] if i["severity"] == "major")}
    process["big_list"] = [{**_ref(p), "lines": lines(p)} for p in sorted(big, key=lambda p: -lines(p))]
    process["no_tests_list"] = [{**_ref(p), "lines": lines(p)} for p in sorted(no_tests, key=lambda p: -lines(p))]

    # ---- as a reviewer
    rv = d["reviews"]
    rated = [r for r in rv if r.get("score") is not None]
    missed = []
    for r in rated:
        for m in json.loads(r["missed"] or "[]"):
            missed.append({"text": _clip(m, 220), "pr": {"id": r["pr_id"], "label": f"{_short(r['repo'])} #{r['number']}", "title": r["title"]}})
    approved_missed = []                                   # PRs they approved where the assessment lists problems they did not raise
    for r in rated:
        ms = json.loads(r["missed"] or "[]")
        if ms and "APPROVED" in (r.get("states") or ""):
            approved_missed.append({"pr": {"id": r["pr_id"], "label": f"{_short(r['repo'])} #{r['number']}", "title": r["title"]}, "text": _clip(ms[0], 200)})
    reviewer = {"reviews": len(rv), "rated": len(rated), "avg": round(sum(r["score"] for r in rated) / len(rated), 2) if rated else None,
                "missed": missed[:4], "approvals": sum(1 for r in rv if "APPROVED" in (r.get("states") or "")), "approved_missed": approved_missed}

    # ---- strengths
    strengths = []
    for k, x in sorted(dims.items(), key=lambda kv: -(kv[1]["value"] or 0)):
        if x["value"] is not None and (x["value"] >= 3.8 or (x["delta"] is not None and x["delta"] >= 0.2 and x["value"] >= 3.2)):
            strengths.append({"title": f"{x['label']} is a strength", "detail": f"Averages {_fmt(x['value'])} out of 5" + (f", above the team's {_fmt(x['team'])}." if x["team"] is not None and x["delta"] and x["delta"] > 0 else "."), "evidence": []})
    seen = set()
    for it in sorted(praise, key=lambda i: -len(i["text"]))[:60]:
        key = it["text"][:50]
        if key in seen:
            continue
        seen.add(key)
        strengths.append({"title": "Praised in review", "detail": _clip(re.sub(r"^\s*(good|great|nice|well done)\s*[:\-]\s*", "", it["text"], flags=re.I)), "evidence": [it["ref"]]})
        if sum(1 for x in strengths if x["title"] == "Praised in review") >= 3:
            break
    if process["tests_pct"] is not None and process["tests_pct"] >= 40:
        strengths.append({"title": "Adds tests", "detail": f"{len(with_tests)} of {len(scored)} scored PRs ({process['tests_pct']}%) touched a test file.", "evidence": []})
    if scored and process["small_pct"] >= 60:
        strengths.append({"title": "Keeps PRs reviewable", "detail": f"{process['small_pct']}% of PRs are 300 lines or smaller.", "evidence": []})
    if scored and len(scored) >= 5 and process["direct_pushes"] == 0:
        strengths.append({"title": "Works through pull requests", "detail": "No direct pushes to the default branch in this period.", "evidence": []})
    if scored and len(scored) >= 5 and process["reworked"] == 0:
        strengths.append({"title": "Changes stick", "detail": "None of their PRs needed a later fix or revert.", "evidence": []})
    if reviewer["avg"] is not None and reviewer["avg"] >= 3.5 and reviewer["rated"] >= 3:
        strengths.append({"title": "Good reviewer", "detail": f"Their reviews of other people's PRs score {_fmt(reviewer['avg'])} on average ({reviewer['rated']} assessed).", "evidence": []})
    if not strengths and owned:
        strengths.append({"title": "Steady delivery", "detail": f"{len(owned)} PRs owned across {len(d['projects'])} project{'s' if len(d['projects']) != 1 else ''} in this period.", "evidence": []})

    # ---- improvements, most important first
    imps = []
    if blockers or process["major"] >= 3:
        imps.append({"priority": 1, "title": "Security and correctness issues in their code",
                     "detail": f"{blockers} blocker{'s' if blockers != 1 else ''} and {process['major']} major issue{'s' if process['major'] != 1 else ''} were found in their PRs.",
                     "action": "Pick the blocker examples and walk through how each could have been caught before review (a checklist for secrets, auth, input validation and error paths works well).",
                     "evidence": _uniq([x["pr"] for x in serious_out])[:3]})
    if process["merged_without_approval"]:
        mine, oth = process["self_merged_unapproved"], process["merged_others_unapproved"]
        imps.append({"priority": 1, "title": "Merging without an approval",
                     "detail": ((f"They merged {len(mine)} of their own PR{'s' if len(mine) != 1 else ''} with no approval from someone else first. " if mine else "") +
                                (f"They merged {len(oth)} PR{'s' if len(oth) != 1 else ''} written by others with no approval first." if oth else "")).strip(),
                     "action": "Agree a simple rule: nothing merges, auth code especially, until a reviewer other than the author has approved it.",
                     "evidence": [{k: x[k] for k in ("id", "label", "title")} for x in (mine + oth)[:6]]})
    for k, x in sorted(dims.items(), key=lambda kv: (kv[1]["delta"] if kv[1]["delta"] is not None else 9)):
        if x["value"] is None:
            continue
        if x["value"] < 3.0 or (x["delta"] is not None and x["delta"] <= -0.2):
            ev = []
            quotes = []
            for p in sorted(scored, key=lambda p: (p.get(k) if p.get(k) is not None else 9))[:6]:
                n = notes.get(p["id"], {})
                src = n.get("commit_notes") if k == "commit_msg" else n.get("validation_notes") if k == "validation" else None
                if src and len(quotes) < 2 and src[:50] not in [q[:50] for q in quotes]:
                    quotes.append(_clip(src, 200)); ev.append(_ref(p))
            if not ev:
                ev = [_ref(p) for p in sorted(scored, key=lambda p: (p.get(k) if p.get(k) is not None else 9))[:2]]
            tgt = min(5.0, round(x["value"] + 0.5, 1))
            detail = f"Averages {_fmt(x['value'])} out of 5" + (f" (team {_fmt(x['team'])})" if x["team"] is not None else "") + "."
            if quotes:
                detail += " For example: " + " ".join(f"\"{q}\"" for q in quotes[:1])
            imps.append({"priority": 2, "title": f"{x['label']} needs attention", "detail": detail, "action": DIM_ACTIONS[k], "target": f"Aim for {_fmt(tgt)} next period.", "evidence": _uniq(ev)[:3]})
    if process["direct_pushes"]:
        imps.append({"priority": 2, "title": "Direct pushes to the default branch", "detail": f"{process['direct_pushes']} commit{'s were' if process['direct_pushes'] != 1 else ' was'} pushed to the default branch with no pull request containing them: " + "; ".join(f"{x['repo']}/{x['branch']} {x['sha']} ({x['date']})" for x in direct_list[:6]) + ".", "action": "Use a short-lived branch and a PR even for small fixes so someone else sees the change.", "evidence": []})
    if process["big_prs"] >= 2 or (scored and len(big) / len(scored) >= 0.3):
        imps.append({"priority": 2, "title": "PRs are too large to review well", "detail": f"{process['big_prs']} PR{'s' if process['big_prs'] != 1 else ''} changed more than 800 lines, not counting lockfiles and other generated files (average over all scored PRs: {process['avg_lines']:,}).", "action": "Split work into smaller PRs (one concern each). Reviewers catch far more in 200 lines than in 2,000.", "evidence": [_ref(p) for p in sorted(big, key=lambda p: -lines(p))[:3]]})
    if process["ignored_comments"]:
        imps.append({"priority": 2, "title": "Valid review comments left unanswered", "detail": f"{process['ignored_comments']} valid review comment{'s were' if process['ignored_comments'] != 1 else ' was'} dismissed or left open.", "action": "Reply to every comment, and only resolve a thread after the fix is pushed (mention the commit).", "evidence": []})
    if process["reworked"]:
        imps.append({"priority": 3, "title": "PRs that needed a follow-up fix or revert", "detail": f"{process['reworked']} of their PRs {'was' if process['reworked'] == 1 else 'were'} later fixed or reverted.", "action": "Before merging, ask: what could break, and how would I know? Add a test or a note for it.", "evidence": [{k: x[k] for k in ("id", "label", "title")} for x in process["rework_list"][:6]]})
    if process["tests_pct"] is not None and process["tests_pct"] < 25 and not any(i["title"].startswith("Tests") for i in imps) and len(scored) >= 4:
        imps.append({"priority": 3, "title": "Few PRs include tests", "detail": f"Only {len(with_tests)} of {len(scored)} scored PRs ({process['tests_pct']}%) touched a test file.", "action": DIM_ACTIONS["validation"], "evidence": [{k: x[k] for k in ("id", "label", "title")} for x in process["no_tests_list"][:3]]})
    imps.sort(key=lambda i: i["priority"])

    # ---- reviewer feedback (they review others)
    rev_note = None
    if reviewer["rated"] >= 2 and reviewer["avg"] is not None and reviewer["avg"] < 3.0 and reviewer["approved_missed"]:
        rev_note = {"title": "As a reviewer", "detail": f"Reviews of other people's PRs score {_fmt(reviewer['avg'])} on average ({reviewer['rated']} assessed). They approved {len(reviewer['approved_missed'])} PR{'s' if len(reviewer['approved_missed']) != 1 else ''} where the assessment lists problems they did not raise.",
                    "action": "Slow down on big PRs and read the risky files (auth, payments, data access) line by line before approving; an approval should mean you looked.", "missed": reviewer["missed"]}

    # ---- headline, agenda, questions
    best = max((x for x in dims.values() if x["value"] is not None), key=lambda x: x["value"], default=None)
    worst = min((x for x in dims.values() if x["value"] is not None), key=lambda x: x["value"], default=None)
    n_sc = len(scored)
    if n_sc:
        headline = f"{name} owned {len(owned)} PR{'s' if len(owned) != 1 else ''} in this period, {n_sc} of them scored, across {len(d['projects'])} project{'s' if len(d['projects']) != 1 else ''}. Overall score {_fmt(s.get('overall'))} out of 5"
        if team_overall is not None and s.get("overall") is not None:
            diff = s["overall"] - team_overall
            headline += (" (about the same as the team average)" if abs(diff) < 0.1 else f" ({'above' if diff > 0 else 'below'} the team average of {_fmt(team_overall)})")
        headline += "."
        if best and worst and best is not worst:
            headline += f" Strongest area: {best['label'].lower()} ({_fmt(best['value'])}). Biggest opportunity: {worst['label'].lower()} ({_fmt(worst['value'])})."
        if blockers:
            headline += f" {blockers} blocker issue{'s' if blockers != 1 else ''} to talk through."
    else:
        headline = f"{name} has no scored PRs in this period yet, so there is not enough to base feedback on."
    caveat = None
    if n_sc < 4:
        caveat = f"Only {n_sc} scored PR{'s' if n_sc != 1 else ''}: treat this as a starting point, not a pattern."
    agenda = ["Open with what is going well (pick two or three items above) and be specific: name the PR."]
    for i in imps[:2]:
        agenda.append(f"Discuss: {i['title'].lower()}. Use the examples, ask for their view first, then agree on the fix.")
    if rev_note:
        agenda.append("Talk about how they review other people's PRs and what to read before approving.")
    actions = [i["action"].split(". ")[0].rstrip(".") + "." for i in imps[:2]]
    if worst and worst["value"] is not None and worst["value"] < 3.5:
        actions.append(f"Re-check {worst['label'].lower()} next period and aim for {_fmt(min(5, round(worst['value'] + 0.5, 1)))}.")
    agenda.append("Agree two or three concrete actions for the next period (below) and when you will look again.")
    questions = ["What got in the way on the PRs that scored lowest?", "Is there anything about the review process or tooling that slows you down?"]
    if any(i["title"].startswith("Tests") or "tests" in i["title"].lower() for i in imps):
        questions.append("What would make adding tests easier on your projects?")
    if process["big_prs"]:
        questions.append("What makes it hard to split work into smaller PRs?")
    if blockers:
        questions.append("How did the blocker issues get through? What would have caught them earlier?")

    out = {"person": {"uid": uid, "name": name, "login": u.get("login")}, "period": {"since": since, "until": until}, "headline": headline, "caveat": caveat,
           "stats": {"overall": s.get("overall"), "team_overall": team_overall, "rank": rank, "rank_of": len(ranked), "dims": dims}, "strengths": strengths[:7],
           "improvements": imps[:6], "reviewer": rev_note, "reviewer_stats": reviewer, "themes": theme_list, "serious": serious_out, "lowest": lowest,
           "process": process, "agenda": agenda, "actions": actions[:4], "questions": questions[:5]}
    out["text"] = to_text(out)
    out["strict"] = make_strict(out)
    out["strict_text"] = to_strict_text(out)
    return out


def to_text(f):
    """Plain text/Markdown the manager can paste into a message or document. No ranking, no other people's names."""
    L = [f"Feedback for {f['person']['name']}", f"Period: {f['period']['since']} to {f['period']['until']}", "", "Summary", f["headline"]]
    if f["caveat"]:
        L.append(f["caveat"])
    L += ["", "What is going well"]
    L += [f"- {s['title']}: {s['detail']}" + (f" ({', '.join(e['label'] for e in s['evidence'])})" if s["evidence"] else "") for s in f["strengths"]] or ["- (nothing specific yet)"]
    L += ["", "What to work on"]
    for i, im in enumerate(f["improvements"], 1):
        L.append(f"{i}. {im['title']}: {im['detail']}" + (f" ({', '.join(e['label'] for e in im['evidence'])})" if im["evidence"] else ""))
        L.append(f"   Try: {im['action']}" + (f" {im['target']}" if im.get("target") else ""))
    if not f["improvements"]:
        L.append("- Nothing stands out in this period.")
    ex = [(x["pr"]["label"], x["text"]) for x in f["serious"][:3]] or [(x["label"], f"scored {x['overall']:.1f}") for x in f["lowest"][:3]]
    if ex:
        L += ["", "Examples worth walking through"] + [f"- {lbl}: {txt}" for lbl, txt in ex]
    if f["reviewer"]:
        L += ["", "As a reviewer", f"{f['reviewer']['detail']} Try: {f['reviewer']['action']}"]
    if f["themes"]:
        L += ["", "Recurring themes in the automated review of their PRs"] + [f"- {t['theme']}: flagged in {t['prs']} of {f['process']['scored_prs']} scored PRs" for t in f["themes"][:4]]
    if f["actions"]:
        L += ["", "Suggested actions for next period"] + [f"- {a}" for a in f["actions"]]
    L += ["", "Questions to ask them"] + [f"- {q}" for q in f["questions"]]
    L += ["", "(Generated from automated PR reviews; check the examples before sharing.)"]
    return "\n".join(L)


# ---------------------------------------------------------------- strict format (frank, for the manager to deliver as is)
HEADINGS = ["VERDICT", "MISTAKES", "WHERE YOU ARE LACKING", "WHAT MUST CHANGE", "WHAT IS WORKING", "CHECKED AT THE NEXT REVIEW", "QUESTIONS FOR YOU"]
LEVELS = [(4.0, "Strong"), (3.5, "Good"), (3.0, "Acceptable"), (2.5, "Below expectations"), (0.0, "Unacceptable")]
STRICT_ACTIONS = {
    "commit_msg": "Write every commit as type(scope): summary, in the imperative, under 72 characters, one change per commit. Stop using \"fix\", \"wip\" and \"changes\".",
    "code_quality": "Re-read your own diff before asking for review. Remove debug code, handle errors, validate input, and add a test for new logic.",
    "validation": "Add or update tests with every behaviour change, get CI green before you request review, and fill in the PR description: what, why, how tested.",
    "review_response": "Answer every review comment, push the fix, reference the commit, and only then resolve the thread. Wait for an approval before merging.",
}


def level(v):
    return next(name for floor, name in LEVELS if v >= floor)


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def make_strict(f):
    """The same facts as the coaching summary, said plainly: mistakes, where they lack, what must change (with targets),
    what will be checked next time, and questions they must answer. Returns {verdict, sections:[{key,title,items:[{text,refs}]}]}."""
    p, st = f["process"], f["stats"]
    dims, ov, team = st["dims"], st["overall"], st["team_overall"]
    imps = {i["title"]: i for i in f["improvements"]}
    block_refs = _uniq([x["pr"] for x in f["serious"] if x["severity"] == "blocker" and x.get("state") == "merged"])     # only a merged blocker "reached merge"

    if ov is None:
        verdict = "There is not enough scored work in this period to judge."
    else:
        verdict = f"Overall {ov:.1f} out of 5: {level(ov)}."
        if team is not None:
            diff = ov - team
            verdict += " That is " + ("in line with" if abs(diff) < 0.1 else f"{'above' if diff > 0 else 'below'}") + f" the team average of {team:.1f}."
        if f["improvements"]:
            verdict += f" The biggest problem: {f['improvements'][0]['title'].lower().replace('their ', 'your ')}."
    if f["caveat"]:
        verdict += " " + f["caveat"]

    mistakes = []
    cited = set()
    for x in f["serious"][:3]:
        cited.add(x["pr"]["id"])
        where = f" [{x['file']}{':' + str(x['line']) if x.get('line') else ''}]" if x.get("file") else ""
        mistakes.append({"text": f"{x['pr']['label']} ({x['severity']}, {STATE_WORDS.get(x.get('state'), x.get('state') or 'state unknown')}, "
                                 f"{'raised by the reviewer' if x.get('caught') else 'not raised by any reviewer'}): {_sentence(x['text'], 240)}{where}", "refs": [x["pr"]]})
    def _list(xs, n=12):
        return ", ".join(f"{x['label']} (on {x['merged_at']})" for x in xs[:n]) + (f" and {len(xs) - n} more" if len(xs) > n else "")
    if p["self_merged_unapproved"]:
        xs = p["self_merged_unapproved"]
        mistakes.append({"text": f"You merged {_plural(len(xs), 'of your own PR')} without an approval from another person first: {_list(xs)}.", "refs": [{k: x[k] for k in ("id", "label", "title")} for x in xs]})
    if p["merged_others_unapproved"]:
        xs = p["merged_others_unapproved"]
        mistakes.append({"text": f"You merged {_plural(len(xs), 'PR')} written by other people without any approval first: {_list(xs)}.", "refs": [{k: x[k] for k in ("id", "label", "title")} for x in xs]})
    if p["direct_pushes"]:
        dl = p["direct_list"]
        mistakes.append({"text": f"You pushed {_plural(len(dl), 'commit')} straight to a default or deployment branch, with no pull request containing them: "
                                 + "; ".join(f"{x['repo']}/{x['branch']} {x['sha']} on {x['date']} \"{x['msg']}\"" for x in dl[:8]) + (f"; and {len(dl) - 8} more" if len(dl) > 8 else "") + ".", "refs": []})
    if p["big_prs"]:
        bl = p["big_list"]
        mistakes.append({"text": f"{_plural(len(bl), 'PR')} changed more than 800 lines, not counting lockfiles and generated files: " + ", ".join(f"{x['label']} ({x['lines']:,} lines)" for x in bl[:8])
                                 + (f" and {len(bl) - 8} more" if len(bl) > 8 else "") + ". That is too much to review properly.", "refs": [{k: x[k] for k in ("id", "label", "title")} for x in bl[:8]]})
    if p["ignored_comments"]:
        mistakes.append({"text": f"{_plural(p['ignored_comments'], 'valid review comment')} {'was' if p['ignored_comments'] == 1 else 'were'} dismissed or left open.", "refs": []})
    if p["reworked"]:
        rl = p["rework_list"]
        mistakes.append({"text": f"{_plural(len(rl), 'of your PR')} later needed a fix or a revert: " + ", ".join((f"{x['label']} ({REWORK_WORDS.get(x['kind'], 'fixed')} by direct commits, no PR)" if x["fix"] == x["label"] else f"{x['label']} ({REWORK_WORDS.get(x['kind'], 'fixed')} in {x['fix']})") for x in rl[:6]) + ".", "refs": [{k: x[k] for k in ("id", "label", "title")} for x in rl[:6]]})
    if p["tests_pct"] is not None and p["tests_pct"] < 25 and p["scored_prs"] >= 4:
        nl = p["no_tests_list"]
        mistakes.append({"text": f"Only {p['tests_pct']}% of your {p['scored_prs']} scored PRs touched a test file. No test file at all in {_plural(len(nl), 'PR')} over 50 lines, for example: " + ", ".join(f"{x['label']} ({x['lines']:,} lines)" for x in nl[:5]) + ".",
                         "refs": [{k: x[k] for k in ("id", "label", "title")} for x in nl[:5]]})
    for low in [l for l in f["lowest"][:2] if l["id"] not in cited]:
        mistakes.append({"text": f"{low['label']} scored {low['overall']:.1f} out of 5.", "refs": [{"id": low["id"], "label": low["label"], "title": low["title"]}]})

    lacking = []
    if p["shipped_unreviewed"]:
        xs = p["shipped_unreviewed"]
        lacking.append({"text": f"{_plural(len(xs), 'PR')} of yours reached the branch with no approval first (merged by others, so the merge was not yours): " + _list(xs, 6) + ". You are still the one who must ask for a review before it is merged.",
                        "refs": [{k: x[k] for k in ("id", "label", "title")} for x in xs[:6]], "inline": True})
    weak = [(k, x) for k, x in dims.items() if x["value"] is not None and (x["value"] < 3.0 or (x["delta"] is not None and x["delta"] <= -0.2))]
    for k, x in sorted(weak, key=lambda kv: kv[1]["value"]):
        imp = imps.get(f"{x['label']} needs attention")
        quote = ""
        if imp and "For example:" in imp["detail"]:
            quote = " " + imp["detail"].split("For example:", 1)[1].strip()
        lacking.append({"text": f"{x['label']}: {x['value']:.1f} out of 5" + (f", team {x['team']:.1f}" if x["team"] is not None else "") + "." + quote, "refs": imp["evidence"] if imp else []})
    if f["reviewer"]:
        am = f["reviewer_stats"]["approved_missed"]
        lacking.append({"text": f"As a reviewer: {f['reviewer_stats']['avg']:.1f} out of 5. You approved {_plural(len(am), 'PR')} where problems were not raised: " + "; ".join(f"{x['pr']['label']}: {x['text']}" for x in am[:3]) + ".",
                        "refs": _uniq([x["pr"] for x in am])[:3], "inline": True})
    for t in f["themes"][:3]:
        lacking.append({"text": f"The automated review flagged {t['theme'].lower()} in {t['prs']} of your {p['scored_prs']} scored PRs.", "refs": _uniq([e["pr"] for e in t["examples"]])[:2]})

    required, checks = [], []
    if p["blockers"] or p["major"] >= 3:
        required.append(("Check every change for secrets, missing authorisation, unvalidated input and unhandled errors before you ask for review.", "0 blocker issues."))
        checks.append(f"Blocker issues: {p['blockers']} now, target 0.")
    if p["merged_without_approval"]:
        required.append(("Do not merge any PR, yours or anyone else's, until someone other than its author has approved it. There are no exceptions for auth or production code.", "0 merges without approval."))
        checks.append(f"Merges without approval: {p['merged_without_approval']} now, target 0.")
    for k, x in sorted(weak, key=lambda kv: kv[1]["value"]):
        tgt = min(5.0, round(x["value"] + 0.5, 1))
        required.append((STRICT_ACTIONS[k], f"{x['label']} at {tgt:.1f} out of 5 or higher."))
        checks.append(f"{x['label']}: {x['value']:.1f} now, target {tgt:.1f}.")
    if p["direct_pushes"]:
        required.append(("Stop pushing straight to the default or deployment branches. Every change goes through a feature branch and a PR.", "0 direct pushes."))
        checks.append(f"Direct pushes: {p['direct_pushes']} now, target 0.")
    if p["big_prs"] >= 2 or (p["scored_prs"] and p["big_prs"] / p["scored_prs"] >= 0.3):
        required.append(("Split work into PRs with one concern each, under 400 changed lines.", "No PR over 800 lines."))
        checks.append(f"PRs over 800 lines: {p['big_prs']} now, target 0.")
    if p["ignored_comments"]:
        required.append(("Reply to every review comment and push the fix before you resolve the thread.", "0 ignored valid comments."))
        checks.append(f"Ignored valid comments: {p['ignored_comments']} now, target 0.")
    if p["reworked"]:
        required.append(("Before merging, test the failure path and state what could break.", "No PR that needs a follow-up fix or revert."))
        checks.append(f"PRs reworked afterwards: {p['reworked']} now, target 0.")
    if p["tests_pct"] is not None and p["tests_pct"] < 25 and not any("tests" in r[1].lower() or "Tests" in r[1] for r in required) and p["scored_prs"] >= 4:
        required.append(("Add or update tests in every PR that changes behaviour.", "Tests in at least 50% of PRs."))
        checks.append(f"PRs with tests: {p['tests_pct']}% now, target 50%.")
    if f["reviewer"]:
        required.append(("Read risky files (auth, payments, data access) line by line before you approve. Do not approve what you have not understood.", "Reviewer score of 3.0 or higher."))
        checks.append(f"Reviewer score: {f['reviewer_stats']['avg']:.1f} now, target 3.0.")
    if ov is not None:
        checks.insert(0, f"Overall score: {ov:.1f} now, target {min(5.0, round(ov + 0.3, 1)):.1f}.")

    working = [{"text": f"{s['title']}: {s['detail']}", "refs": s["evidence"]} for s in f["strengths"] if s["title"] not in ("Praised in review",)][:2] or \
              [{"text": f"{s['title']}: {s['detail']}", "refs": s["evidence"]} for s in f["strengths"]][:1]

    qs = []
    if block_refs:
        qs.append(f"Explain how {block_refs[0]['label']} reached merge with a blocker. Which check did you skip?")
    if p["merged_without_approval"]:
        qs.append("Why did you merge without waiting for an approval?")
    if p["shipped_unreviewed"] and not p["merged_without_approval"]:
        qs.append(f"{_plural(len(p['shipped_unreviewed']), 'PR')} of yours {'was' if len(p['shipped_unreviewed']) == 1 else 'were'} merged by someone else with no approval. Did you ask for a review first?")
    if p["tests_pct"] is not None and p["tests_pct"] < 40:
        qs.append("Why are tests missing from most of your PRs?")
    if p["big_prs"]:
        qs.append("Why were these changes not split into smaller PRs?")
    if f["reviewer"]:
        qs.append("What do you read before you approve someone else's PR?")
    qs.append("What will you change first, and by when?")

    return {"verdict": verdict, "level": level(ov) if ov is not None else None, "sections": [
        {"key": "verdict", "title": "VERDICT", "items": [{"text": verdict, "refs": []}]},
        {"key": "mistakes", "title": "MISTAKES", "items": mistakes[:8] or [{"text": "No clear mistakes stand out in this period.", "refs": []}]},
        {"key": "lacking", "title": "WHERE YOU ARE LACKING", "items": lacking[:7] or [{"text": "No area is clearly below the team.", "refs": []}]},
        {"key": "required", "title": "WHAT MUST CHANGE", "items": [{"text": a + " Target: " + t, "refs": []} for a, t in required[:7]] or [{"text": "Keep the current standard. Target: no regression.", "refs": []}]},
        {"key": "working", "title": "WHAT IS WORKING", "items": working or [{"text": "Nothing specific to report yet.", "refs": []}]},
        {"key": "checks", "title": "CHECKED AT THE NEXT REVIEW", "items": [{"text": c, "refs": []} for c in checks[:8]] or [{"text": "Overall score and the points above.", "refs": []}]},
        {"key": "questions", "title": "QUESTIONS FOR YOU", "items": [{"text": q, "refs": []} for q in qs[:5]]}]}


def to_strict_text(f):
    """Plain text the manager can read out or paste. Numbered where order matters, no ranking, no colleagues' names."""
    s = f["strict"]
    L = [f"FEEDBACK: {f['person']['name']}", f"Period: {f['period']['since']} to {f['period']['until']}", ""]
    for sec in s["sections"]:
        L.append(sec["title"])
        numbered = sec["key"] in ("mistakes", "required")
        for i, it in enumerate(sec["items"], 1):
            refs = [r["label"] for r in it["refs"]] if it["refs"] and sec["key"] not in ("mistakes",) and not it.get("inline") else []
            L.append((f"{i}. " if numbered else "- " if sec["key"] != "verdict" else "") + it["text"] + (f" ({', '.join(refs)})" if refs else ""))
        L.append("")
    L.append("(Generated from automated PR reviews. Check the examples before the meeting.)")
    return "\n".join(L)


# ---------------------------------------------------------------- AI-written version in the same strict format, and saved notes
def facts_for_ai(f):
    return {"developer": f["person"]["name"], "period": f["period"], "caveat": f["caveat"], "overall": f["stats"]["overall"], "team_overall": f["stats"]["team_overall"],
            "level": f["strict"]["level"], "process": f["process"], "areas": {k: {"score": x["value"], "team": x["team"]} for k, x in f["stats"]["dims"].items()},
            "serious_issues": [{"pr": x["pr"]["label"], "severity": x["severity"], "issue": x["text"], "file": x["file"]} for x in f["serious"][:6]],
            "recurring_themes": [{"theme": t["theme"], "times": t["count"], "prs": t["prs"]} for t in f["themes"][:4]],
            "reviewer_stats": f["reviewer_stats"], "draft": f["strict_text"]}


def check_format(text):
    """The AI text must keep the strict format: every heading, in order."""
    pos = -1
    for h in HEADINGS:
        m = re.search(r"(?m)^\W*" + re.escape(h) + r"\W*$", text)
        if not m or m.start() < pos:
            return f"missing or out-of-order heading {h}"
        pos = m.start()
    return None


def write_ai(client, model, effort, prompt, f):
    """Ask the model to say the same facts in the same strict format. Returns (text, usage). Raises RuntimeError if it ignores the format."""
    body = "Facts about the developer (JSON). Write the feedback now, following the format.\n" + json.dumps(facts_for_ai(f), ensure_ascii=False)
    for attempt in range(2):
        msg = client.messages.create(model=model, max_tokens=4000, system=prompt, messages=[{"role": "user", "content": body}], output_config={"effort": effort})
        if msg.stop_reason == "refusal":
            raise RuntimeError("model declined")
        text = next((b.text for b in msg.content if b.type == "text"), "").strip()
        usage = {"input": msg.usage.input_tokens, "output": msg.usage.output_tokens, "cache_read": getattr(msg.usage, "cache_read_input_tokens", 0) or 0}
        problem = check_format(text)
        if not problem:
            return text, usage
        body += f"\n\nYour previous answer broke the format ({problem}). Use exactly the required headings, in order."
    raise RuntimeError("the model did not follow the strict format: " + problem)


def save_ai_note(db, uid, since, until, text, model, skill_hash, cost, who):
    db.execute("INSERT INTO feedback_notes(uid, since, until, text, model, skill_hash, cost_usd, created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?) "
               "ON CONFLICT(uid) DO UPDATE SET since=excluded.since, until=excluded.until, text=excluded.text, model=excluded.model, skill_hash=excluded.skill_hash, "
               "cost_usd=excluded.cost_usd, created_at=excluded.created_at, created_by=excluded.created_by", (uid, since, until, text, model, skill_hash, cost, store.now(), who))


def ai_note(db, uid):
    r = db.execute("SELECT * FROM feedback_notes WHERE uid=?", (uid,)).fetchone()
    if not r:
        return None
    newest = db.execute("SELECT max(e.evaluated_at) FROM pr_evaluations e JOIN pull_requests p ON p.id=e.pr_id WHERE p.author_uid=?", (uid,)).fetchone()[0]
    return {**dict(r), "stale": bool(newest and newest > r["created_at"])}


def meeting_notes(db, uid):
    return [dict(r) for r in db.execute("SELECT id, note, created_at, created_by FROM meeting_notes WHERE uid=? ORDER BY id DESC", (uid,))]


def add_meeting_note(db, uid, note, who):
    note = (note or "").strip()
    if not note or len(note) > 5000:
        raise ValueError("write a note (up to 5000 characters)")
    if not db.execute("SELECT 1 FROM users WHERE uid=?", (uid,)).fetchone():
        raise ValueError("unknown person")
    return db.execute("INSERT INTO meeting_notes(uid, note, created_at, created_by) VALUES (?,?,?,?)", (uid, note, store.now(), who)).lastrowid
