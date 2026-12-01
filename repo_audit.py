"""Repo audit: are the repositories set up the way a team should work? Branch rules, CI, security, hygiene, and how the
team really behaves against those rules (from the PR data already collected).

Two halves, so the second can be tested without a network:
  collect(gh, db, full_name) -> facts      read-only GitHub calls; a missing permission is recorded, never guessed
  evaluate(facts)            -> result     findings, score, grade, recommended actions, ready-to-copy templates
"""
import base64, datetime, json, re

WEIGHT = {"critical": 25, "high": 12, "medium": 6, "low": 2}
SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
PERMISSIONS = {   # what each unknown check needs, shown to the admin so they can widen the (fine-grained) token if they want
    "protection": "Administration: read (branch protection)",
    "rulesets": "Metadata: read (rulesets) - normally already granted",
    "dependabot": "Dependabot alerts: read",
    "code_scanning": "Code scanning alerts: read",
    "secret_scanning": "Secret scanning alerts: read",
    "actions": "Actions: read (workflow runs)",
    "admins": "Administration: read (collaborators)",
    "contents": "Contents: read (files and workflows)",
}


def _json(text):
    try:
        return json.loads(text)
    except Exception:
        return None


# ------------------------------------------------------------------ collect
def _classify_workflow(path, text):
    t = text.lower()
    on_pr = bool(re.search(r"(^|\n)\s*(on\s*:.*pull_request|pull_request(_target)?\s*:|-\s*pull_request)", t)) or "pull_request" in t
    kinds = []
    pats = {"test": r"\b(npm|yarn|pnpm)( run)? test|pytest|unittest|go test|mvn( -\w+)* (test|verify)|gradle\w* test|dotnet test|jest|vitest|rspec|phpunit|cargo test|tox\b",
            "lint": r"\blint\b|eslint|flake8|ruff|pylint|golangci|checkstyle|rubocop|prettier --check|black --check|stylelint",
            "build": r"\b(npm|yarn|pnpm)( run)? build|docker build|go build|mvn( -\w+)* (package|install|verify)|gradle\w* build|dotnet build|cargo build|tsc\b|next build|vite build",
            "typecheck": r"\btsc\b|mypy|pyright|type-check|typecheck",
            "security": r"codeql|semgrep|snyk|trivy|sonar|gitleaks|trufflehog|dependency-review|bandit|npm audit|pip-audit|osv-scanner"}
    for k, rx in pats.items():
        if re.search(rx, t):
            kinds.append(k)
    return {"path": path, "on_pr": on_pr, "kinds": kinds, "name": (re.search(r"^name:\s*(.+)$", text, re.M) or [None, path.split("/")[-1]])[1].strip()}


def _norm_protection(classic, rules):
    """Fold classic branch protection and repository rulesets into one set of facts about the branch."""
    p = {"pr_required": False, "approvals": 0, "dismiss_stale": False, "code_owner": False, "status_checks": False, "strict": False,
         "force_push_blocked": False, "deletion_blocked": False, "enforce_admins": None, "conversation": False, "linear": False, "signed": False, "sources": []}
    if classic:
        p["sources"].append("branch protection")
        rv = classic.get("required_pull_request_reviews")
        if rv:
            p.update(pr_required=True, approvals=rv.get("required_approving_review_count", 0), dismiss_stale=bool(rv.get("dismiss_stale_reviews")), code_owner=bool(rv.get("require_code_owner_reviews")))
        sc = classic.get("required_status_checks")
        if sc:
            p["status_checks"] = bool(sc.get("contexts") or sc.get("checks"))
            p["strict"] = bool(sc.get("strict"))
        p["force_push_blocked"] = not (classic.get("allow_force_pushes") or {}).get("enabled", False)
        p["deletion_blocked"] = not (classic.get("allow_deletions") or {}).get("enabled", False)
        p["enforce_admins"] = bool((classic.get("enforce_admins") or {}).get("enabled"))
        p["conversation"] = bool((classic.get("required_conversation_resolution") or {}).get("enabled"))
        p["linear"] = bool((classic.get("required_linear_history") or {}).get("enabled"))
        p["signed"] = bool((classic.get("required_signatures") or {}).get("enabled"))
    for r in rules or []:
        p["sources"].append("ruleset") if "ruleset" not in p["sources"] else None
        t, par = r.get("type"), r.get("parameters") or {}
        if t == "pull_request":
            p.update(pr_required=True, approvals=max(p["approvals"], par.get("required_approving_review_count", 0)))
            p["dismiss_stale"] |= bool(par.get("dismiss_stale_reviews_on_push"))
            p["code_owner"] |= bool(par.get("require_code_owner_review"))
            p["conversation"] |= bool(par.get("required_review_thread_resolution"))
        elif t == "required_status_checks":
            p["status_checks"] = True
            p["strict"] |= bool(par.get("strict_required_status_checks_policy"))
        elif t == "non_fast_forward":
            p["force_push_blocked"] = True
        elif t == "deletion":
            p["deletion_blocked"] = True
        elif t == "required_linear_history":
            p["linear"] = True
        elif t == "required_signatures":
            p["signed"] = True
    return p


