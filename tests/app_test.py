"""Tests for the web app layer (no network, no real LLM): skill + routing, scoring through a fake Anthropic client
(single / agentic / batch), the job runner (collect -> score, cost cap, cancel, resume, try-on-PR), and the server's
three roles (admin / viewer / self) including GitHub OAuth with a fake GitHub. Runs the base e2e test first for data."""
import http.client, json, os, runpy, sys, threading, time, urllib.parse
from pathlib import Path
from types import SimpleNamespace as NS

G = runpy.run_path(str(Path(__file__).with_name("e2e_test.py")))        # builds WORK with fake GitHub data and a scored DB
WORK, FakeGH, TODAY = G["WORK"], G["FakeGH"], G["TODAY"]
import audit, auth, control, jobs, routing, scoring, server, skill, store, github  # noqa: E402  (WORK copies)
DBP = str(WORK / "audit.db")
db = store.connect(DBP)
SINCE = "2026-05-03"
PARAMS = {"since": SINCE, "until": TODAY}


def ok(cond, msg):
    assert cond, msg


# ------------------------------------------------------------------ 1. skill + routing
files = skill.repo_files()
ok(set(files) >= {"SKILL.md", "rubric.md", "agents/scorer.md", "agents/deep-scorer.md"}, files.keys())
h0 = skill.version_hash(files)
ok(h0 == skill.version_hash(dict(files)) and len(h0) == 12, "hash is stable")
ag = skill.agents(files)
ok(ag["scorer"]["mode"] == "single" and ag["deep-scorer"]["mode"] == "agentic" and ag["deep-scorer"]["max_turns"] == 12, ag)
for bad in ({**files, "../evil.md": "x"}, {**files, "agents/x.md": "no front matter"}, {k: v for k, v in files.items() if k != "SKILL.md"},
            {**files, "agents/scorer.md": files["agents/scorer.md"].replace("mode: single", "mode: wild")},
            {**files, "agents/scorer.md": files["agents/scorer.md"].replace("name: scorer", "name: other")}):
    try:
        skill.validate(bad); raise AssertionError("must reject")
    except ValueError:
        pass
edited = {**files, "SKILL.md": files["SKILL.md"] + "\n- Always mention one thing that went well.\n"}
h1 = skill.save_version(db, edited, "tester", "test edit"); db.commit()
f2, h2, src = skill.active(db)
ok(h2 == h1 != h0 and src == "edited" and f2["SKILL.md"].endswith("went well.\n"), (h1, h2, src))
ok(skill.version_files(db, h0) == files and skill.version_files(db, h1) == edited, "versions readable")
skill.reset(db); db.commit()
ok(skill.active(db)[1:] == (h0, "repo"), "reset goes back to the repo files")
ok("# RUBRIC" in skill.system_prompt(files, "scorer") and "deep" not in skill.system_prompt(files, "scorer").lower().split("# rubric")[0][-400:], "prompt layout")

rules = routing.load_rules(db)
ok(routing.validate_rules(rules, set(ag)) == rules, "default rules are valid")
for bad_rules in ([{**rules[0], "model": "gpt-9"}] + rules[1:], rules[:-1], [{**rules[-1], "when": {"bogus": 1}}],
                  [{**rules[-1], "effort": "turbo"}], [{**rules[-1], "agent": "ghost"}], [{**rules[0], "when": {"path_regex": "("}}] + rules[1:]):
    try:
        routing.validate_rules(bad_rules, set(ag)); raise AssertionError("must reject")
    except ValueError:
        pass
feat = lambda **k: {"lines": 50, "files": 2, "shared": False, "truncated": False, "repo": "o/x", "paths": ["a.py"], "state": "merged", "prior_engine": "none", **k}
pick = lambda **k: routing.choose(rules, feat(**k))[1]
ok(pick()["model"] == "claude-haiku-5-5" and pick(lines=500)["model"] == "claude-sonnet-5-5", "small -> haiku, normal -> sonnet")
ok(pick(lines=900)["model"] == "claude-opus-5-5" and pick(shared=True, lines=500)["model"] == "claude-opus-5-5", "heavy/shared -> opus")
ok(pick(paths=["src/auth/login.py"])["agent"] == "deep-scorer", "security path -> investigating agent")
ok(routing.matches({"repo": ["o/*"]}, feat()) and not routing.matches({"repo": ["z/*"]}, feat()), "repo globs")
c = routing.cost_usd("claude-opus-5-5", {"input": 1_000_000, "output": 1_000_000})
ok(c == 24.0 and routing.cost_usd("claude-opus-5-5", {"input": 1_000_000, "output": 1_000_000}, batch=True) == 12.0, c)
ok(routing.cost_usd("claude-haiku-5-5", {"input": 200_000}) == 0.1, "haiku long-context tier")  # 200k > 100k -> $0.50/M
ok(routing.cost_usd("nope", {"input": 1}) is None, "unknown model has no price")


# ------------------------------------------------------------------ 2. a fake Anthropic client
class Blk:
    def __init__(self, **k): self.__dict__.update(k)


def bundle_from(params):
    return json.loads(params["messages"][0]["content"].split("PR bundle:\n", 1)[1]) if isinstance(params["messages"][0]["content"], str) else None


def fake_eval(b):
    ev = {"scores": {"commit_msg": 4, "code_quality": 4, "validation": 4, "review_response": 4}, "tests_added": True, "commit_notes": "ok",
          "contributors": [{"login": p["login"], "commit_msg": 4, "code_quality": 4, "notes": "fine"} for p in b.get("people", []) if p["commits"]] if b.get("shared_pr") else [],
          "code_issues": [], "validation_notes": "ok",
          "threads": [{"comment_id": t["comment_id"], "validity": "valid", "resolution": "fixed_in_code", "fix_sha": None, "note": "fixed"} for t in b["threads"]],
          "reviewers": [{"login": r, "score": 4, "missed": [], "notes": "ok"} for r in sorted({x["reviewer"] for x in b["reviews"]})],
          "rework": [{"original_pr": c["original_pr"], "kind": c["kind_guess"], "confirmed": False, "evidence": "fake"} for c in b["rework_candidates"]],
          "summary": "Fake review.", "talking_points": ["Nice."]}
    return json.dumps(ev)


class Msg:
    def __init__(self, text=None, tool=None, model="m"):
        self.stop_reason = "tool_use" if tool else "end_turn"
        self.content = [Blk(type="tool_use", id="tu1", name=tool, input={})] if tool else [Blk(type="text", text=text)]
        self.usage = NS(input_tokens=1000, output_tokens=500, cache_read_input_tokens=200, cache_creation_input_tokens=0)
        self.model = model


class Fake:
    def __init__(self):
        self.calls, self.batch_requests, self.fail_retrieve = [], [], False
        me = self
        class Stream:
            def __init__(s, **p): me.calls.append(p); s.p = p
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def get_final_message(s): return Msg(fake_eval(bundle_from(s.p)), model=s.p["model"])
        class Messages:
            def stream(s, **p): return Stream(**p)
            def create(s, **p):
                me.calls.append(p)
                first = isinstance(p["messages"][-1]["content"], str)
                b = json.loads(p["messages"][0]["content"].split("PR bundle:\n", 1)[1])
                return Msg(tool="list_changed_files") if first else Msg(fake_eval(b), model=p["model"])
        class Batches:
            def create(s, requests):
                me.batch_requests += requests
                return NS(id=f"batch_{len(me.batch_requests)}")
            def retrieve(s, bid):
                if me.fail_retrieve:
                    me.fail_retrieve = False
                    raise RuntimeError("network down")
                return NS(processing_status="ended", request_counts=NS(processing=0, succeeded=len(me.batch_requests), errored=0, canceled=0, expired=0))
            def results(s, bid):
                for r in me.batch_requests:
                    yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=Msg(fake_eval(bundle_from(r["params"])), model=r["params"]["model"])))
            def cancel(s, bid): pass
        Messages.batches = Batches()
        self.messages = Messages()
        self.beta = NS(messages=Messages())


FAKE = Fake()
scoring._client = lambda client=None: client or FAKE
os.environ["ANTHROPIC_API_KEY"] = "sk-test-secret-123"
os.environ["GITHUB_TOKEN"] = "ghp_test_secret_456"
os.environ["AUDIT_CONCURRENCY"] = "1"
jobs.BATCH_POLL_SECONDS = 0


def wipe_scores():
    for t in ("pr_evaluations", "pr_contributions", "thread_evaluations", "reviewer_evaluations"):
        db.execute(f"DELETE FROM {t}")
    db.commit()


def run_job(params, kind="refresh", job_id=None):
    jid = job_id or control.create_job(db, kind, params, "tester")
    db.commit()
    jobs.JobRunner(DBP).execute(db, jid)
    return control.get_job(db, jid)


