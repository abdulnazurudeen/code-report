// Repo audit pages: #/repo-audit (all repos + the to-do list) and #/repo-audit/<owner>/<repo> (one repo).
// Uses the helpers of index.html (api, send, esc, $, flash, copyText, nav, leaveAdmin, d10, Charts).
const RepoAudit = (() => {
  const SEVC = {critical: "s-bad", high: "s-bad", medium: "s-ok", low: "s-na"};
  const GRADE = {A: "var(--good)", B: "var(--good)", C: "var(--accent)", D: "var(--major,#d97706)", F: "var(--bad)"};
  const STAT = {pass: ["✓", "var(--good)", "OK"], fail: ["✗", "var(--bad)", "Fix"], warn: ["!", "var(--major,#d97706)", "Watch"], unknown: ["?", "var(--muted)", "Unknown"]};
  const AREAS = ["Branch rules", "Deployment branches", "CI / automation", "Security", "Repo hygiene", "Settings", "Team behaviour"];
  const grade = (g, big) => `<span class="gr" style="background:${GRADE[g] || "var(--muted)"};${big ? "width:56px;height:56px;font-size:30px;line-height:56px" : ""}">${esc(g)}</span>`;
  const short = n => n.split("/")[1] || n;
  const link = n => `#/repo-audit/${n}`;
  let running = null;

  function styles() {
    if (document.getElementById("ra-css")) return;
    const s = document.createElement("style"); s.id = "ra-css";
    s.textContent = `.gr{display:inline-block;width:28px;height:28px;line-height:28px;text-align:center;border-radius:8px;color:#fff;font-weight:800}
    .ra-find{display:grid;grid-template-columns:26px 1fr;gap:8px;padding:9px 0;border-top:1px solid var(--border)} .ra-find:first-of-type{border-top:0}
    .ra-find .ic{font-weight:800;text-align:center} .ra-find .act{margin-top:4px;color:var(--text)} .ra-find .act::before{content:"→ ";color:var(--accent)}
    pre.tpl{background:var(--panel-2);border:1px solid var(--border);border-radius:8px;padding:10px;overflow:auto;font-size:12.5px;max-height:340px;margin:8px 0 0}
    .chips{display:flex;flex-wrap:wrap;gap:5px;margin-top:5px} .chips a{font-size:12px;background:var(--panel-2);border:1px solid var(--border);border-radius:999px;padding:1px 9px;color:var(--text);text-decoration:none}
    .todo{padding:10px 0;border-top:1px solid var(--border)} .todo:first-of-type{border-top:0}
    .ra-bar{height:8px;border-radius:4px;background:var(--panel-2);overflow:hidden;min-width:70px} .ra-bar i{display:block;height:100%}`;
    document.head.appendChild(s);
  }

  async function startAudit(btn, repos) {
    if (running) return;
    btn.disabled = true; const old = btn.textContent; btn.textContent = "Auditing…";
    try {
      const job = await send("POST", "/api/jobs", {kind: "repo_audit", ...(repos ? {repos} : {})});
      running = job.id;
      for (let i = 0; i < 300; i++) {
        await new Promise(r => setTimeout(r, 2000));
        const j = await api(`/api/jobs/${job.id}`);
        if (j && btn.isConnected) btn.textContent = `Auditing… ${j.progress_done || 0}/${j.progress_total || "?"}`;
        if (j && !["queued", "running"].includes(j.status)) {
          running = null;
          if (j.error) throw new Error(j.error);
          const f = j.summary && Object.keys(j.summary.failed || {}).length;
          flash(`Audited ${j.summary ? j.summary.audited : 0} repo(s)${f ? `, ${f} failed (see Jobs)` : ""}`, !!f);
          return true;
        }
      }
    } catch (e) { flash(e.message, true); }
    running = null; btn.disabled = false; btn.textContent = old;
  }

  async function show(parts) {
    styles(); leaveAdmin();
    const tok = navSeq;
    $("#main").innerHTML = `<div class="empty">Loading the repo audit…</div>`;
    if (parts && parts.length >= 2) return detail(parts[0] + "/" + parts[1], tok);
    const d = await api("/api/repo-audit");
    if (tok !== navSeq) return;
    if (!d) { $("#main").innerHTML = `<div class="empty">Could not load the repo audit.</div>`; return; }
    const C = Charts, kp = C.kpi, admin = ME.role === "admin" && !KIOSK;
    const head = `<div class="page-h"><div><h2>Repo audit</h2><div class="sub">Are the repos set up with proper rules, CI and security? ${d.last_run ? `Last run ${esc(d.last_run.slice(0, 16).replace("T", " "))} UTC.` : "Not run yet."} It runs only when you ask: read-only GitHub calls, no LLM.</div></div>
      <div class="row">${admin ? `<button id="raRun" class="primary">${d.repos.length ? "Run the audit again" : "Run the audit"}</button>` : `<span class="small muted">An admin runs the audit.</span>`}</div></div>`;
    if (!d.repos.length) {
      $("#main").innerHTML = head + `<div class="card empty">No audit yet. ${admin ? "Press <b>Run the audit</b>: it checks every tracked repo (about a minute per ten repos)." : ""}</div>`;
    } else {
      const n = k => d.repos.filter(r => r.grade === k).length;
      const crit = d.repos.reduce((a, r) => a + (r.counts.critical || 0), 0), hi = d.repos.reduce((a, r) => a + (r.counts.high || 0), 0);
      const unprot = d.repos.filter(r => r.protected === "none").length, unk = d.repos.filter(r => r.protected === "unknown").length, noci = d.repos.filter(r => !r.ci).length;
      const gd = ["A", "B", "C", "D", "F"].map(g => ({label: "Grade " + g, value: n(g), color: GRADE[g]}));
      const bySev = ["critical", "high", "medium", "low"];
      $("#main").innerHTML = head + `
      <div class="kpis">${kp(d.repos.length, "Repos audited")}${kp(d.average, "Average score", {sub: "of 100"})}${kp(crit, "Critical problems", {tone: crit ? "bad" : ""})}${kp(hi, "High problems", {tone: hi ? "warn" : ""})}
        ${kp(unprot, "Default branch unprotected", {tone: unprot ? "bad" : "", sub: unk ? `${unk} unknown (token)` : ""})}${kp(noci, "Without CI", {tone: noci ? "warn" : ""})}</div>
      <div class="rowe"><div class="card"><h3>Grades</h3><div class="donutw">${C.donut(gd, {size: 130, center: String(d.repos.length), sub: "repos"})}${C.legend(gd)}</div></div>
        <div class="card"><h3>What to do first <span class="info">across all repos</span></h3><div class="cap">The same problem in many repos is one decision, so it is grouped. Most serious first.</div>
          <div id="raTodo">${d.todo.slice(0, 8).map(todoRow).join("") || `<div class="empty small">Nothing failing. Nice.</div>`}</div>
          ${d.todo.length > 8 ? `<a href="#" id="raMore" class="small">Show all ${d.todo.length} actions</a>` : ""}</div></div>
      ${d.permission_gaps.length ? `<div class="card"><h3>Some checks could not be read</h3><div class="cap">These show as <b>Unknown</b>, never as passed or failed. To include them, widen the read-only GitHub token (the audit never writes):</div>
        ${d.permission_gaps.map(g => `<div class="small" style="margin:3px 0"><b>${esc(g.needs)}</b> <span class="muted">(${g.repos} repo${g.repos === 1 ? "" : "s"})</span></div>`).join("")}</div>` : ""}
      <div class="card"><h3>All repos <span class="info">worst first</span></h3><div style="overflow:auto"><table><thead><tr><th>Repo</th><th>Grade</th><th class="n">Score</th><th>Score bar</th><th class="n">Checked</th>
        ${bySev.map(s => `<th class="n">${s[0].toUpperCase() + s.slice(1)}</th>`).join("")}<th>Rules</th><th>CI</th><th>Stack</th></tr></thead><tbody>
        ${d.repos.map(r => `<tr class="click" data-r="${esc(r.full_name)}"><td><b>${esc(short(r.full_name))}</b>${r.private ? ` <span class="badge s-na">private</span>` : ""}</td><td>${grade(r.grade)}</td>
          <td class="n">${r.score}${r.previous_score != null && r.previous_score !== r.score ? ` <span class="small" style="color:${r.score > r.previous_score ? "var(--good)" : "var(--bad)"}">${r.score > r.previous_score ? "▲" : "▼"}${Math.abs(r.score - r.previous_score)}</span>` : ""}</td>
          <td><div class="ra-bar"><i style="width:${r.score}%;background:${GRADE[r.grade]}"></i></div></td><td class="n" title="share of checks the token could read">${r.coverage}%</td>
          ${bySev.map(s => `<td class="n">${r.counts[s] ? `<span class="badge ${SEVC[s]}">${r.counts[s]}</span>` : "–"}</td>`).join("")}
          <td>${r.protected === "protected" ? `<span class="badge s-good">protected</span>` : r.protected === "none" ? `<span class="badge s-bad">none</span>` : `<span class="badge s-na">unknown</span>`}</td>
          <td>${r.ci ? `<span class="badge s-good">yes</span>` : `<span class="badge s-bad">no</span>`}</td><td class="small muted">${esc(r.stack.join(", ") || "–")}</td></tr>`).join("")}</tbody></table></div></div>`;
      document.querySelectorAll("tr[data-r]").forEach(tr => tr.onclick = () => { location.hash = link(tr.dataset.r); });
      const more = $("#raMore"); if (more) more.onclick = e => { e.preventDefault(); $("#raTodo").innerHTML = d.todo.map(todoRow).join(""); more.remove(); };
    }
    const b = $("#raRun"); if (b) b.onclick = async () => { if (await startAudit(b)) show(); };
  }

  const todoRow = g => `<div class="todo"><div><span class="badge ${SEVC[g.severity]}">${esc(g.severity)}</span> <b>${esc(g.title)}</b> <span class="small muted">· ${esc(g.area)} · ${g.repos.length} repo${g.repos.length === 1 ? "" : "s"}</span></div>
      ${g.action ? `<div class="small" style="margin-top:3px">${esc(g.action)}</div>` : ""}<div class="chips">${g.repos.map(r => `<a href="${link(r)}">${esc(short(r))}</a>`).join("")}</div></div>`;

  async function detail(name, tok) {
    const d = await api(`/api/repo-audit/${name}`);
    if (tok !== navSeq) return;
    const back = `<a href="#/repo-audit">← All repos</a>`;
    if (!d) { $("#main").innerHTML = `${back}<div class="empty">This repo has not been audited yet.</div>`; return; }
    const C = Charts, kp = C.kpi, f = d.facts, b = f.behaviour || {}, P = f.protection;
    const fails = d.actions;
    const byArea = AREAS.map(a => [a, d.findings.filter(x => x.area === a)]).filter(x => x[1].length);
    const find = x => { const s = STAT[x.status]; return `<div class="ra-find"><div class="ic" style="color:${s[1]}" title="${s[2]}">${s[0]}</div><div><b>${esc(x.title)}</b> ${x.status === "fail" || x.status === "warn" ? `<span class="badge ${SEVC[x.severity]}">${esc(x.severity)}</span>` : ""}
        ${x.detail ? `<div class="small muted">${esc(x.detail)}</div>` : ""}${x.action && x.status !== "pass" ? `<div class="small act">${esc(x.action)}</div>` : ""}</div></div>`; };
    const tplKeys = [...new Set(fails.map(x => x.template).filter(Boolean))];
    const hist = d.history.length > 1 ? `<div class="small muted">History: ${d.history.map(h => `${esc(h.run_at.slice(0, 10))} ${esc(h.grade)} ${h.score}`).join(" → ")}</div>` : "";
    $("#main").innerHTML = `${back}
      <div class="card" style="display:flex;gap:16px;align-items:center;flex-wrap:wrap">${grade(d.grade, true)}
        <div style="flex:1;min-width:240px"><div style="font-size:20px;font-weight:700">${esc(name)}</div>
          <div class="small muted">Score ${d.score}/100 · ${d.coverage}% of checks readable · audited ${esc(d.run_at.slice(0, 16).replace("T", " "))} UTC · default branch <code>${esc(f.branch)}</code>${f.repo.private ? " · private" : ""}${f.stack.length ? " · " + esc(f.stack.join(", ")) : ""}</div>${hist}</div>
        <div class="row">${ME.role === "admin" && !KIOSK ? `<button id="raRun1">Audit this repo again</button>` : ""}<a class="small" href="https://github.com/${esc(name)}/settings" target="_blank" rel="noopener">GitHub settings ↗</a></div></div>
      <div class="kpis">${["critical", "high", "medium", "low"].map(s => kp(d.counts[s] || 0, s[0].toUpperCase() + s.slice(1) + " problems", {tone: d.counts[s] ? (s === "critical" || s === "high" ? "bad" : "warn") : ""})).join("")}</div>
      ${d.permission_gaps.length ? `<div class="card"><b>Not checked:</b> <span class="small">${d.permission_gaps.map(g => esc(g.needs)).join(" · ")}. Shown as Unknown below; widen the read-only token to include them.</span></div>` : ""}
      <div class="card"><h3>What to do (${fails.length})</h3><div class="cap">Most serious first. Each one says where to click or what to add.</div>
        ${fails.map(x => `<div class="todo"><span class="badge ${SEVC[x.severity]}">${esc(x.severity)}</span> <b>${esc(x.title)}</b> <span class="small muted">· ${esc(x.area)}</span>${x.detail ? `<div class="small muted">${esc(x.detail)}</div>` : ""}${x.action ? `<div class="small act">${esc(x.action)}</div>` : ""}</div>`).join("") || `<div class="empty small">Nothing to fix.</div>`}</div>
      ${tplKeys.length ? `<div class="card"><h3>Ready-to-use files <span class="info">copy into the repo</span></h3><div class="cap">Starting points built from the detected stack. Review them, then open a PR; do not paste blind.</div>
        ${tplKeys.map(k => { const t = d.templates[k]; return t ? `<div class="todo"><div class="row" style="justify-content:space-between"><div><b>${esc(t.title)}</b><div class="small muted"><code>${esc(t.filename)}</code></div></div><button data-copy="${k}">Copy</button></div>${t.note ? `<div class="small">${esc(t.note)}</div>` : ""}<pre class="tpl">${esc(t.content)}</pre></div>` : ""; }).join("")}</div>` : ""}
      <div class="rowe"><div class="card"><h3>All checks</h3>${byArea.map(([a, xs]) => `<h4 class="fb-h" style="margin:12px 0 2px">${esc(a)}</h4>${xs.map(find).join("")}`).join("")}</div>
        <div class="card"><h3>What we found</h3>
          <div class="small" style="line-height:1.7">
          <b>Branch rules:</b> ${P ? `PR ${P.pr_required ? "required" : "not required"} · ${P.approvals} approval(s) · checks ${P.status_checks ? "required" : "not required"} · via ${esc(P.sources.join(" + "))}` : f.protection_state === "unknown" ? "could not be read" : "none"}<br>
          <b>Workflows:</b> ${f.workflows.length ? f.workflows.map(w => `${esc(w.name)} <span class="muted">(${w.on_pr ? "PR" : "no PR trigger"}${w.kinds.length ? ", " + esc(w.kinds.join("/")) : ""})</span>`).join("; ") : esc(f.other_ci.join(", ") || "none")}<br>
          ${f.deploy_config.length ? `<b>Deploy config:</b> ${esc(f.deploy_config.join(", "))}<br>` : ""}
          <b>Last ${b.since ? "since " + esc(b.since) : "90 days"}:</b> ${b.prs || 0} PRs, ${b.merged || 0} merged, ${b.merged_no_approval || 0} without approval, ${b.merged_red_ci || 0} with red CI, ${b.direct_pushes || 0} direct pushes<br>
          ${f.runs ? `<b>CI runs:</b> ${f.runs.failed}/${f.runs.total} of the last runs failed<br>` : ""}
          ${f.admins ? `<b>Admins:</b> ${esc(f.admins.join(", "))}<br>` : ""}
          ${f.branch_count != null ? `<b>Branches:</b> ${f.branch_count}${f.branch_count >= 100 ? "+" : ""}<br>` : ""}</div></div></div>`;
    document.querySelectorAll("[data-copy]").forEach(bn => bn.onclick = () => copyText(d.templates[bn.dataset.copy].content, bn));
    const r1 = $("#raRun1"); if (r1) r1.onclick = async () => { if (await startAudit(r1, [name])) show(name.split("/"), 0); };
  }
  return {show};
})();