def _behaviour(db, full_name, since):
    """How the team really works on this repo (from the collected PR data): the rules as practised."""
    repo = db.execute("SELECT id FROM repos WHERE full_name=?", (full_name,)).fetchone()
    out = {"prs": 0, "merged": 0, "merged_no_approval": 0, "merged_red_ci": 0, "no_ci_status": 0, "direct_pushes": 0, "self_merged": 0, "since": since}
    if not repo:
        return out
    rid = repo[0]
    q = ("SELECT p.id, p.state, p.ci_status, p.author_uid, p.merged_by_uid, "
         "(SELECT count(*) FROM reviews r WHERE r.pr_id=p.id AND r.state='APPROVED' AND r.reviewer_uid IS NOT p.author_uid) approvals "
         "FROM pull_requests p WHERE p.repo_id=? AND COALESCE(p.kind,'change')='change' AND substr(COALESCE(p.merged_at,p.created_at),1,10)>=?")
    for r in db.execute(q, (rid, since)):
        out["prs"] += 1
        if r["ci_status"] in (None, "", "unknown"):
            out["no_ci_status"] += 1
        if r["state"] == "merged":
            out["merged"] += 1
            out["merged_no_approval"] += 0 if r["approvals"] else 1
            out["merged_red_ci"] += 1 if r["ci_status"] == "FAILURE" else 0
            out["self_merged"] += 1 if r["merged_by_uid"] and r["merged_by_uid"] == r["author_uid"] else 0
    out["direct_pushes"] = db.execute("SELECT count(*) FROM commits WHERE repo_id=? AND direct_push=1 AND substr(authored_at,1,10)>=? AND message NOT LIKE 'Merge %'", (rid, since)).fetchone()[0]
    return out