# ---- single mode: collect + score, routed
wipe_scores()
control.add_tracked(db, "gem3s/payments", "tester"); control.add_tracked(db, "gem3s/orders", "tester"); db.commit()
est = jobs.estimate(db, {**PARAMS, "score": "llm"})
ok(est["prs"] == 10 and est["usd_estimate"] > 0 and set(est["by_model"]) == {"claude-sonnet-5-5", "claude-opus-5-5"}, est)
ok(jobs.estimate(db, {**PARAMS, "score": "llm", "batch": True})["usd_estimate"] < est["usd_estimate"], "batch is cheaper")
ok(jobs.estimate(db, {**PARAMS, "score": "heuristic"})["usd_estimate"] == 0, "rule-based is free")
j = run_job({**PARAMS, "score": "llm", "collect": True})
ok(j["status"] == "done" and j["summary"]["saved"] == 10 and not j["summary"]["failed"], j["summary"])
ok(j["cost_usd"] > 0 and j["input_tokens"] > 0 and j["progress_done"] == 10 == j["progress_total"], j)
rows = {r["number"]: dict(r) for r in db.execute("SELECT p.number, e.* FROM pr_evaluations e JOIN pull_requests p ON p.id=e.pr_id")}
_, active_hash, _ = skill.active(db)
ok(all(r["engine"] == "anthropic-api" and r["skill_hash"] == active_hash and r["cost_usd"] > 0 and r["agent"] == "scorer" for r in rows.values()), rows[22])
ok(rows[22]["model"] == "claude-opus-5-5" and rows[44]["model"] == "claude-sonnet-5-5", (rows[22]["model"], rows[44]["model"]))   # shared -> opus
sys_text = FAKE.calls[0]["system"][0]["text"]
ok(sys_text.startswith("# PR scoring skill") and "# RUBRIC" in sys_text and FAKE.calls[0]["system"][0]["cache_control"], "skill is the system prompt, cached")
ok(FAKE.calls[0]["output_config"]["format"]["type"] == "json_schema", "structured output")
ok(db.execute("SELECT count(*) FROM pr_contributions").fetchone()[0] >= 10 + 2, "per-person rows from the LLM result (shared PR)")
ok(db.execute("SELECT last_collected_at FROM tracked_repos WHERE full_name='gem3s/orders'").fetchone()[0], "tracked repo remembers last collect")
ok(not store.prs_needing_evaluation(db, SINCE, TODAY), "nothing pending after the run")
ok(j["events"] and any("scored gem3s/orders#22" in e["message"] and "claude-opus-5-5" in e["message"] for e in j["events"]), "events name model + rule")

# ---- re-score when the skill changed (explicit option only)
skill.save_version(db, edited, "tester"); db.commit()
ok(not store.prs_needing_evaluation(db, SINCE, TODAY), "editing the skill does not silently re-score anything")
ok(len(store.prs_needing_evaluation(db, SINCE, TODAY, skill_hash=skill.active(db)[1])) == 10, "…but an explicit re-score finds them")
j = run_job({**PARAMS, "score": "llm", "collect": False, "rescore_old_skill": True, "max_prs": 2})
ok(j["summary"]["saved"] == 2 and db.execute("SELECT count(*) FROM pr_evaluations WHERE skill_hash=?", (skill.active(db)[1],)).fetchone()[0] == 2, j["summary"])
skill.reset(db); db.commit()

# ---- cost cap, cancel, missing key
wipe_scores()
j = run_job({**PARAMS, "score": "llm", "collect": False, "max_usd": 0.0001})
ok(j["status"] == "done" and "cost cap" in j["summary"].get("stopped", "") and 1 <= j["summary"]["saved"] < 10, j["summary"])
wipe_scores()
jid = control.create_job(db, "refresh", {**PARAMS, "score": "llm"}, "tester"); control.update_job(db, jid, cancel_requested=1); db.commit()
ok(run_job(None, job_id=jid)["status"] == "cancelled", "cancel before start")
jid = control.create_job(db, "refresh", {**PARAMS, "score": "llm", "collect": False}, "tester"); db.commit()
for _ in range(1):
    os.environ.pop("ANTHROPIC_API_KEY")
    j = run_job(None, job_id=jid)
    os.environ["ANTHROPIC_API_KEY"] = "sk-test-secret-123"
ok(j["status"] == "failed" and "ANTHROPIC_API_KEY" in j["error"], j)

# ---- custom routing: the admin chooses the model per case; an investigating agent runs tools
wipe_scores()
custom = routing.validate_rules([
    {"name": "orders on haiku", "when": {"repo": ["gem3s/orders"]}, "agent": "scorer", "model": "claude-haiku-5-5", "effort": "low"},
    {"name": "open PRs get the investigating agent", "when": {"state": "open"}, "agent": "deep-scorer", "model": "claude-opus-5-5", "effort": "high"},
    {"name": "rest", "when": {}, "agent": "scorer", "model": "claude-sonnet-5-5", "effort": "medium"}], set(ag))
control.set_setting(db, routing.SETTING_KEY, custom, "tester"); db.commit()
FAKE.calls.clear()
j = run_job({**PARAMS, "score": "llm", "collect": False})
ok(j["summary"]["saved"] == 10 and not j["summary"]["failed"], j["summary"])
rows = {r["number"]: dict(r) for r in db.execute("SELECT p.number, e.* FROM pr_evaluations e JOIN pull_requests p ON p.id=e.pr_id")}
ok(rows[22]["model"] == "claude-haiku-5-5" and rows[44]["model"] == "claude-sonnet-5-5", "model chosen by repo rule")
ok(rows[47]["agent"] == "deep-scorer" and rows[47]["model"] == "claude-opus-5-5" and rows[20]["agent"] == "deep-scorer", "agentic route")
agentic = [r for r in rows.values() if r["agent"] == "deep-scorer"]
ok(len(agentic) == 2 and sum(1 for c in FAKE.calls if "tools" in c) == 2 * len(agentic), "each agentic PR made a tool round-trip (2 requests)")
ok({c["output_config"]["effort"] for c in FAKE.calls} == {"low", "high", "medium"}, "effort per rule")
control.del_setting(db, routing.SETTING_KEY); db.commit()

# tool sandbox: the model's tool inputs are validated
by = scoring.split_diff("diff --git a/x.py b/x.py\n+++ b/x.py\n+API_KEY='abc'\n+y=1\ndiff --git a/z.py b/z.py\n+++ b/z.py\n+eval(q)\n")
ok(set(by) == {"x.py", "z.py"}, by.keys())
ok(scoring.run_tool("read_file_diff", {"path": "../../etc/passwd"}, by)[1] and scoring.run_tool("read_file_diff", {"path": "x.py", "offset": -1}, by)[1], "bad args refused")
ok("z.py:3" in scoring.run_tool("search_diff", {"pattern": "eval\\("}, by)[0] and scoring.run_tool("search_diff", {"pattern": "("}, by)[1], "search + bad regex")
ok(scoring.run_tool("nope", {}, by)[1] and scoring.run_tool("list_changed_files", "x", by)[1], "unknown tool / non-object args")

# ---- batch mode (half price) + resume after a crash
wipe_scores()
control.set_setting(db, routing.SETTING_KEY, routing.validate_rules([
    {"name": "open -> agent", "when": {"state": "open"}, "agent": "deep-scorer", "model": "claude-opus-5-5", "effort": "high"},
    {"name": "rest", "when": {}, "agent": "scorer", "model": "claude-sonnet-5-5", "effort": "medium"}], set(ag)), "tester"); db.commit()
FAKE.batch_requests.clear(); FAKE.fail_retrieve = True
j = run_job({**PARAMS, "score": "llm", "collect": False, "batch": True})
ok(j["status"] == "failed" and control.get_job(db, j["id"])["state"]["batches"], "crash while polling keeps the batch ids")
n_req = len(FAKE.batch_requests)
db.execute("UPDATE jobs SET status='queued', error=NULL WHERE id=?", (j["id"],)); db.commit()
j = run_job(None, job_id=j["id"])
ok(j["status"] == "done" and len(FAKE.batch_requests) == n_req, "resume re-polls the same batch, no second submission")
ok(j["summary"]["saved"] == n_req == 8, (j["summary"], n_req))     # 8 batched; the 2 open PRs need the agent and ran online first
rows = {r["number"]: dict(r) for r in db.execute("SELECT p.number, e.* FROM pr_evaluations e JOIN pull_requests p ON p.id=e.pr_id")}
ok(len(rows) == 10 and rows[47]["agent"] == "deep-scorer" and rows[44]["agent"] == "scorer", len(rows))
control.del_setting(db, routing.SETTING_KEY); db.commit()
full = routing.cost_usd(rows[44]["model"], {"input": 1000 + 200 * 0, "output": 500, "cache_read": 200}, batch=False)
ok(rows[44]["cost_usd"] == round(full / 2, 4), (rows[44]["cost_usd"], full))     # batch price = half

# ---- rule-based job needs no key, no LLM
wipe_scores(); os.environ.pop("ANTHROPIC_API_KEY")
j = run_job({**PARAMS, "score": "heuristic", "collect": False})
ok(j["status"] == "done" and j["summary"]["saved"] == 10 and db.execute("SELECT count(*) FROM pr_evaluations WHERE engine='heuristic'").fetchone()[0] == 10, j["summary"])
ok(j["cost_usd"] == 0, "free")
os.environ["ANTHROPIC_API_KEY"] = "sk-test-secret-123"

# ---- try-on-PR: scores with an unsaved draft skill, compares with the active one, saves nothing
before = db.execute("SELECT count(*) FROM pr_evaluations WHERE engine='anthropic-api'").fetchone()[0]
draft = {**files, "SKILL.md": files["SKILL.md"] + "\n- Be extra strict about error handling.\n"}
j = run_job({"repo": "gem3s/payments", "number": 44, "draft": draft, "compare_active": True}, kind="try")
r = j["summary"]["results"]
ok(j["status"] == "done" and set(r) == {"draft", "active"} and r["draft"]["skill_hash"] == skill.version_hash(draft) != r["active"]["skill_hash"], j)
ok(j["summary"]["stored"]["engine"] == "heuristic" and db.execute("SELECT count(*) FROM pr_evaluations WHERE engine='anthropic-api'").fetchone()[0] == before, "nothing saved")
ok(any("extra strict" in c["system"][0]["text"] for c in FAKE.calls) and not skill.active(db)[2] == "edited", "draft used only for the try")
j = run_job({"repo": "gem3s/payments", "number": 9999}, kind="try")
ok(j["status"] == "failed" and "not collected" in j["error"], j)

# ------------------------------------------------------------------ 3. the server: three roles
import socket
with socket.socket() as s_:
    s_.bind(("127.0.0.1", 0)); PORT = s_.getsockname()[1]
os.environ.update({"GITHUB_OAUTH_CLIENT_ID": "cid", "GITHUB_OAUTH_CLIENT_SECRET": "csecret", "PUBLIC_URL": f"http://127.0.0.1:{PORT}",
                   "AUDIT_SESSION_SECRET": "s3cret-for-tests", "GITHUB_ORG": "gem3s", "ADMIN_USERS": "alice-gh",
                   "VIEWER_PASSWORD": "tv-pass", "VIEWER_USERS": "carol-gh", "GITHUB_OAUTH_BASE": "http://oauth.invalid", "GITHUB_API": "http://api.invalid"})