def collect(gh, db, full_name, days=90):
    """Read-only facts about one repo. Every probe records what GitHub answered, so 'unknown' is never confused with 'bad'."""
    facts = {"full_name": full_name, "collected_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "gaps": []}

    def gap(key):
        if key not in facts["gaps"]:
            facts["gaps"].append(key)

    st, body = gh.probe(f"/repos/{full_name}")
    r = _json(body) if st == 200 else None
    if not r:
        raise ValueError(f"cannot read {full_name} (HTTP {st}): {(body or '')[:160]}")
    sa = r.get("security_and_analysis") or {}
    facts["repo"] = {k: r.get(k) for k in ("default_branch", "private", "archived", "fork", "pushed_at", "delete_branch_on_merge", "has_issues", "description", "language", "visibility", "allow_squash_merge", "allow_merge_commit", "allow_rebase_merge", "allow_auto_merge")}
    facts["repo"]["license"] = (r.get("license") or {}).get("spdx_id")
    facts["repo"]["secret_scanning"] = (sa.get("secret_scanning") or {}).get("status")
    facts["repo"]["push_protection"] = (sa.get("secret_scanning_push_protection") or {}).get("status")
    facts["repo"]["dependabot_updates"] = (sa.get("dependabot_security_updates") or {}).get("status")
    branch = r.get("default_branch") or "main"
    facts["branch"] = branch

    # file tree (one call) -> notable files, stack, CI files
    st, body = gh.probe(f"/repos/{full_name}/git/trees/{branch}?recursive=1")
    tree = _json(body) if st == 200 else None
    paths = [t["path"] for t in (tree or {}).get("tree", []) if t.get("type") == "blob"]
    if tree is None:
        gap("contents")
    facts["tree_truncated"] = bool((tree or {}).get("truncated"))
    low = {p.lower(): p for p in paths}
    top = lambda name: name.lower() in low
    anyp = lambda *names: any(n.lower() in low for n in names)
    has = lambda rx: any(re.search(rx, p, re.I) for p in paths)
    stack = []
    if top("package.json"): stack.append("node")
    if anyp("requirements.txt", "pyproject.toml", "setup.py", "pipfile"): stack.append("python")
    if top("go.mod"): stack.append("go")
    if anyp("pom.xml", "build.gradle", "build.gradle.kts"): stack.append("java")
    if has(r"\.csproj$|\.sln$"): stack.append("dotnet")
    if anyp("gemfile"): stack.append("ruby")
    if anyp("composer.json"): stack.append("php")
    if anyp("dockerfile") or has(r"(^|/)dockerfile$"): stack.append("docker")
    facts["stack"] = stack
    facts["files"] = {
        "readme": has(r"^readme(\.\w+)?$"), "license": has(r"^(license|licence|copying)(\.\w+)?$"), "security": has(r"(^|\.github/|docs/)security\.md$"),
        "gitignore": top(".gitignore"), "codeowners": anyp("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS"),
        "pr_template": has(r"(^|\.github/|docs/)pull_request_template(\.md)?$|\.github/pull_request_template/"), "dependabot": anyp(".github/dependabot.yml", ".github/dependabot.yaml"),
        "renovate": anyp("renovate.json", ".github/renovate.json", ".renovaterc", ".renovaterc.json"),
        "lockfile": has(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|pipfile\.lock|go\.sum|gemfile\.lock|composer\.lock|bun\.lockb)$"),
        "tsconfig": has(r"(^|/)tsconfig\.json$"), "tests_dir": has(r"(^|/)(tests?|__tests__|spec)/|\.(test|spec)\.\w+$|_test\.(go|py)$"),
        "dockerfile": "docker" in stack}
    facts["risky_files"] = [p for p in paths if re.search(r"(^|/)\.env(\.(?!example|sample|template)\w+)?$|\.pem$|(^|/)id_(rsa|dsa|ecdsa|ed25519)$|\.p12$|\.pfx$|credentials\.json$|\.claude/settings\.local\.json$|(^|/)\.github_token$|\.sqlite3?$", p, re.I)][:10]
    facts["junk_dirs"] = sorted({m.group(1) for p in paths for m in [re.match(r"^(node_modules|dist|build|\.venv|venv|__pycache__|\.next)/", p)] if m})
    other_ci = {"Jenkinsfile": "Jenkins", ".gitlab-ci.yml": "GitLab CI", ".circleci/config.yml": "CircleCI", "azure-pipelines.yml": "Azure Pipelines", ".travis.yml": "Travis CI", "bitbucket-pipelines.yml": "Bitbucket", "buildspec.yml": "AWS CodeBuild", "cloudbuild.yaml": "Cloud Build"}
    facts["other_ci"] = sorted({v for k, v in other_ci.items() if k.lower() in low})
    facts["deploy_config"] = [n for n in ("vercel.json", "netlify.toml", "amplify.yml", "firebase.json", "serverless.yml", "fly.toml", "render.yaml") if n in low]

    # package.json scripts (what a CI could run)
    facts["node_scripts"] = []
    if top("package.json"):
        st, body = gh.probe(f"/repos/{full_name}/contents/package.json?ref={branch}", accept="application/vnd.github.raw+json")
        pj = _json(body) if st == 200 else None
        if isinstance(pj, dict):
            facts["node_scripts"] = sorted((pj.get("scripts") or {}).keys())[:30]
            facts["node_manager"] = "yarn" if top("yarn.lock") else "pnpm" if top("pnpm-lock.yaml") else "npm"

    # workflows (read the files: 'has a workflow' is not the same as 'tests every PR')
    facts["workflows"] = []
    for p in [p for p in paths if re.match(r"^\.github/workflows/[^/]+\.ya?ml$", p)][:20]:
        st, body = gh.probe(f"/repos/{full_name}/contents/{p}?ref={branch}", accept="application/vnd.github.raw+json")
        if st == 200:
            facts["workflows"].append(_classify_workflow(p, body))

    # branch rules: classic protection AND rulesets (either may be in use)
    classic, st_c = None, None
    st_c, body = gh.probe(f"/repos/{full_name}/branches/{branch}/protection")
    if st_c == 200:
        classic = _json(body)
    elif st_c in (401, 403) or (st_c == 404 and "not found" in (body or "").lower() and "not protected" not in (body or "").lower()):
        gap("protection")
    st_r, body = gh.probe(f"/repos/{full_name}/rules/branches/{branch}")
    rules = _json(body) if st_r == 200 else None
    if st_r != 200:
        gap("rulesets")
    facts["protection_state"] = "protected" if (classic or rules) else ("unknown" if "protection" in facts["gaps"] and st_r != 200 else "none")
    # a 404 'Branch not protected' with rulesets readable and empty is a clear 'none'; with protection unreadable it is only unknown
    if "protection" in facts["gaps"] and not rules and st_r == 200:
        facts["protection_state"] = "unknown"
    facts["protection"] = _norm_protection(classic, rules) if facts["protection_state"] == "protected" else None

    # alerts
    def alerts(key, path):
        st, body = gh.probe(path)
        d = _json(body) if st == 200 else None
        if isinstance(d, list):
            return {"state": "on", "open": len(d), "severities": sorted({(a.get("security_advisory") or a.get("rule") or {}).get("severity", "") for a in d} - {""})}
        msg = (body or "").lower()
        if st == 404 and ("disabled" in msg or "not enabled" in msg or "no analysis found" in msg):
            return {"state": "off"}
        if st in (401, 403, 404):
            gap(key)
        return {"state": "unknown"}
    facts["dependabot_alerts"] = alerts("dependabot", f"/repos/{full_name}/dependabot/alerts?state=open&per_page=100")
    facts["code_scanning"] = alerts("code_scanning", f"/repos/{full_name}/code-scanning/alerts?state=open&per_page=100")
    facts["secret_alerts"] = alerts("secret_scanning", f"/repos/{full_name}/secret-scanning/alerts?state=open&per_page=100")

    # Actions health
    st, body = gh.probe(f"/repos/{full_name}/actions/runs?per_page=50")
    d = _json(body) if st == 200 else None
    if d is not None:
        runs = [x for x in d.get("workflow_runs", []) if x.get("conclusion") in ("success", "failure", "cancelled", "timed_out")]
        facts["runs"] = {"total": len(runs), "failed": sum(1 for x in runs if x["conclusion"] in ("failure", "timed_out")), "last_run": (d.get("workflow_runs") or [{}])[0].get("created_at"),
                         "last_success": next((x["created_at"] for x in runs if x["conclusion"] == "success"), None)}
    else:
        facts["runs"] = None
        gap("actions")

    st, body = gh.probe(f"/repos/{full_name}/collaborators?permission=admin&per_page=100")
    d = _json(body) if st == 200 else None
    facts["admins"] = [x.get("login") for x in d] if isinstance(d, list) else None
    if facts["admins"] is None:
        gap("admins")
    st, body = gh.probe(f"/repos/{full_name}/branches?per_page=100")
    d = _json(body) if st == 200 else None
    facts["branch_count"] = len(d) if isinstance(d, list) else None
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    facts["behaviour"] = _behaviour(db, full_name, since)

    # repos that keep one long-lived branch per app: the same rule check for each of those branches
    facts["deploy_branches"] = []
    for tb in db.execute("SELECT branch, label FROM tracked_branches WHERE full_name=? AND enabled=1 ORDER BY label", (full_name,)).fetchall():
        br = tb["branch"]
        cl = None
        st_c, body = gh.probe(f"/repos/{full_name}/branches/{br}/protection")
        if st_c == 200:
            cl = _json(body)
        st_r, body = gh.probe(f"/repos/{full_name}/rules/branches/{br}")
        rl = _json(body) if st_r == 200 else None
        if st_c in (401, 403) and st_r != 200:
            state = "unknown"
        elif cl or rl:
            state = "protected"
        elif st_c == 404 and "not protected" in (body or "").lower() or (st_c == 404 and st_r == 200):
            state = "none"
        else:
            state = "none" if st_r == 200 else "unknown"
        rid = db.execute("SELECT id FROM repos WHERE full_name=?", (full_name,)).fetchone()
        a = (rid[0] if rid else -1, br, since)
        c = db.execute("SELECT count(*) FILTER (WHERE NOT is_merge), count(*) FILTER (WHERE NOT is_merge AND via_pr IS NULL) FROM branch_commits WHERE repo_id=? AND branch=? AND substr(authored_at,1,10)>=?", a).fetchone()
        facts["deploy_branches"].append({"branch": br, "label": tb["label"], "state": state, "protection": _norm_protection(cl, rl) if state == "protected" else None, "commits": c[0], "direct": c[1]})
    if any(b["state"] == "unknown" for b in facts["deploy_branches"]):
        gap("protection")
    return facts


# ------------------------------------------------------------------ evaluate
def _f(fid, area, sev, status, title, detail, action=None, template=None):
    return {"id": fid, "area": area, "severity": sev, "status": status, "title": title, "detail": detail, "action": action, "template": template}


def _days_since(iso):
    try:
        return (datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))).days
    except Exception:
        return None


def evaluate(facts):
    out, repo, files = [], facts["repo"], facts["files"]
    stack, wfs, beh, gaps = facts["stack"], facts["workflows"], facts["behaviour"], facts["gaps"]
    branch = facts["branch"]
    P = facts.get("protection")
    state = facts.get("protection_state")
    ci_any = bool(wfs or facts["other_ci"])
    kinds = {k for w in wfs for k in w["kinds"]}
    pr_wfs = [w for w in wfs if w["on_pr"]]
    pr_kinds = {k for w in pr_wfs for k in w["kinds"]}
    A = out.append
    if repo.get("archived"):
        return {"findings": [_f("repo.archived", "settings", "low", "pass", "Repository is archived", "Archived repos are read-only, so nothing here needs action.")], "templates": {}, **_score([], facts)}

    # --- branch rules
    area = "Branch rules"
    if state == "unknown":
        A(_f("prot.state", area, "critical", "unknown", f"Rules on {branch} could not be read", "The token cannot read branch protection for this repo, so every rule below is unchecked.", f"Give the audit token 'Administration: read' (or check Settings > Branches yourself)."))
    elif state == "none":
        A(_f("prot.exists", area, "critical", "fail", f"{branch} has no protection at all", f"Anyone with write access can push straight to {branch}, force-push over history or delete it.", f"Settings > Rules > add a ruleset (or branch protection) for {branch}. Use the checklist below.", "protection"))
    if P:
        A(_f("prot.pr", area, "critical", "pass" if P["pr_required"] else "fail", "Pull request required before merging", f"Changes to {branch} {'must' if P['pr_required'] else 'do not have to'} come through a PR.", None if P["pr_required"] else "Turn on 'Require a pull request before merging'.", None if P["pr_required"] else "protection"))
        A(_f("prot.approvals", area, "high", "pass" if P["approvals"] >= 1 else "fail", "At least one approval required", f"Required approvals: {P['approvals']}.", None if P["approvals"] >= 1 else "Require 1 approving review (2 for critical services)."))
        A(_f("prot.checks", area, "high", "pass" if P["status_checks"] else "fail", "Status checks must pass before merging", "CI results are enforced." if P["status_checks"] else ("CI runs but nothing stops a merge when it is red." if ci_any else "No required checks (and no CI to require yet)."), None if P["status_checks"] else "Add the CI jobs as required status checks."))
        A(_f("prot.force", area, "high", "pass" if P["force_push_blocked"] else "fail", "Force pushes blocked", f"History of {branch} is {'protected' if P['force_push_blocked'] else 'rewritable by anyone who can push'}.", None if P["force_push_blocked"] else "Block force pushes."))
        A(_f("prot.delete", area, "medium", "pass" if P["deletion_blocked"] else "fail", f"Deleting {branch} blocked", "", None if P["deletion_blocked"] else "Block branch deletion."))
        if P["enforce_admins"] is not None:
            A(_f("prot.admins", area, "medium", "pass" if P["enforce_admins"] else "fail", "Rules apply to admins too", "Admins can bypass every rule above." if not P["enforce_admins"] else "", None if P["enforce_admins"] else "Turn on 'Do not allow bypassing the above settings'."))
        A(_f("prot.stale", area, "medium", "pass" if P["dismiss_stale"] else "fail", "Approvals dismissed when new commits are pushed", "" if P["dismiss_stale"] else "A PR can be approved, then changed, then merged with the old approval.", None if P["dismiss_stale"] else "Turn on 'Dismiss stale pull request approvals'."))
        if files["codeowners"]:
            A(_f("prot.owners", area, "low", "pass" if P["code_owner"] else "fail", "Code owner review enforced", "CODEOWNERS exists but is not enforced." if not P["code_owner"] else "", None if P["code_owner"] else "Turn on 'Require review from Code Owners'."))
        A(_f("prot.convo", area, "low", "pass" if P["conversation"] else "fail", "Review conversations must be resolved", "", None if P["conversation"] else "Turn on 'Require conversation resolution'."))

    # --- one branch per app / deployment
    area = "Deployment branches"
    db_ = facts.get("deploy_branches") or []
    if db_:
        names = lambda xs: ", ".join(f"{b['label']} ({b['branch']})" for b in xs)
        none_ = [b for b in db_ if b["state"] == "none"]
        unk = [b for b in db_ if b["state"] == "unknown"]
        weak = [b for b in db_ if b["state"] == "protected" and not b["protection"]["pr_required"]]
        if unk:
            A(_f("br.unknown", area, "high", "unknown", "Rules on deployment branches could not be read", names(unk), "Give the token 'Administration: read'."))
        if none_ or len(db_) - len(unk) > 0:
          A(_f("br.protect", area, "high", "fail" if none_ else "pass", "Deployment branches are protected", f"No protection on {len(none_)} of {len(db_)}: {names(none_)}. Anyone with write access can change what ships." if none_ else f"All {len(db_) - len(unk)} readable branches have rules.",
             "Add a branch ruleset that covers these branches (a pattern such as *_Base_Dev, or list them), with the checklist below." if none_ else None, "protection" if none_ else None))
        if weak:
            A(_f("br.pr", area, "high", "fail", "Deployment branches that do not require a pull request", names(weak), "Turn on 'Require a pull request before merging' for these branches.", "protection"))
        direct = [b for b in db_ if b["direct"]]
        if any(b["commits"] for b in db_):
            A(_f("br.direct", area, "high" if none_ else "medium", "fail" if direct else "pass", "Commits go through a PR on deployment branches",
                 "Straight to the branch with no PR in the period: " + "; ".join(f"{b['label']} {b['direct']} of {b['commits']}" for b in direct) if direct else "Every commit came through a PR.",
                 "Work on a feature branch and merge by PR, so every change that ships is reviewed." if direct else None))
        idle = [b for b in db_ if not b["commits"]]
        if idle:
            A(_f("br.idle", area, "low", "warn", "Deployment branches with no commits in the period", names(idle), "Fine if the app is stable; archive branches nobody uses."))

    # --- CI
    area = "CI / automation"
    if "contents" in gaps:
        A(_f("ci.unknown", area, "high", "unknown", "Repo files could not be read", "CI, files and stack were not checked.", "Give the token 'Contents: read'."))
    else:
        if not ci_any:
            A(_f("ci.exists", area, "high", "fail", "No CI at all", "Nothing builds or tests a PR automatically. Reviewers are the only safety net.", "Add the starter workflow below, then make it a required check.", "ci"))
        elif not wfs:
            A(_f("ci.exists", area, "high", "pass", "CI present", f"Uses {', '.join(facts['other_ci'])} (workflow contents are not inspected)."))
        else:
            A(_f("ci.exists", area, "high", "pass", "CI present", f"{len(wfs)} GitHub Actions workflow(s): {', '.join(w['name'] for w in wfs[:5])}."))
            A(_f("ci.pr", area, "high", "pass" if pr_wfs else "fail", "CI runs on pull requests", "" if pr_wfs else "Workflows exist but none triggers on pull_request, so PRs get no feedback before merge.", None if pr_wfs else "Add `on: pull_request` to the build/test workflow.", None if pr_wfs else "ci"))
            for key, sev, label, hint in (("test", "high", "Automated tests run in CI", "Run the test suite on every PR."), ("lint", "medium", "Lint / format check runs in CI", "Add a lint step."), ("build", "medium", "Build runs in CI", "Build in CI so a broken build is caught before merge.")):
                if key == "test" and not (files["tests_dir"] or "test" in facts["node_scripts"]) and key not in kinds:
                    A(_f("ci.test", area, "high", "fail", "No tests found and none run in CI", "No test folder, no test script, no test step. Quality depends on manual checking.", "Start with a few tests for the critical paths, then run them in CI.", "ci"))
                    continue
                ok = key in pr_kinds
                A(_f(f"ci.{key}", area, sev, "pass" if ok else "fail", label, "" if ok else f"No PR workflow does this ({key}).", None if ok else hint, None if ok else "ci"))
            if files["tsconfig"]:
                A(_f("ci.typecheck", area, "low", "pass" if "typecheck" in pr_kinds or "build" in pr_kinds else "fail", "Type check runs in CI", "", None if "typecheck" in pr_kinds or "build" in pr_kinds else "Add `npx tsc --noEmit`."))
        runs = facts.get("runs")
        if runs and runs["total"] >= 10:
            rate = runs["failed"] / runs["total"]
            A(_f("ci.health", area, "medium", "fail" if rate > 0.4 else "warn" if rate > 0.2 else "pass", "CI is trusted (not constantly red)", f"{runs['failed']} of the last {runs['total']} runs failed ({rate:.0%}).", "Fix or delete flaky jobs: a CI that is always red gets ignored." if rate > 0.2 else None))
        elif runs is None and wfs:
            A(_f("ci.health", area, "medium", "unknown", "Workflow run history not readable", "", "Give the token 'Actions: read'."))
        if beh["merged"] >= 3 and ci_any:
            red = beh["merged_red_ci"]
            A(_f("pr.redci", "Team behaviour", "high", "fail" if red else "pass", "PRs merged with failing CI", f"{red} of {beh['merged']} merged PRs had red CI at merge (this includes deploy-preview failures such as Vercel, so check which job was red)." if red else "No red-CI merges in the period.", "Make CI a required check so this stops being possible." if red else None))

    # --- security
    area = "Security"
    scan_kinds = {k for w in wfs for k in w["kinds"] if k == "security"}
    scanning = bool(scan_kinds) or facts["code_scanning"]["state"] == "on"
    if facts["code_scanning"]["state"] == "unknown" and not scan_kinds and wfs:
        A(_f("sec.scan", area, "medium", "unknown", "Code scanning status not readable", "", "Give the token 'Code scanning alerts: read'."))
    else:
        A(_f("sec.scan", area, "medium", "pass" if scanning else "fail", "Automated code/dependency scanning", "" if scanning else "No CodeQL, Semgrep, Snyk, Trivy or similar is configured.", None if scanning else "Add CodeQL (free for public repos and GitHub Advanced Security).", None if scanning else "codeql"))
    upd = files["dependabot"] or files["renovate"]
    A(_f("sec.updates", area, "medium", "pass" if upd else "fail", "Automatic dependency updates", "" if upd else "No dependabot.yml or Renovate config: dependencies only change when someone remembers.", None if upd else "Add .github/dependabot.yml.", None if upd else "dependabot"))
    sec_state = facts["repo"].get("secret_scanning")
    gl = any(re.search("gitleaks|trufflehog", w["path"] + " ".join(w["kinds"]), re.I) for w in wfs)
    if sec_state == "enabled" or gl or facts["secret_alerts"]["state"] == "on":
        A(_f("sec.secrets", area, "medium", "pass", "Secret scanning on", ""))
    elif sec_state == "disabled" or facts["secret_alerts"]["state"] == "off":
        A(_f("sec.secrets", area, "medium", "fail", "Secret scanning is off", "A leaked key would not be flagged.", "Settings > Code security > enable secret scanning and push protection (or add gitleaks).", "gitleaks"))
    else:
        A(_f("sec.secrets", area, "medium", "unknown", "Secret scanning status not readable", "", "Give the token 'Secret scanning alerts: read', or check Settings > Code security."))
    for key, label in (("secret_alerts", "Open secret-scanning alerts"), ("code_scanning", "Open code-scanning alerts"), ("dependabot_alerts", "Open dependency alerts")):
        a = facts[key]
        if a["state"] == "on":
            bad = a["open"] > 0
            sev = "critical" if key == "secret_alerts" and bad else "high" if bad and set(a.get("severities", [])) & {"critical", "high"} else "medium"
            A(_f(f"sec.{key}", area, sev, "fail" if bad else "pass", label, f"{a['open']} open" + (f" ({', '.join(a['severities'])})" if a.get("severities") else "") if bad else "None open.", "Triage and close them." if bad else None))
    if facts["risky_files"]:
        A(_f("sec.files", area, "critical", "fail", "Secrets or private files are committed", "Tracked: " + ", ".join(facts["risky_files"][:6]), "Remove them from git, rotate any real secret (git history keeps them), and add them to .gitignore."))
    else:
        A(_f("sec.files", area, "critical", "pass", "No obvious secrets or private files tracked", ""))
    if facts["junk_dirs"]:
        A(_f("sec.junk", area, "low", "fail", "Generated folders committed", ", ".join(facts["junk_dirs"]), "Delete from git and add to .gitignore."))

    # --- hygiene
    area = "Repo hygiene"
    def hy(fid, sev, ok, title, bad, action, tpl=None):
        A(_f(fid, area, sev, "pass" if ok else "fail", title, "" if ok else bad, None if ok else action, None if ok else tpl))
    if "contents" not in gaps:
        hy("hy.readme", "medium", files["readme"], "README present", "New joiners cannot tell what this is or how to run it.", "Add a README: purpose, setup, run, test, deploy.")
        hy("hy.gitignore", "medium", files["gitignore"], ".gitignore present", "Build output and secrets are easy to commit by accident.", "Add a .gitignore for the stack.")
        hy("hy.owners", "medium", files["codeowners"], "CODEOWNERS defined", "Nobody is automatically asked to review changes.", "Add .github/CODEOWNERS.", "codeowners")
        hy("hy.template", "low", files["pr_template"], "Pull request template", "PR descriptions vary in quality; no prompt for testing notes.", "Add .github/pull_request_template.md.", "pr_template")
        if "node" in stack:
            hy("hy.lock", "medium", files["lockfile"], "Dependency lockfile committed", "Builds are not reproducible.", "Commit the lockfile.")
        if not repo.get("private"):
            hy("hy.license", "low", bool(files["license"] or repo.get("license")), "License present", "A public repo with no license is not legally reusable.", "Add a LICENSE file.")
            hy("hy.security", "low", files["security"], "SECURITY.md (how to report a vulnerability)", "No private way to report a vulnerability.", "Add SECURITY.md.")
    area = "Settings"
    A(_f("set.autodelete", area, "low", "pass" if repo.get("delete_branch_on_merge") else "fail", "Merged branches deleted automatically", "" if repo.get("delete_branch_on_merge") else "Merged branches pile up.", None if repo.get("delete_branch_on_merge") else "Settings > General > 'Automatically delete head branches'."))
    if facts.get("branch_count") and facts["branch_count"] >= 30:
        A(_f("set.branches", area, "low", "fail", "Many branches", f"{facts['branch_count']}+ branches.", "Delete merged and abandoned branches."))
    if facts.get("admins") is None:
        A(_f("set.admins", area, "medium", "unknown", "Admin list not readable", "", "Give the token 'Administration: read'."))
    else:
        n = len(facts["admins"])
        A(_f("set.admins", area, "medium", "fail" if n > 4 else "pass", "Few repo admins", f"{n} admins: {', '.join(facts['admins'][:8])}." if n > 4 else f"{n} admin(s).", "Admin means bypassing every rule. Reduce it to the people who must have it." if n > 4 else None))
    idle = _days_since(repo.get("pushed_at"))
    if idle is not None and idle > 180:
        A(_f("set.stale", area, "low", "fail", "Looks abandoned", f"No push for {idle} days.", "Archive it if it is finished; archived repos need no audit."))

    # --- how the team really behaves
    area = "Team behaviour"
    if beh["merged"] >= 3:
        pct = beh["merged_no_approval"] / beh["merged"]
        A(_f("pr.approval", area, "high" if pct > 0.5 else "medium", "fail" if pct > 0.2 else "pass", "PRs merged with an approval", f"{beh['merged_no_approval']} of {beh['merged']} merged PRs ({pct:.0%}) had no approving review from someone else." if pct > 0.2 else f"{beh['merged'] - beh['merged_no_approval']} of {beh['merged']} approved.", "Require approvals in the branch rules so this cannot happen." if pct > 0.2 else None))
        if beh["self_merged"]:
            A(_f("pr.self", area, "low", "warn", "Authors merging their own PRs", f"{beh['self_merged']} of {beh['merged']} merged by their author.", "Fine with an approval first; risky without."))
    if beh["direct_pushes"]:
        A(_f("pr.direct", area, "high" if state == "none" else "medium", "fail", "Direct pushes to the default branch", f"{beh['direct_pushes']} commit(s) went straight to {branch} in the period, skipping review.", "Block them with the branch rules (and stop bypass for admins)."))
    elif beh["prs"] >= 3:
        A(_f("pr.direct", area, "high", "pass", "No direct pushes", "Everything went through PRs."))
    if beh["prs"] >= 5 and ci_any and beh["no_ci_status"] / beh["prs"] > 0.5:
        A(_f("pr.noci", area, "medium", "fail", "PRs get no CI result", f"{beh['no_ci_status']} of {beh['prs']} PRs show no CI status.", "Check the workflows really trigger on pull_request and are not path-filtered away."))
    res = _score(out, facts)
    return {"findings": out, "templates": make_templates(facts), **res}