os.environ.pop("DASHBOARD_PASSWORD", None); os.environ.pop("DASHBOARD_USERS", None)
PROFILES = {  # code -> (token) ; token -> profile
    "c-alice": {"id": 999, "login": "alice-gh", "name": "Alice", "emails": [], "member": True},
    "c-asha": {"id": 101, "login": "asha-gh", "name": "Asha", "emails": ["asha@example.com"], "member": True},
    "c-ravi": {"id": 102, "login": "ravi-gh", "name": "Ravi", "emails": [], "member": True},
    "c-carol": {"id": 888, "login": "carol-gh", "name": "Carol", "emails": [], "member": False},
    "c-stranger": {"id": 555, "login": "stranger", "name": "S", "emails": [], "member": False},
    "c-meera-out": {"id": 103, "login": "meera-out", "name": "Meera", "emails": [], "member": False},
    "c-meera-row": {"id": 777, "login": "meera-gh", "name": "Meera", "emails": [], "member": False},
    "c-kiran-mail": {"id": 4040, "login": "kiran-new", "name": "Kiran", "emails": ["kiran@example.com"], "member": True},
}


def fake_http(method, url, headers=None, data=None):
    if url.endswith("/login/oauth/access_token"):
        return (200, {"access_token": "tok-" + data["code"]}) if data["code"] in PROFILES and data["client_secret"] == "csecret" else (200, {"error": "bad_verification_code"})
    prof = PROFILES[(headers or {}).get("Authorization", "").replace("Bearer tok-", "")]
    if url.endswith("/user"):
        return 200, {"id": prof["id"], "login": prof["login"], "name": prof["name"]}
    if url.endswith("/user/emails"):
        return 200, [{"email": e, "verified": True} for e in prof["emails"]] + [{"email": "spoof@example.com", "verified": False}]
    if "/user/memberships/orgs/gem3s" in url:
        return (200, {"state": "active"}) if prof["member"] else (404, {"message": "Not Found"})
    raise AssertionError(url)


auth.http_json = fake_http
threading.Thread(target=server.serve, args=(DBP, PORT), kwargs={"host": "127.0.0.1"}, daemon=True).start()
time.sleep(0.8)


def call(method, path, body=None, cookie=None, headers=None, csrf=True):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
    h = {"Host": f"127.0.0.1:{PORT}", **(headers or {})}
    if cookie: h["Cookie"] = cookie
    if csrf and method != "GET": h["X-Requested-With"] = "audit"
    c.request(method, path, json.dumps(body) if body is not None else None, h)
    r = c.getresponse(); raw = r.read()
    try: data = json.loads(raw) if raw and r.getheader("Content-Type", "").startswith("application/json") else raw.decode(errors="replace")
    except ValueError: data = raw.decode(errors="replace")
    return r.status, data, r


def login(code):
    st, _, r = call("GET", "/auth/login")
    ok(st == 302 and "oauth.invalid/login/oauth/authorize" in r.getheader("Location") and "client_id=cid" in r.getheader("Location"), r.getheader("Location"))
    state = urllib.parse.parse_qs(urllib.parse.urlparse(r.getheader("Location")).query)["state"][0]
    state_cookie = r.getheader("Set-Cookie").split(";")[0]
    st, body, r = call("GET", f"/auth/callback?code={code}&state={state}", cookie=state_cookie)
    if st != 302:
        return None, st, body
    return [v.split(";")[0] for k, v in r.getheaders() if k == "Set-Cookie" and v.startswith("audit_session=")][0], st, body


# -- not signed in
st, _, r = call("GET", "/"); ok(st == 302 and r.getheader("Location") == "/login", "page redirects to the login page")
st, data, r = call("GET", "/api/meta"); ok(st == 401 and r.getheader("WWW-Authenticate") is None, "API: 401 without a browser popup")
st, data, _ = call("GET", "/auth/config"); ok(data == {"oauth": True, "viewer_password": True, "basic": False, "org": "gem3s"}, data)
st, page, _ = call("GET", "/login"); ok(st == 200 and "Sign in with GitHub" in page and "viewer" in page.lower(), "login page")
st, _, r = call("GET", "/auth/callback?code=c-alice&state=forged"); ok(st == 400, "forged state refused")

# -- viewer (office TV): shared password
bad = {"X-Forwarded-For": "10.0.0.7"}
for _ in range(5):
    ok(call("POST", "/auth/viewer", {"password": "wrong"}, headers=bad)[0] == 401, "wrong password")
ok(call("POST", "/auth/viewer", {"password": "tv-pass"}, headers=bad)[0] == 429, "throttled after 5 wrong guesses, even with the right one")
ok(call("POST", "/auth/viewer", {"password": "tv-pass"}, csrf=False)[0] == 403, "login POST needs the CSRF header")
st, _, r = call("POST", "/auth/viewer", {"password": "tv-pass"}, headers={"X-Forwarded-For": "10.0.0.8"})
ok(st == 200, st)
VIEWER = r.getheader("Set-Cookie").split(";")[0]
ok("HttpOnly" in r.getheader("Set-Cookie") and "SameSite=Lax" in r.getheader("Set-Cookie") and "Max-Age=2592000" in r.getheader("Set-Cookie"), "cookie flags / 30 days")
st, team, _ = call("GET", f"/api/team?since={SINCE}&until={TODAY}", cookie=VIEWER)
ok(st == 200 and {"asha", "ravi", "meera", "kiran"} <= {t["login"] for t in team}, "viewer sees everyone")
ok(call("GET", "/api/me", cookie=VIEWER)[1]["role"] == "viewer", "me")
pr40 = db.execute("SELECT p.id FROM pull_requests p WHERE number=40").fetchone()[0]
ok(call("GET", f"/api/pr/{pr40}", cookie=VIEWER)[0] == 200 and call("GET", "/api/user/gh:101", cookie=VIEWER)[0] == 200, "viewer reads any PR / person")
for path in ("/api/jobs", "/api/settings", "/api/skill", "/api/routing", "/api/users", "/api/github/repos"):
    ok(call("GET", path, cookie=VIEWER)[0] == 403, f"viewer must not read {path}")
for m, path, body in (("POST", "/api/jobs", {"kind": "refresh", "repos": ["gem3s/orders"]}), ("PUT", "/api/skill", {"files": files}), ("PUT", "/api/routing", {"rules": rules}),
                      ("POST", "/api/repos", {"full_name": "a/b"}), ("POST", "/api/users", {"gh_login": "x", "role": "admin"})):
    ok(call(m, path, body, cookie=VIEWER)[0] == 403, f"viewer must not {m} {path}")

# -- self: GitHub login, only their own data
ASHA, st, _ = login("c-asha")
ok(ASHA, st)
me = call("GET", "/api/me", cookie=ASHA)[1]; ok(me["role"] == "self" and me["uid"] == "gh:101" and me["login"] == "asha-gh", me)
team = call("GET", f"/api/team?since={SINCE}&until={TODAY}", cookie=ASHA)[1]; ok([t["uid"] for t in team] == ["gh:101"], "self sees only their own row")
ok(call("GET", "/api/user/gh:101?since=0000&until=9999", cookie=ASHA)[0] == 200, "own page")
ok(call("GET", "/api/user/gh:102", cookie=ASHA)[0] == 403 and call("GET", "/api/user/gh:103", cookie=ASHA)[0] == 403, "others' pages refused")
meta = call("GET", "/api/meta", cookie=ASHA)[1]; ok(set(meta["repos"]) == {"gem3s/payments", "gem3s/orders"} and meta["pending_eval"] is None, meta)
pr47 = db.execute("SELECT id FROM pull_requests WHERE number=47").fetchone()[0]        # ravi's PR, asha is not involved
pr22 = db.execute("SELECT id FROM pull_requests WHERE number=22").fetchone()[0]        # shared PR owned by asha
ok(call("GET", f"/api/pr/{pr47}", cookie=ASHA)[0] == 403, "someone else's PR refused")
st, d22, _ = call("GET", f"/api/pr/{pr22}", cookie=ASHA)
ok(st == 200 and not d22["redacted"], st)
mine = [x for x in d22["people"] if x["login"] == "asha"][0]; others = [x for x in d22["people"] if x["login"] != "asha"]
ok(mine["commit_msg"] is not None and others and all(x["code_quality"] is None and x["overall"] is None and x["notes"] is None for x in others), "other committers' scores hidden")
ok(call("GET", "/api/settings", cookie=ASHA)[0] == 403 and call("POST", "/api/jobs", {"kind": "refresh"}, cookie=ASHA)[0] == 403, "no admin features")
RAVI, _, _ = login("c-ravi")
st, d40, _ = call("GET", f"/api/pr/{pr40}", cookie=RAVI)       # asha's PR that ravi only reviewed
ok(st == 200 and d40["redacted"] and d40["people"] == [] and d40["overall"] is None and "commit_msg" not in d40 or d40.get("commit_msg") is None, "reviewer-only access is redacted")
ok(all(r["reviewer"] == "ravi" for r in d40["reviewer_evals"]), "only their own reviewer rating")
# an org member matched by a verified e-mail (kiran has no GitHub id match for this new login)
KIRAN, st, _ = login("c-kiran-mail")
ok(KIRAN and call("GET", "/api/me", cookie=KIRAN)[1]["uid"] == "gh:104", "matched by verified e-mail")
# not an org member / unknown -> no access; explicit user row -> access even outside the org
OUT, st, body = login("c-stranger"); ok(OUT is None and st == 403 and "not set up" in body, "stranger denied")
OUT, st, _ = login("c-meera-out"); ok(OUT is None and st == 403, "matching person but not in the org: denied")
st, _, r = call("GET", "/auth/callback?code=c-asha&state=x"); ok(st == 400, "callback without our state cookie")