def _score(findings, facts):
    pen = chk = unk = 0
    for f in findings:
        w = WEIGHT[f["severity"]]
        if f["status"] == "unknown":
            unk += 1
        else:
            chk += 1
            pen += w if f["status"] == "fail" else w / 2 if f["status"] == "warn" else 0
    score = max(0, round(100 - pen))
    grade = "A" if score >= 90 else "B" if score >= 80 else "C" if score >= 70 else "D" if score >= 55 else "F"
    return {"score": score, "grade": grade, "coverage": round(100 * chk / (chk + unk)) if chk + unk else 0,
            "counts": {s: sum(1 for f in findings if f["status"] == "fail" and f["severity"] == s) for s in SEV_ORDER},
            "permission_gaps": [{"key": g, "needs": PERMISSIONS.get(g, g)} for g in facts.get("gaps", [])]}


# ------------------------------------------------------------------ templates (copy-paste starting points)
def make_templates(facts):
    stack, b = facts["stack"], facts["branch"]
    T = {}
    mgr = facts.get("node_manager", "npm")
    scripts = facts.get("node_scripts", [])
    steps = []
    if "node" in stack:
        install = {"npm": "npm ci", "yarn": "yarn install --frozen-lockfile", "pnpm": "pnpm install --frozen-lockfile"}[mgr]
        run = {"npm": "npm run", "yarn": "yarn", "pnpm": "pnpm"}[mgr]
        steps.append(f"      - uses: actions/setup-node@v4\n        with:\n          node-version: 20\n          cache: {mgr}\n      - run: {install}")
        for s in ("lint", "typecheck", "test", "build"):
            if s in scripts:
                steps.append(f"      - run: {run} {s}")
        if len(steps) == 1:
            steps.append(f"      - run: {run} build --if-present" if mgr == "npm" else f"      - run: {run} build")
    elif "python" in stack:
        steps.append("      - uses: actions/setup-python@v5\n        with:\n          python-version: '3.12'\n          cache: pip\n      - run: pip install -r requirements.txt\n      - run: pip install ruff pytest\n      - run: ruff check .\n      - run: pytest -q")
    elif "go" in stack:
        steps.append("      - uses: actions/setup-go@v5\n        with:\n          go-version-file: go.mod\n      - run: go vet ./...\n      - run: go test ./...\n      - run: go build ./...")
    elif "java" in stack:
        steps.append("      - uses: actions/setup-java@v4\n        with:\n          distribution: temurin\n          java-version: 21\n          cache: maven\n      - run: mvn -B verify")
    elif "dotnet" in stack:
        steps.append("      - uses: actions/setup-dotnet@v4\n        with:\n          dotnet-version: 8.0.x\n      - run: dotnet build --no-incremental\n      - run: dotnet test")
    else:
        steps.append("      - run: echo 'Add your build and test commands here'")
    T["ci"] = {"title": "CI: build, lint and test every PR", "filename": ".github/workflows/ci.yml", "lang": "yaml",
               "content": f"name: CI\non:\n  pull_request:\n  push:\n    branches: [{b}]\npermissions:\n  contents: read\nconcurrency:\n  group: ci-${{{{ github.ref }}}}\n  cancel-in-progress: true\njobs:\n  ci:\n    runs-on: ubuntu-latest\n    timeout-minutes: 15\n    steps:\n      - uses: actions/checkout@v4\n" + "\n".join(steps) + "\n",
               "note": "Adjust to the project's real commands. Afterwards add the job name `ci` as a required status check."}
    lang = {"node": "javascript-typescript", "python": "python", "go": "go", "java": "java-kotlin", "dotnet": "csharp", "ruby": "ruby"}
    langs = ", ".join(sorted({lang[s] for s in stack if s in lang})) or "javascript-typescript"
    T["codeql"] = {"title": "CodeQL code scanning", "filename": ".github/workflows/codeql.yml", "lang": "yaml",
                   "content": f"name: CodeQL\non:\n  pull_request:\n  push:\n    branches: [{b}]\n  schedule:\n    - cron: '0 3 * * 1'\njobs:\n  analyze:\n    runs-on: ubuntu-latest\n    permissions:\n      security-events: write\n      contents: read\n    strategy:\n      matrix:\n        language: [{langs}]\n    steps:\n      - uses: actions/checkout@v4\n      - uses: github/codeql-action/init@v3\n        with:\n          languages: ${{{{ matrix.language }}}}\n      - uses: github/codeql-action/autobuild@v3\n      - uses: github/codeql-action/analyze@v3\n",
                   "note": "Free on public repos; private repos need GitHub Advanced Security. Otherwise use Semgrep or Trivy."}
    eco = [("npm", "node"), ("pip", "python"), ("gomod", "go"), ("maven", "java"), ("nuget", "dotnet"), ("bundler", "ruby"), ("composer", "php"), ("docker", "docker")]
    items = "".join(f"  - package-ecosystem: {e}\n    directory: /\n    schedule:\n      interval: weekly\n    open-pull-requests-limit: 5\n" for e, s in eco if s in stack) or "  - package-ecosystem: github-actions\n    directory: /\n    schedule:\n      interval: weekly\n"
    if any(s in stack for s in ("node", "python", "go", "java")):
        items += "  - package-ecosystem: github-actions\n    directory: /\n    schedule:\n      interval: weekly\n"
    T["dependabot"] = {"title": "Dependabot version updates", "filename": ".github/dependabot.yml", "lang": "yaml", "content": f"version: 2\nupdates:\n{items}", "note": "Weekly PRs for outdated dependencies; keep the limit low so they do not flood reviewers."}
    T["gitleaks"] = {"title": "Secret scanning with gitleaks", "filename": ".github/workflows/gitleaks.yml", "lang": "yaml",
                     "content": "name: gitleaks\non:\n  pull_request:\n  push:\n    branches: [" + b + "]\njobs:\n  scan:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n        with:\n          fetch-depth: 0\n      - uses: gitleaks/gitleaks-action@v2\n        env:\n          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n",
                     "note": "Also turn on GitHub secret scanning and push protection in Settings > Code security."}
    owners = (facts.get("admins") or ["your-github-user"])[:2]
    T["codeowners"] = {"title": "CODEOWNERS", "filename": ".github/CODEOWNERS", "lang": "text",
                       "content": "# Everything needs a reviewer from the owners below. Narrow it by folder as the team grows.\n* " + " ".join("@" + o for o in owners) + "\n# /infra/  @platform-team\n# /docs/   @docs-team\n",
                       "note": "Replace with the real owners (people or teams), then enable 'Require review from Code Owners'."}
    T["pr_template"] = {"title": "Pull request template", "filename": ".github/pull_request_template.md", "lang": "markdown",
                        "content": "## What and why\n<!-- One or two sentences: what changed and why. Link the ticket. -->\n\n## How it was tested\n<!-- Commands run, screenshots, cases covered. 'Not tested' is an acceptable answer only with a reason. -->\n\n## Checklist\n- [ ] Tests added or updated\n- [ ] No secrets, debug code or unrelated changes\n- [ ] Docs / config updated if behaviour changed\n- [ ] Small enough to review in one sitting\n",
                        "note": "Short on purpose: a long template is skipped."}
    T["protection"] = {"title": f"Recommended rules for {b}", "filename": "Settings > Rules > Rulesets > New branch ruleset", "lang": "text",
                       "content": f"Target: default branch ({b})\n\n[x] Restrict deletions\n[x] Block force pushes\n[x] Require a pull request before merging\n      - Required approvals: 1 (2 for payment/auth/infra code)\n      - Dismiss stale approvals when new commits are pushed\n      - Require review from Code Owners (once CODEOWNERS exists)\n      - Require conversation resolution\n[x] Require status checks to pass\n      - add the CI job(s), e.g. `ci`\n      - Require branches to be up to date (optional, slows merging)\n[x] Do not allow bypassing (leave the bypass list empty, or only a break-glass admin)\n",
                       "note": "Rulesets and classic branch protection both work; use one, not both."}
    return T