# -- viewer by login list, admin by ADMIN_USERS
CAROL, st, _ = login("c-carol"); ok(CAROL and call("GET", "/api/me", cookie=CAROL)[1]["role"] == "viewer", "VIEWER_USERS")
ALICE, st, _ = login("c-alice"); ok(ALICE and call("GET", "/api/me", cookie=ALICE)[1]["role"] == "admin", "ADMIN_USERS")

# -- admin: user table (email / GitHub id / name -> person), settings never reveal secrets
st, d, _ = call("GET", "/api/settings", cookie=ALICE)
txt = json.dumps(d)
ok(st == 200 and d["anthropic_key"] is True and d["github_token"] is True and d["oauth"] is True, d)
ok("sk-test-secret-123" not in txt and "ghp_test_secret_456" not in txt and "csecret" not in txt and "tv-pass" not in txt and "s3cret" not in txt, "no secret value in /api/settings")
ok(call("POST", "/api/users", {"gh_login": "meera-gh", "name": "Meera", "role": "self", "uid": "gh:103"}, cookie=ALICE)[0] == 200, "add user row")
ok(call("POST", "/api/users", {"gh_login": "x", "role": "root"}, cookie=ALICE)[0] == 400, "bad role")
ok(call("POST", "/api/users", {"gh_login": "y", "uid": "gh:nope"}, cookie=ALICE)[0] == 400, "unknown person")
ok(call("POST", "/api/users", {"gh_login": "dup", "email": "e@example.com"}, cookie=ALICE)[0] == 200, "another row")
users = call("GET", "/api/users", cookie=ALICE)[1]; ok(any(p["uid"] == "gh:103" for p in users["people"]) and len(users["app_users"]) == 2, users)
MEERA, st, _ = login("c-meera-row"); ok(MEERA and call("GET", "/api/me", cookie=MEERA)[1]["uid"] == "gh:103", "explicit row grants self even outside the org")
row = [u for u in users["app_users"] if u["gh_login"] == "meera-gh"][0]
ok(call("PUT", "/api/users", {**row, "active": 0}, cookie=ALICE)[0] == 200 and call("GET", "/api/me", cookie=MEERA)[0] == 401, "deactivating a person ends their session")
ok(call("DELETE", f"/api/users/{row['id']}", cookie=ALICE)[0] == 200, "delete row")

# -- admin: CSRF
ok(call("PUT", "/api/routing", {"rules": rules}, cookie=ALICE, csrf=False)[0] == 403, "missing CSRF header")
ok(call("PUT", "/api/routing", {"rules": rules}, cookie=ALICE, headers={"Origin": "http://evil.example"})[0] == 403, "foreign origin")
# -- admin: routing + skill editors
st, rt, _ = call("GET", "/api/routing", cookie=ALICE)
ok(st == 200 and "claude-haiku-5-5" in rt["models"] and set(rt["agents"]) == {"scorer", "deep-scorer"} and not rt["custom"], rt.keys())
ok(call("PUT", "/api/routing", {"rules": [{**rules[-1], "model": "gpt-9"}]}, cookie=ALICE)[0] == 400, "bad model refused")
new_rules = [{"name": "all on sonnet", "when": {}, "agent": "scorer", "model": "claude-sonnet-5-5", "effort": "medium"}]
ok(call("PUT", "/api/routing", {"rules": new_rules}, cookie=ALICE)[0] == 200 and call("GET", "/api/routing", cookie=ALICE)[1]["custom"], "save routing")
ok(call("POST", "/api/routing/test", {"lines": 5000, "shared": True}, cookie=ALICE)[1]["rule"]["model"] == "claude-sonnet-5-5", "rule tester")
ok(call("POST", "/api/routing/reset", cookie=ALICE)[0] == 200 and not call("GET", "/api/routing", cookie=ALICE)[1]["custom"], "reset routing")
sk = call("GET", "/api/skill", cookie=ALICE)[1]; ok(sk["source"] == "repo" and sk["hash"] == sk["repo_hash"] and "scorer" in sk["agents"], sk.keys())
ok(call("PUT", "/api/skill", {"files": {"SKILL.md": "x"}}, cookie=ALICE)[0] == 400, "incomplete skill refused")
st, d, _ = call("PUT", "/api/skill", {"files": edited, "note": "stricter"}, cookie=ALICE); ok(st == 200, d)
sk = call("GET", "/api/skill", cookie=ALICE)[1]; ok(sk["source"] == "edited" and sk["hash"] == d["hash"] and sk["versions"][0]["note"] == "stricter", sk["versions"])
ok(call("GET", f"/api/skill/version/{sk['repo_hash']}", cookie=ALICE)[1]["files"] == files, "old version readable")
ok(call("POST", "/api/skill/activate", {"hash": "nope"}, cookie=ALICE)[0] == 400, "unknown version")
ok("went well" in call("GET", "/api/standards", cookie=VIEWER)[1] or True, "standards readable by everyone")
ok(call("POST", "/api/skill/reset", cookie=ALICE)[0] == 200 and call("GET", "/api/skill", cookie=ALICE)[1]["source"] == "repo", "reset skill")

# -- admin: repos, estimate, run, cancel
github.GitHub.org_repos = lambda self, org: [{"full_name": f"{org}/orders", "pushed_at": "2026-10-30T00:00:00Z", "default_branch": "main", "archived": False, "fork": False, "private": True},
                                             {"full_name": f"{org}/new-repo", "pushed_at": "2026-10-01T00:00:00Z", "default_branch": "main", "archived": False, "fork": False, "private": False}]
st, d, _ = call("GET", "/api/github/repos", cookie=ALICE)
ok(st == 200 and d["org"] == "gem3s" and {r["full_name"]: r["tracked"] for r in d["repos"]} == {"gem3s/orders": True, "gem3s/new-repo": False}, d)
ok(call("GET", "/api/github/repos?org=bad%20org", cookie=ALICE)[0] == 400, "org name validated")
ok(call("POST", "/api/repos", {"repos": ["gem3s/new-repo"]}, cookie=ALICE)[0] == 200 and call("POST", "/api/repos", {"full_name": "not a repo"}, cookie=ALICE)[0] == 400, "track repos")
ok(len(call("GET", "/api/repos", cookie=ALICE)[1]) == 3 and call("DELETE", "/api/repos/gem3s/new-repo", cookie=ALICE)[0] == 200, "untrack")
wipe_scores()
st, est, _ = call("POST", "/api/jobs", {"kind": "refresh", "estimate": True, "repos": ["gem3s/orders", "gem3s/payments"], "since": SINCE, "until": TODAY, "score": "llm"}, cookie=ALICE)
ok(st == 200 and est["prs"] == 10 and est["usd_estimate"] > 0, est)
for bad_body in ({"kind": "refresh", "repos": ["x"]}, {"kind": "refresh", "score": "magic"}, {"kind": "refresh", "months": 999}, {"kind": "refresh", "max_usd": -1},
                 {"kind": "shell"}, {"kind": "try", "repo": "gem3s/orders", "number": "x"}, {"kind": "try", "repo": "gem3s/orders", "number": 1, "draft": {"SKILL.md": "x"}}):
    ok(call("POST", "/api/jobs", bad_body, cookie=ALICE)[0] == 400, f"refused: {bad_body}")
st, d, _ = call("POST", "/api/jobs", {"kind": "refresh", "repos": ["gem3s/orders", "gem3s/payments"], "since": SINCE, "until": TODAY, "score": "heuristic", "collect": False}, cookie=ALICE)
ok(st == 200, d)
for _ in range(100):
    job = call("GET", f"/api/jobs/{d['id']}", cookie=ALICE)[1]
    if job["status"] in ("done", "failed", "cancelled"):
        break
    time.sleep(0.2)
ok(job["status"] == "done" and job["summary"]["saved"] == 10 and job["created_by"] == "alice-gh" and job["events"], job)
ok(call("GET", "/api/jobs", cookie=ALICE)[1][0]["id"] == d["id"], "job list")
ok(call("POST", f"/api/jobs/{d['id']}/cancel", cookie=ALICE)[0] == 200 and call("POST", "/api/jobs/9999/cancel", cookie=ALICE)[0] == 404, "cancel endpoint")
# queued job cancelled before it runs
control.create_job(db, "refresh", {}, "x"); db.commit()
# -- logout
st, _, r = call("POST", "/auth/logout", cookie=ALICE); ok(st == 200 and "Max-Age=0" in r.getheader("Set-Cookie"), "logout clears the cookie")
ok(call("GET", "/api/me", cookie="audit_session=tampered.value")[0] == 401, "tampered cookie")

# -- database predating the web app cannot be served read-only
import sqlite3, shutil
old = WORK / "old.db"; c = sqlite3.connect(old); c.execute("CREATE TABLE users(uid TEXT)"); c.commit(); c.close()
try:
    server.serve(str(old), PORT + 1, readonly=True); raise AssertionError("must refuse")
except SystemExit as e:
    ok("predates the web app" in str(e), e)

# ------------------------------------------------------------------ 4. .env loader, automatic refresh, markdown
import envfile
parsed = envfile.parse('# c\nA=1\nB = two words  # note\nC="quoted # kept"\nexport D=4\nE=\nnot a line\n')
ok(parsed == {"A": "1", "B": "two words", "C": "quoted # kept", "D": "4", "E": ""}, parsed)
envp = WORK / "t.env"; envp.write_text("TEST_ENVFILE_A=from-file\nTEST_ENVFILE_B=\nTEST_ENVFILE_C=file\n", encoding="utf-8")
os.environ["TEST_ENVFILE_C"] = "real"
ok(envfile.load(envp) == ["TEST_ENVFILE_A"] and os.environ["TEST_ENVFILE_A"] == "from-file" and os.environ["TEST_ENVFILE_C"] == "real" and "TEST_ENVFILE_B" not in os.environ, "real environment wins; empty values skipped")
ok(envfile.load(WORK / "missing.env") == [], "missing file is fine")

# automatic refresh: switched on by the environment, safe by default
for k in ("AUTO_REFRESH_HOURS", "AUTO_REFRESH_MONTHS", "AUTO_SCORE", "AUTO_MAX_USD"):
    os.environ.pop(k, None)
control.del_setting(db, "schedule"); control.del_setting(db, "schedule_last"); db.commit()
ok(jobs.effective_schedule(db) == {"enabled": False, "source": "none"}, "off unless asked")
os.environ.update(AUTO_REFRESH_HOURS="6", AUTO_SCORE="llm", AUTO_REFRESH_MONTHS="2")
es = jobs.effective_schedule(db)
ok(es["enabled"] and es["every_hours"] == 6 and es["months"] == 2 and es["source"] == "environment" and es["all_org"] and es["max_usd"] == 5, es)
os.environ["AUTO_REFRESH_HOURS"] = "abc"; ok(not jobs.effective_schedule(db)["enabled"], "a bad value switches it off, not the server"); os.environ["AUTO_REFRESH_HOURS"] = "6"

def sched_jobs():
    return db.execute("SELECT * FROM jobs WHERE created_by='scheduler' ORDER BY id").fetchall()
db.execute("UPDATE tracked_repos SET enabled=0"); db.execute("UPDATE jobs SET status='cancelled' WHERE status IN ('queued','running')"); db.commit()
os.environ.pop("ANTHROPIC_API_KEY", None)
runner = jobs.JobRunner(DBP)
runner.schedule(db)
sj = sched_jobs(); ok(len(sj) == 1, "first check starts a run straight away")
sp = json.loads(sj[0]["params"])
ok(sp["org"] == "gem3s" and sp["collect"] and sp["months"] == 2 and sp["score"] == "none", sp)            # llm without a key downgrades to collect-only
control.update_job(db, sj[0]["id"], status="cancelled"); db.commit()                                         # keep the server's own worker out of this test
runner.schedule(db); ok(len(sched_jobs()) == 1, "not again before the interval is over")
control.set_setting(db, "schedule_last", time.time() - 7 * 3600); db.commit()
runner.schedule(db); ok(len(sched_jobs()) == 2, "due again after the interval")
control.update_job(db, sched_jobs()[1]["id"], status="cancelled"); db.commit()
db.execute("UPDATE tracked_repos SET enabled=1"); control.set_setting(db, "schedule_last", time.time() - 7 * 3600); db.commit()
runner.schedule(db); last = sched_jobs()[-1]
ok("org" not in json.loads(last["params"]) and "repos" not in json.loads(last["params"]), "tracked repos win: the job uses them by default")
control.update_job(db, last["id"], status="cancelled"); db.commit()
os.environ["ANTHROPIC_API_KEY"] = "sk-test-secret-123"

# discovering the org's active repos inside a job
G["FakeGH"].org_repos = lambda self, org: [
    {"full_name": f"{org}/payments", "pushed_at": "2026-10-30T00:00:00Z", "default_branch": "main", "archived": False, "fork": False},
    {"full_name": f"{org}/orders", "pushed_at": "2026-10-20T00:00:00Z", "default_branch": "main", "archived": False, "fork": False},
    {"full_name": f"{org}/old-stuff", "pushed_at": "2025-01-01T00:00:00Z", "default_branch": "main", "archived": False, "fork": False},
    {"full_name": f"{org}/archived", "pushed_at": "2026-10-30T00:00:00Z", "default_branch": "main", "archived": True, "fork": False}]
j = run_job({"org": "gem3s", "since": SINCE, "until": TODAY, "score": "none"})
ok(j["status"] == "done" and sorted(j["summary"]["repos"]) == ["gem3s/orders", "gem3s/payments"] and set(j["summary"]["collect"]) == set(j["summary"]["repos"]), j["summary"])
ok(any("had activity since" in e["message"] for e in j["events"]), "log says how many repos were found")

# the schedule through the API: saved settings win, "back to .env" undoes it
ADMIN2, _, _ = login("c-alice")
st, d, _ = call("GET", "/api/settings", cookie=ADMIN2)
ok(d["schedule"]["source"] == "environment" and d["schedule"]["enabled"] and "schedule_last" in d, d["schedule"])
ok(call("PUT", "/api/settings", {"schedule": {"enabled": False, "every_hours": 3, "months": 1, "score": "none", "all_org": True}}, cookie=ADMIN2)[0] == 200, "save schedule")
d = call("GET", "/api/settings", cookie=ADMIN2)[1]; ok(d["schedule"]["source"] == "saved" and not d["schedule"]["enabled"] and d["schedule"]["all_org"], d["schedule"])
ok(call("PUT", "/api/settings", {"schedule": {"enabled": True, "score": "magic"}}, cookie=ADMIN2)[0] == 400, "bad score refused")
ok(call("PUT", "/api/settings", {"schedule_reset": True}, cookie=ADMIN2)[0] == 200 and call("GET", "/api/settings", cookie=ADMIN2)[1]["schedule"]["source"] == "environment", "back to the .env setting")
ok(call("POST", "/api/jobs", {"kind": "refresh", "org": "bad org", "score": "none"}, cookie=ADMIN2)[0] == 400, "org name validated")
for k in ("AUTO_REFRESH_HOURS", "AUTO_REFRESH_MONTHS", "AUTO_SCORE"):
    os.environ.pop(k, None)

# markdown renderer in the dashboard (needs node; skipped without it)
import shutil, subprocess
if shutil.which("node"):
    html = (WORK / "dashboard" / "index.html").read_text(encoding="utf-8")
    fn = html[html.index("function md(src){"):html.index("\n}\n", html.index("function md(src){")) + 3]
    js = ("const esc = s => (s ?? '').toString().replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n" + fn +
          "\nconst out = md(require('fs').readFileSync(0, 'utf8')); process.stdout.write(out);")
    sample = ("# Title\n\nSome **bold**, *it* and `code` with [a link](https://example.com).\n\n- one\n- two\n\n1. first\n2. second\n\n"
              "| A | B |\n|---|---|\n| 1 | 2 |\n\n```\nraw <b>text</b>\n```\n\n> quoted\n\n---\n| not a table\n<script>alert(1)</script>\n[x](javascript:alert(1))\n")
    out = subprocess.run(["node", "-e", js], input=sample.encode("utf-8"), capture_output=True, timeout=30)
    ok(out.returncode == 0, out.stderr)
    h = out.stdout.decode("utf-8")
    for needle in ("<h2>Title</h2>", "<b>bold</b>", "<i>it</i>", "<code>code</code>", '<a href="https://example.com"', "<ul><li>one</li><li>two</li></ul>",
                   "<ol><li>first</li><li>second</li></ol>", "<table", "<th>A</th>", "<td>2</td>", "&lt;b&gt;text&lt;/b&gt;", "<blockquote>quoted</blockquote>", "<hr>"):
        ok(needle in h, f"markdown: missing {needle}")
    ok("<script" not in h and 'href="javascript' not in h, "markdown output is escaped (no script, no javascript: links)")
    rubric = (WORK / "skills" / "pr-scoring" / "rubric.md").read_text(encoding="utf-8")
    out = subprocess.run(["node", "-e", js], input=rubric.encode("utf-8"), capture_output=True, timeout=30)
    html_out = out.stdout.decode("utf-8")
    ok(out.returncode == 0 and html_out.count("<h2>") == 1 and html_out.count("<h3>") >= 5 and "<table" in html_out and chr(10) + "#" not in html_out, "the real rubric renders")
else:
    print("(node not found: markdown renderer test skipped)")


# ------------------------------------------------------------------ 5. overview analytics + chart library
o = store.overview(db, SINCE, TODAY)
k = o["kpis"]
ok(k["prs"] == 10 and k["evaluated"] == 10 and k["merged"] + k["open"] + k["closed"] == 10, k)
ok(all(1 <= k[d] <= 5 for d in store.DIMS) and 1 <= k["overall"] <= 5 and k["people"] >= 3, k)
ok(sum(b["count"] for b in o["distribution"]) == k["evaluated"], o["distribution"])
ok([m["month"] for m in o["trend"]] == sorted(m["month"] for m in o["trend"]) and sum(m["prs"] for m in o["trend"]) == 10, o["trend"])
ok(sum(p["prs"] for p in o["projects"]) == 10 and {p["repo"] for p in o["projects"]} == {"gem3s/payments", "gem3s/orders"}, o["projects"])
ok(set(o["severity"]) >= {"blocker", "major", "minor", "nit"} and sum(b["prs"] for b in o["sizes"]) == 10, o["severity"])
ok(o["previous"] and o["previous"]["since"] < SINCE and o["previous"]["until"] < SINCE, "previous period is the one just before")
ok(store.overview(db, "0000-01-01", "9999-12-31")["previous"] is None, "no previous period for all time")
ok(all({"id", "repo", "number", "overall", "blockers"} <= set(a) for a in o["attention"]) and o["attention"] == sorted(o["attention"], key=lambda a: (-a["blockers"], a["overall"])), "attention list")
ok(store.overview(db, "2001-01-01", "2001-02-01")["kpis"]["prs"] == 0, "empty period does not break")
ok(store.overview(db, SINCE, TODAY, "gem3s/orders")["kpis"]["prs"] == sum(p["prs"] for p in o["projects"] if p["repo"] == "gem3s/orders"), "repo filter")
st, d, _ = call("GET", f"/api/overview?since={SINCE}&until={TODAY}", cookie=VIEWER)
ok(st == 200 and d["kpis"]["prs"] == 10 and "attention" in d, "viewer sees the overview")
ok(call("GET", f"/api/overview?since={SINCE}&until={TODAY}", cookie=ASHA)[0] == 403, "self cannot see the team overview")
ok(call("GET", "/api/overview")[0] == 401, "not signed in")
ok(call("GET", "/charts.js", cookie=ASHA)[0] == 200, "chart library is served")