def actions(findings):
    """The failing findings, most severe first, as the to-do list."""
    return sorted([f for f in findings if f["status"] in ("fail", "warn")], key=lambda f: (SEV_ORDER[f["severity"]], f["id"]))


# ------------------------------------------------------------------ storage
def save(db, facts, result, job_id=None, when=None):
    when = when or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    cur = db.execute("INSERT INTO repo_audits(full_name, run_at, job_id, score, grade, coverage, counts, permission_gaps, facts, findings, templates) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (facts["full_name"], when, job_id, result["score"], result["grade"], result["coverage"], json.dumps(result["counts"]),
                      json.dumps(result["permission_gaps"]), json.dumps(facts), json.dumps(result["findings"]), json.dumps(result["templates"])))
    db.execute("DELETE FROM repo_audits WHERE full_name=? AND id NOT IN (SELECT id FROM repo_audits WHERE full_name=? ORDER BY id DESC LIMIT 20)", (facts["full_name"], facts["full_name"]))
    return cur.lastrowid


def latest(db):
    """Summary of the newest audit of every repo, plus the cross-repo to-do list (the same failure across repos grouped)."""
    rows = db.execute("SELECT a.* FROM repo_audits a WHERE a.id=(SELECT max(id) FROM repo_audits b WHERE b.full_name=a.full_name) ORDER BY a.score, a.full_name").fetchall()
    repos, groups = [], {}
    for r in rows:
        fs = json.loads(r["findings"])
        prev = db.execute("SELECT score FROM repo_audits WHERE full_name=? AND id<? ORDER BY id DESC LIMIT 1", (r["full_name"], r["id"])).fetchone()
        facts = json.loads(r["facts"])
        repos.append({"full_name": r["full_name"], "run_at": r["run_at"], "score": r["score"], "grade": r["grade"], "coverage": r["coverage"], "counts": json.loads(r["counts"]),
                      "gaps": json.loads(r["permission_gaps"]), "previous_score": prev[0] if prev else None, "stack": facts.get("stack", []), "private": facts["repo"].get("private"),
                      "protected": facts.get("protection_state"), "ci": bool(facts.get("workflows") or facts.get("other_ci")), "archived": facts["repo"].get("archived")})
        for f in actions(fs):
            g = groups.setdefault(f["id"], {"id": f["id"], "title": f["title"], "area": f["area"], "severity": f["severity"], "action": f["action"], "template": f["template"], "repos": []})
            g["repos"].append(r["full_name"])
    todo = sorted(groups.values(), key=lambda g: (SEV_ORDER[g["severity"]], -len(g["repos"]), g["id"]))
    gaps = {}
    for r in repos:
        for g in r["gaps"]:
            gaps.setdefault(g["key"], {"key": g["key"], "needs": g["needs"], "repos": 0})["repos"] += 1
    return {"repos": repos, "todo": todo, "permission_gaps": list(gaps.values()),
            "average": round(sum(r["score"] for r in repos) / len(repos)) if repos else None, "last_run": max((r["run_at"] for r in repos), default=None)}


def detail(db, full_name):
    r = db.execute("SELECT * FROM repo_audits WHERE full_name=? ORDER BY id DESC LIMIT 1", (full_name,)).fetchone()
    if not r:
        return None
    hist = [{"run_at": h["run_at"], "score": h["score"], "grade": h["grade"]} for h in db.execute("SELECT run_at, score, grade FROM repo_audits WHERE full_name=? ORDER BY id", (full_name,))]
    fs = json.loads(r["findings"])
    return {"full_name": full_name, "run_at": r["run_at"], "score": r["score"], "grade": r["grade"], "coverage": r["coverage"], "counts": json.loads(r["counts"]),
            "permission_gaps": json.loads(r["permission_gaps"]), "facts": json.loads(r["facts"]), "findings": fs, "actions": actions(fs), "templates": json.loads(r["templates"]), "history": hist}