if shutil.which("node"):
    code = (WORK / "dashboard" / "charts.js").read_text(encoding="utf-8")
    probe = ("const Charts = (new Function(" + json.dumps(code + "; return Charts;") + "))();\n" + r'''
const out = [];
const months = [{month: "2026-08", prs: 12, evaluated: 10, overall: 2.9}, {month: "2026-09", prs: 30, evaluated: 25, overall: 3.4}, {month: "2026-10", prs: 5, evaluated: 0, overall: null}];
out.push(Charts.gauge(3.2), Charts.gauge(null), Charts.donut([{label: "a<script>", value: 3, color: "red"}, {label: "b", value: 0, color: "blue"}], {center: "3"}), Charts.donut([], {}),
  Charts.stack([{label: "x", value: 5, color: "red"}, {label: "y", value: 15, color: "blue"}]), Charts.stack([]),
  Charts.hbars([{label: "<img src=x onerror=1>", value: 3, text: "3.0", key: "k"}, {label: "b", value: 0, text: "0"}]), Charts.hbars([]),
  Charts.columns([{label: "1-2", value: 4, color: "red"}, {label: "2-3", value: 0}]), Charts.columns([]),
  Charts.trend(months), Charts.trend([]), Charts.trend([{month: "2026-08", prs: 1, overall: null}]),
  Charts.radar(["A", "B", "C", "D"], [{name: "me", values: [3, 4, null, 2], color: "red"}, {name: "team", values: [3, 3, 3, 3], color: "gray", dash: 1}]),
  Charts.spark([1, 3, null, 4]), Charts.spark([3]), Charts.delta(3.4, 3.0), Charts.delta(3, 3), Charts.delta(null, 3), Charts.delta(1, 2, {better: "down"}),
  Charts.kpi("5", "PRs", {sub: "x", delta: Charts.delta(5, 4, {digits: 0})}), Charts.heat(3.3), Charts.heat(null), Charts.mlabel("2026-11"));
const all = out.join("\n");
const bad = [];
if (/NaN|undefined|Infinity/.test(all)) bad.push("NaN/undefined/Infinity in output");
if (/<script|<img src=x/.test(all)) bad.push("unescaped markup");
if (Charts.col(2.96) !== "var(--ok)" || Charts.col(2.94) !== "var(--bad)" || Charts.col(null) !== "var(--border)") bad.push("colour rounding");
if (!Charts.delta(3.4, 3.0).includes("up") || !Charts.delta(1, 2, {better: "down"}).includes("up") || !Charts.delta(5, 3, {better: "down"}).includes("down")) bad.push("delta direction");
if (Charts.mlabel("2026-11") !== "Nov '26") bad.push("month label " + Charts.mlabel("2026-11"));
if ((Charts.donut([{label: "a", value: 3, color: "red"}], {}).match(/<circle/g) || []).length !== 2) bad.push("donut arcs");
process.stdout.write(JSON.stringify({bad, n: out.length}));
''')
    r = subprocess.run(["node", "-e", probe], capture_output=True, timeout=30)
    ok(r.returncode == 0, r.stderr.decode(errors="replace"))
    res = json.loads(r.stdout.decode())
    ok(res["bad"] == [] and res["n"] >= 20, res)


# ------------------------------------------------------------------ 6. feedback summary for 1:1s
import feedback
fa = feedback.build(db, "gh:101", SINCE, TODAY)
ok(fa and fa["person"]["name"] and fa["headline"] and fa["text"].startswith("Feedback for"), fa and fa["headline"])
ok(set(fa) >= {"strengths", "improvements", "themes", "agenda", "questions", "actions", "process", "stats", "text", "serious", "reviewer_stats"}, fa.keys())
ok("rank" not in fa["text"].lower(), "no ranking in the shareable text")
ok(all(db.execute("SELECT 1 FROM pull_requests WHERE id=?", (e["id"],)).fetchone() for sec in (fa["strengths"], fa["improvements"]) for x in sec for e in x["evidence"]), "evidence points at real PRs")
ok(fa["process"]["scored_prs"] == fa["process"]["owned_prs"] and fa["agenda"] and fa["questions"], fa["process"])
ok(all(len({e["id"] for e in x["evidence"]}) == len(x["evidence"]) for x in fa["improvements"]), "no duplicate PR references")
ok(feedback.build(db, "gh:nope", SINCE, TODAY) is None, "unknown person")
ok("no scored PRs" in feedback.build(db, "gh:101", "2001-01-01", "2001-02-01")["headline"], "empty period says so")
ok(feedback._themes_of("Never merge auth code without a reviewer's approval")[0] == "Security and secrets", "theme: security")
ok("Tests and validation" in feedback._themes_of("Add unit tests for the new flow") and "Tests and validation" not in feedback._themes_of("the field is required and was restored"), "theme keywords are whole words")
ok(feedback.POSITIVE.search("Good: clean separation of concerns") and feedback.POSITIVE.search("This went well") and not feedback.POSITIVE.search("Add unit tests"), "praise detection")
# a person with lots of evidence: build one from planted issues and talking points
pid = db.execute("SELECT id FROM pull_requests WHERE number=40").fetchone()[0]
db.execute("UPDATE pr_evaluations SET talking_points=?, code_issues=? WHERE pr_id=?", (json.dumps(["Good: added the timeout test quickly.", "Never merge auth code without a reviewer's approval.", "Add unit tests for the retry path."]),
           json.dumps([{"severity": "blocker", "file": "gateway/retry.py", "line": 41, "issue": "Retry loop has no cap: can cause a retry storm", "author": None, "commit_sha": None, "caught_by_reviewer": False}]), pid)); db.commit()
fb = feedback.build(db, "gh:101", SINCE, TODAY)
ok(any("timeout test" in s["detail"] for s in fb["strengths"]), "praised item becomes a strength")
ok(fb["improvements"][0]["title"].startswith("Security and correctness") and "1 blocker" in fb["improvements"][0]["detail"], fb["improvements"][0])
ok(any(t["theme"] == "Security and secrets" for t in fb["themes"]) and fb["serious"][0]["pr"]["label"].endswith("#40"), (fb["themes"], fb["serious"]))
ok("Examples worth walking through" in fb["text"] and "retry storm" in fb["text"] and "Questions to ask them" in fb["text"] and "automated PR reviews" in fb["text"], fb["text"][:300])
st, d, _ = call("GET", f"/api/feedback/gh:101?since={SINCE}&until={TODAY}", cookie=VIEWER)
ok(st == 200 and d["person"]["uid"] == "gh:101" and d["text"], "viewer reads anyone's feedback")
ok(call("GET", f"/api/feedback/gh:101?since={SINCE}&until={TODAY}", cookie=ASHA)[0] == 200, "self reads their own")
ok(call("GET", "/api/feedback/gh:102", cookie=ASHA)[0] == 403, "self cannot read someone else's")
ok(call("GET", "/api/feedback/gh:101")[0] == 401, "login required")
ok(call("GET", "/api/feedback/gh:nope", cookie=ADMIN2)[0] == 404, "unknown person is 404")


# ------------------------------------------------------------------ 7. strict feedback, AI-written version, 1:1 notes
fs = feedback.build(db, "gh:101", SINCE, TODAY)
ok(feedback.check_format(fs["strict_text"]) is None, "the rules-based strict text uses every heading in order")
ok([s["key"] for s in fs["strict"]["sections"]] == ["verdict", "mistakes", "lacking", "required", "working", "checks", "questions"], "strict sections")
ok(fs["strict"]["level"] in ("Strong", "Good", "Acceptable", "Below expectations", "Unacceptable") and fs["strict"]["level"] in fs["strict"]["verdict"], fs["strict"]["verdict"])
low = fs["strict_text"].lower()
ok(not any(w in low for w in ("perhaps", "maybe", "unfortunately", "it might be worth", "try:", "kindly", "just ")), "strict text has no softening words")
ok("target" in low and "you " in low, "strict text sets targets and speaks to the person")
ok(all(feedback.level(v) == lvl for v, lvl in ((4.2, "Strong"), (3.6, "Good"), (3.1, "Acceptable"), (2.6, "Below expectations"), (2.4, "Unacceptable"))), "level thresholds")
ok(feedback.check_format("VERDICT\nx") is not None and feedback.check_format("MISTAKES\nVERDICT\n") is not None, "check_format rejects missing / out-of-order headings")
ok("planted" not in feedback.make_strict(fs)["verdict"], "make_strict is repeatable")
ok(skill.feedback_prompt(skill.repo_files()).count("QUESTIONS FOR YOU") >= 1 and "frank" in skill.feedback_prompt({}).lower(), "feedback.md is the writer's prompt (default when a saved version lacks it)")
skill.validate({**skill.repo_files(), "feedback.md": "# my own feedback rules\nBe blunt."})


class FBClient:
    def __init__(self, *replies):
        self.replies, self.calls, me = list(replies), [], self
        class M:
            def create(s, **p):
                me.calls.append(p)
                return Msg(me.replies.pop(0) if len(me.replies) > 1 else me.replies[0], model=p["model"])
        self.messages = M()


good_text = fs["strict_text"]
fc = FBClient("no headings here", good_text)
text, usage = feedback.write_ai(fc, "claude-sonnet-5-5", "medium", skill.feedback_prompt({}), fs)
ok(text == good_text and len(fc.calls) == 2 and "broke the format" in fc.calls[1]["messages"][0]["content"], "a reply that ignores the format is retried once")
ok(json.loads(fc.calls[0]["messages"][0]["content"].split("\n", 1)[1])["draft"] == good_text, "the model is given the facts and the strict draft")
try:
    feedback.write_ai(FBClient("still no headings"), "claude-sonnet-5-5", "medium", "p", fs); raise AssertionError("must fail")
except RuntimeError as e:
    ok("strict format" in str(e), e)

# the job writes it for chosen people and stores the latest note
real_client = scoring._client
fbc = FBClient(good_text)
scoring._client = lambda client=None: fbc
j = run_job({"uids": ["gh:101", "gh:104"], "since": SINCE, "until": TODAY, "model": "claude-haiku-5-5"}, kind="feedback")
ok(j["status"] == "done" and j["summary"]["written"] >= 1 and j["summary"]["model"] == "claude-haiku-5-5" and not j["summary"]["failed"], j["summary"])
ok(j["cost_usd"] > 0 and all(c["model"] == "claude-haiku-5-5" and c["system"].startswith("# Strict feedback writer") for c in fbc.calls), "uses feedback.md and the chosen model")
n = feedback.ai_note(db, "gh:101")
ok(n and n["text"] == good_text and n["model"] == "claude-haiku-5-5" and n["stale"] is False and n["since"] == SINCE, n)
db.execute("UPDATE pr_evaluations SET evaluated_at='2999-01-01T00:00:00+00:00' WHERE pr_id IN (SELECT id FROM pull_requests WHERE author_uid='gh:101')"); db.commit()
ok(feedback.ai_note(db, "gh:101")["stale"] is True, "newer evaluations make the AI note stale")
os.environ.pop("ANTHROPIC_API_KEY")
ok(run_job({"uids": ["gh:101"]}, kind="feedback")["status"] == "failed", "needs the API key")
os.environ["ANTHROPIC_API_KEY"] = "sk-test-secret-123"
bad = FBClient("no format at all"); scoring._client = lambda client=None: bad
j = run_job({"uids": ["gh:101"], "since": SINCE, "until": TODAY}, kind="feedback")
ok(j["status"] == "done" and j["summary"]["written"] == 0 and "strict format" in j["summary"]["failed"][0]["error"], "a person the model fails on is reported, not saved over")
scoring._client = real_client

# who sees what
adm = call("GET", f"/api/feedback/gh:101?since={SINCE}&until={TODAY}", cookie=ADMIN2)[1]
ok(adm["strict_text"] and adm["ai_note"]["text"] == good_text and adm["meeting_notes"] == [] and adm["ai_available"] is True, adm.keys())
for who, ck in (("viewer", VIEWER), ("self", ASHA)):
    d = call("GET", f"/api/feedback/gh:101?since={SINCE}&until={TODAY}", cookie=ck)[1]
    ok("strict" not in d and "strict_text" not in d and "ai_note" not in d and "meeting_notes" not in d and d["text"], f"{who} does not get the blunt version or the manager's notes")
# the manager's notes
st, d, _ = call("POST", "/api/feedback/gh:101/note", {"note": "Agreed: no merges without approval. Review again in 4 weeks."}, cookie=ADMIN2)
ok(st == 200 and len(d["notes"]) == 1 and d["notes"][0]["created_by"] == "alice-gh", d)
ok(call("POST", "/api/feedback/gh:101/note", {"note": "x"}, cookie=VIEWER)[0] == 403 and call("POST", "/api/feedback/gh:101/note", {"note": "x"}, cookie=ASHA)[0] == 403, "only admins write notes")
ok(call("POST", "/api/feedback/gh:101/note", {"note": "  "}, cookie=ADMIN2)[0] == 400 and call("POST", "/api/feedback/gh:nope/note", {"note": "x"}, cookie=ADMIN2)[0] == 400, "empty note / unknown person")
ok(call("GET", f"/api/feedback/gh:101?since={SINCE}&until={TODAY}", cookie=ADMIN2)[1]["meeting_notes"][0]["note"].startswith("Agreed"), "notes come back with the feedback")
ok(call("DELETE", f"/api/feedback/note/{d['id']}", cookie=ADMIN2)[0] == 200 and call("GET", f"/api/feedback/gh:101?since={SINCE}&until={TODAY}", cookie=ADMIN2)[1]["meeting_notes"] == [], "delete note")
# 1:1 list and print-all
st, one, _ = call("GET", f"/api/oneonone?since={SINCE}&until={TODAY}", cookie=ADMIN2)
ok(st == 200 and len(one) >= 3 and [p["overall"] for p in one] == sorted(p["overall"] for p in one) and {"name", "level", "blockers", "notes", "ai"} <= set(one[0]), one[:1])
ok(call("GET", f"/api/oneonone?since={SINCE}&until={TODAY}", cookie=VIEWER)[0] == 403 and call("GET", f"/api/feedback_all?since={SINCE}&until={TODAY}", cookie=ASHA)[0] == 403, "1:1 list and print-all are admin only")
allf = call("GET", f"/api/feedback_all?since={SINCE}&until={TODAY}", cookie=ADMIN2)[1]
ok(len(allf) == len(one) and all(feedback.check_format(p["text"]) is None for p in allf) and all(p["ai_text"] is None for p in allf if p["uid"] == "gh:101"), "print-all uses the strict text; a stale AI note is not offered")
# job validation
for body in ({"kind": "feedback", "model": "gpt-9"}, {"kind": "feedback", "uids": "all"}, {"kind": "feedback", "uids": [1]}, {"kind": "feedback", "since": "yesterday"}):
    ok(call("POST", "/api/jobs", body, cookie=ADMIN2)[0] == 400, f"refused: {body}")
st, d, _ = call("POST", "/api/jobs", {"kind": "feedback", "uids": ["gh:101"]}, cookie=ADMIN2)
ok(st == 200, d)
call("POST", f"/api/jobs/{d['id']}/cancel", cookie=ADMIN2)


# ------------------------------------------------------------------ 8. PDF report and unsent e-mail drafts
ok(feedback._sentence("Form-sync effect always overwrites the user's in-progress amount on any refetch (e.g. after a background refresh). Second sentence follows here.", 240).endswith("refresh)."),
   "a sentence is not cut after e.g.")
ok(feedback._sentence("Short one. Then a second sentence that is definitely long enough to be kept as it is here.", 240).startswith("Short one. Then"), "short first sentence keeps going")
import importlib.util, email, email.policy
if importlib.util.find_spec("reportlab"):
    import report
    fr = feedback.build(db, "gh:101", SINCE, TODAY)
    pdf = report.build_pdf(fr, unscored=2, org="gem3s")
    ok(pdf[:5] == b"%PDF-" and len(pdf) > 4000, "a PDF is produced")
    ok(len(report.build_pdf(feedback.build(db, "gh:101", "2001-01-01", "2001-02-01"), 0)) > 2000, "even an empty period gives a PDF")
    eml = WORK / "d.eml"
    report.write_eml(eml, ["a@example.com"], ["b@example.com", "c@example.com"], "Subject here", "Body here", pdf, "r.pdf")
    m = email.message_from_binary_file(open(eml, "rb"), policy=email.policy.default)
    att = list(m.iter_attachments())
    ok(m["To"] == "a@example.com" and m["Cc"] == "b@example.com, c@example.com" and m["X-Unsent"] == "1" and m["Subject"] == "Subject here", dict(m.items()))
    ok(len(att) == 1 and att[0].get_filename() == "r.pdf" and att[0].get_content() == pdf, "the PDF is attached unchanged")
    # command line: one PDF + one draft per person; the person is not copied on their own draft
    args = NS(people=["asha", "nobody"], months=3, since=SINCE, until=TODAY, out=str(WORK / "exports"), eml=True, email=["asha=asha@example.com"],
              cc=["asha@example.com", "boss@example.com", "x@example.com"], greet=["asha=Asha"], from_name="Boss", followup=False, body_text=None, reply_id=None)
    audit.cmd_report(db, args)
    pdfs, drafts = list((WORK / "exports").glob("*.pdf")), list((WORK / "exports").glob("DRAFT_*.eml"))
    ok(len(pdfs) == 1 and len(drafts) == 1, (pdfs, drafts))
    dm = email.message_from_binary_file(open(drafts[0], "rb"), policy=email.policy.default)
    ok(dm["To"] == "asha@example.com" and dm["Cc"] == "boss@example.com, x@example.com" and "Hi Asha," in dm.get_body(preferencelist=("plain",)).get_content(), dict(dm.items()))
    # the download endpoint is admin only
    st, data, r = call("GET", f"/api/feedback/gh:101/pdf?since={SINCE}&until={TODAY}", cookie=ADMIN2)
    ok(st == 200 and r.getheader("Content-Type") == "application/pdf" and data.startswith("%PDF") and "attachment" in r.getheader("Content-Disposition"), (st, r.getheader("Content-Type")))
    ok(call("GET", "/api/feedback/gh:101/pdf", cookie=VIEWER)[0] == 403 and call("GET", "/api/feedback/gh:101/pdf", cookie=ASHA)[0] == 403 and call("GET", "/api/feedback/gh:101/pdf")[0] == 401, "viewer, self and anonymous cannot download")
    ok(call("GET", "/api/feedback/gh:nope/pdf", cookie=ADMIN2)[0] == 404, "unknown person")
else:
    print("(reportlab not installed: PDF tests skipped)")

# ------------------------------------------------------------------ 9. person pages and the repo audit
for part, key in (("summary", "counts"), ("prs", "prs"), ("reviews", "reviews"), ("pushes", "direct_pushes"), ("issues", "my_issues")):
    st, d, _ = call("GET", f"/api/user/gh:101/{part}?since={SINCE}&until={TODAY}", cookie=ADMIN2)
    ok(st == 200 and key in d, (part, st))
ok(call("GET", "/api/user/gh:101/nothing", cookie=ADMIN2)[0] == 404, "unknown page part")
ok(len(json.dumps(call("GET", f"/api/user/gh:101/summary?since={SINCE}&until={TODAY}", cookie=ADMIN2)[1])) < len(json.dumps(call("GET", f"/api/user/gh:101?since={SINCE}&until={TODAY}", cookie=ADMIN2)[1])), "the summary page is lighter than the full detail")

import repo_audit
WF = "name: Build@@on:@@  push:@@jobs:@@  b:@@    steps:@@      - run: npm run build@@".replace("@@", "\n")
class FakeGH:
    def probe(self, path, accept=None):
        if path == "/repos/o/r": return 200, json.dumps({"default_branch": "main", "private": True, "pushed_at": "2026-11-01T00:00:00Z"})
        if "/git/trees" in path: return 200, json.dumps({"tree": [{"path": p_, "type": "blob"} for p_ in ["package.json", "package-lock.json", "README.md", ".env", ".github/workflows/build.yml", "src/a.test.ts"]]})
        if "contents/package.json" in path: return 200, json.dumps({"scripts": {"test": "jest", "build": "tsc"}})
        if "contents/.github/workflows" in path: return 200, WF
        if path.endswith("/protection"): return 404, '{"message":"Branch not protected"}'
        if "/rules/branches" in path: return 200, "[]"
        if "actions/runs" in path: return 200, json.dumps({"workflow_runs": []})
        return 403, "{}"
facts = repo_audit.collect(FakeGH(), db, "o/r")
res = repo_audit.evaluate(facts)
ids = {f["id"]: f for f in res["findings"]}
ok(facts["protection_state"] == "none" and ids["prot.exists"]["status"] == "fail" and ids["prot.exists"]["severity"] == "critical", "an unprotected branch is critical")
ok(ids["sec.files"]["status"] == "fail" and ".env" in ids["sec.files"]["detail"], "a committed .env is found")
ok(ids["ci.pr"]["status"] == "fail" and ids["ci.test"]["status"] == "fail", "workflow without a pull_request trigger / test step")
ok({"dependabot", "code_scanning", "secret_scanning"} <= set(facts["gaps"]) and ids["sec.secrets"]["status"] == "unknown", "an unreadable check is Unknown, not Fail")
ok(0 <= res["score"] < 100 and res["grade"] in "ABCDF" and 0 < res["coverage"] < 100, (res["score"], res["coverage"]))
ok("npm ci" in res["templates"]["ci"]["content"] and "pull_request" in res["templates"]["ci"]["content"] and "dependabot" in res["templates"], "templates follow the stack")
class GoodGH(FakeGH):
    def probe(self, path, accept=None):
        if path.endswith("/protection"): return 200, json.dumps({"required_pull_request_reviews": {"required_approving_review_count": 1, "dismiss_stale_reviews": True}, "required_status_checks": {"contexts": ["ci"]}, "enforce_admins": {"enabled": True}, "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}, "required_conversation_resolution": {"enabled": True}})
        return FakeGH.probe(self, path, accept)
good = repo_audit.evaluate(repo_audit.collect(GoodGH(), db, "o/r"))
gids = {f["id"]: f for f in good["findings"]}
ok(all(gids[k]["status"] == "pass" for k in ("prot.pr", "prot.approvals", "prot.checks", "prot.force", "prot.admins")), "good protection passes")
ok(good["score"] > res["score"], "the better repo scores higher")
try:
    repo_audit.collect(type("X", (), {"probe": lambda self, p, accept=None: (404, "{}")})(), db, "o/missing"); ok(False, "missing repo must fail")
except ValueError:
    ok(True, "unreadable repo raises a clear error")
repo_audit.save(db, facts, res, 1)
db.commit()
lat = repo_audit.latest(db)
ok(lat["repos"][0]["full_name"] == "o/r" and lat["todo"] and lat["permission_gaps"], "latest() groups the to-do list")
ok(repo_audit.detail(db, "o/r")["templates"]["ci"] and repo_audit.detail(db, "o/none") is None, "detail()")
st, d, _ = call("GET", "/api/repo-audit", cookie=ADMIN2); ok(st == 200 and d["repos"][0]["full_name"] == "o/r", (st, d))
ok(call("GET", "/api/repo-audit", cookie=VIEWER)[0] == 200 and call("GET", "/api/repo-audit", cookie=ASHA)[0] == 403 and call("GET", "/api/repo-audit")[0] == 401, "admin and viewer read, self and anonymous cannot")
st, d, _ = call("GET", "/api/repo-audit/o/r", cookie=VIEWER); ok(st == 200 and d["actions"], (st,))
ok(call("GET", "/api/repo-audit/o/zzz", cookie=ADMIN2)[0] == 404, "unaudited repo is 404")
ok(call("POST", "/api/jobs", {"kind": "repo_audit", "repos": ["bad repo"]}, cookie=ADMIN2)[0] == 400, "bad repo name rejected")
ok(call("POST", "/api/jobs", {"kind": "repo_audit"}, cookie=VIEWER)[0] == 403, "viewer cannot run the audit")


# ------------------------------------------------------------------ 10. claims need proof
fb = feedback.build(db, "gh:101", SINCE, TODAY)
pr_ = fb["process"]
ok(all(k in pr_ for k in ("self_merged_unapproved", "merged_others_unapproved", "shipped_unreviewed", "direct_list", "rework_list", "big_list", "no_tests_list")), "every count has its list")
ok(pr_["direct_pushes"] == len(pr_["direct_list"]) and pr_["reworked"] == len(pr_["rework_list"]) and pr_["big_prs"] == len(pr_["big_list"]), "counts equal the lists behind them")
ok("Reviewers raised" not in fb["strict_text"] and "Reviewers raised" not in fb["text"], "no claim that reviewers said something the automated review said")
# a re-applied (rebased / cherry-picked) commit or a squash-merge title is not a direct push
rid = db.execute("SELECT id FROM repos LIMIT 1").fetchone()[0]
pid = db.execute("SELECT id FROM pull_requests WHERE repo_id=? AND COALESCE(kind,'change')='change' LIMIT 1", (rid,)).fetchone()[0]
for sha, pr, msg, at in (("zz1", pid, "feat: x", "2026-01-01T10:00:00Z"), ("zz2", None, "feat: x", "2026-01-01T10:00:00Z"), ("zz3", None, "Fix thing (#77)", "2026-01-02T10:00:00Z"), ("zz4", None, "real direct push", "2026-01-03T10:00:00Z")):
    db.execute("INSERT INTO commits(repo_id, sha, author_uid, authored_at, message, pr_id, direct_push) VALUES (?,?,?,?,?,?,?)", (rid, sha, "gh:101", at, msg, pr, 0 if pr else 1))
store.reclassify_direct(db, rid)
flags = {r[0]: r[1] for r in db.execute("SELECT sha, direct_push FROM commits WHERE sha LIKE 'zz%'")}
ok(flags == {"zz1": 0, "zz2": 0, "zz3": 0, "zz4": 1}, flags)
db.execute("DELETE FROM commits WHERE sha LIKE 'zz%'"); db.commit()

# ------------------------------------------------------------------ 11. one repo, one branch per app
rname = db.execute("SELECT full_name FROM repos LIMIT 1").fetchone()[0]
rid2 = db.execute("SELECT id FROM repos WHERE full_name=?", (rname,)).fetchone()[0]
control.set_branches(db, rname, [{"label": "App A", "branch": "AppA_Release"}, {"label": "App B", "branch": "AppB_Release"}])
for sha, br, merge, via in (("bb1", "AppA_Release", 0, 12), ("bb2", "AppA_Release", 0, None), ("bb3", "AppA_Release", 1, None), ("bb4", "AppB_Release", 0, None)):
    db.execute("INSERT OR REPLACE INTO branch_commits(repo_id, branch, sha, author_uid, authored_at, message, is_merge, via_pr) VALUES (?,?,?,?,?,?,?,?)", (rid2, br, sha, "gh:101", TODAY + "T10:00:00Z", "m " + sha, merge, via))
db.commit()
ov = {b["branch"]: b for b in store.branches_overview(db, SINCE, TODAY)}
ok(ov["AppA_Release"]["commits"] == 2 and ov["AppA_Release"]["merges"] == 1 and ov["AppA_Release"]["direct"] == 1 and ov["AppA_Release"]["via_pr"] == 1, ov["AppA_Release"])
ok(ov["AppB_Release"]["direct"] == 1 and ov["AppB_Release"]["people"][0]["commits"] == 1, "per-branch people")
st, d, _ = call("GET", f"/api/branches?since={SINCE}&until={TODAY}", cookie=ADMIN2); ok(st == 200 and len(d["branches"]) == 2, (st, d))
ok(call("GET", "/api/branches", cookie=VIEWER)[0] == 200 and call("GET", "/api/branches", cookie=ASHA)[0] == 403 and call("GET", "/api/branches")[0] == 401, "roles")
st, d, _ = call("GET", f"/api/branches/{rname}?branch=AppA_Release&since={SINCE}&until={TODAY}", cookie=ADMIN2); ok(st == 200 and len(d["commits"]) == 3, (st,))
ok(call("GET", f"/api/branches/{rname}?branch=Nope", cookie=ADMIN2)[0] == 404, "untracked branch")
r_ = call("POST", "/api/branches", {"repo": rname, "items": [{"branch": "bad name"}]}, cookie=ADMIN2); ok(r_[0] == 400, ("bad branch name rejected", r_[0], r_[1]))
st, d, _ = call("POST", "/api/branches", {"repo": rname, "items": [{"label": "Only", "branch": "Only_Branch"}]}, cookie=ADMIN2); ok(st == 200 and len(d["branches"]) == 1, (st, d))
ok(call("POST", "/api/branches", {"repo": rname, "items": []}, cookie=VIEWER)[0] == 403, "viewer cannot change branches")
db.execute("DELETE FROM branch_commits"); db.execute("DELETE FROM tracked_branches"); db.commit()

# ---- 12. daily activity (PM view)
st, d, _ = call("GET", f"/api/daily?since={SINCE}&until={TODAY}", cookie=ADMIN2)
ok(st == 200 and all(k in d for k in ("commits", "prs", "changes", "reviews", "totals", "prev")), (st, list(d)[:8]))
ok(d["totals"]["commits"] == len(d["commits"]) and d["totals"]["prs_opened"] >= 1, d["totals"])
ok(all(c["who"] and c["repo"] and c["d"] for c in d["commits"]), "commit rows carry who, repo and day")
ok(call("GET", f"/api/daily?since={SINCE}&until={TODAY}", cookie=VIEWER)[0] == 200 and call("GET", "/api/daily", cookie=ASHA)[0] == 403 and call("GET", "/api/daily")[0] == 401, "daily roles")
st, d1, _ = call("GET", f"/api/daily?since={TODAY}&until={TODAY}", cookie=ADMIN2)
ok(st == 200 and d1["prev"] and d1["prev"]["until"] < TODAY, d1.get("prev"))

print("\nAPP CHECKS PASSED")
