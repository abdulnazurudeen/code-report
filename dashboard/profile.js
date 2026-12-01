// The person's full profile inside 1:1 mode: the numbers behind the feedback, so the whole picture is on one screen.
// Uses the helpers of index.html (api, esc, fmt, badge, d10, qs, S, SEV, sevCls, table, wire, sortRows, openPr, navSeq, Charts).
const Profile = (() => {
  const TABS = [["overview", "Overview"], ["prs", "Pull requests"], ["reviews", "Reviews given"], ["pushes", "Direct pushes"], ["issues", "Issues in their code"]];
  const mean = a => { a = a.filter(v => v != null); return a.length ? a.reduce((x, y) => x + y, 0) / a.length : null; };

  async function show(uid, host) {
    const enc = encodeURIComponent(uid), C = Charts, kp = C.kpi;
    host.innerHTML = `<div class="empty">Loading the profile…</div>`;
    const d = await api(`/api/user/${enc}/summary?${qs()}`);
    if (!d || !host.isConnected) { if (host.isConnected) host.innerHTML = `<div class="empty">Could not load this profile.</div>`; return; }
    const s = d.summary || {}, n = d.counts, u = d.user, states = n.states;
    const ta = k => mean(S.team.map(t => t[k]));
    const cache = {};
    const part = async p => cache[p] || (cache[p] = await api(`/api/user/${enc}/${p}?${qs()}`) || {});
    let tab = "overview";

    const overview = () => {
      const dims = [["commit_msg", "Commit messages"], ["code_quality", "Code quality"], ["validation", "Validation & tests"], ["review_response", "Review handling"]];
      const sevParts = SEV.map(x => ({label: x[1], value: n.severity[x[0]] || 0, color: x[2]}));
      return `
      <div class="kpis">${kp(s.prs || 0, "PRs owned", {sub: `${states.merged} merged · ${states.open} open · ${states.closed} closed`})}${kp(s.contributed || 0, "Shared PRs", {sub: "commits in others' PRs"})}${kp(s.commits || 0, "Commits")}${kp(s.repos || 0, "Projects")}
        ${kp((s.evaluated || 0) + "/" + (s.prs || 0), "Owned PRs scored")}${kp(s.reworked || 0, "Reworked", {tone: s.reworked ? "warn" : "", sub: "later fixed or reverted"})}
        ${kp(s.ignored_comments || 0, "Comments ignored", {tone: s.ignored_comments ? "warn" : "", sub: "valid, dismissed or open"})}${kp(s.direct_pushes || 0, "Direct pushes", {tone: s.direct_pushes ? "warn" : ""})}${kp(s.reviews_given || 0, "Reviews given")}</div>
      <div class="rowe">
        <div class="card"><h3>Score by area <span class="info">against the team</span></h3>
          <div class="areas">${dims.map(x => `<div class="area"><span>${x[1]}</span><div class="t"><i style="width:${s[x[0]] ? (s[x[0]] - 1) / 4 * 100 : 0}%;background:${C.col(s[x[0]])}"></i>${ta(x[0]) != null ? `<u style="left:${(ta(x[0]) - 1) / 4 * 100}%" title="team average ${fmt(ta(x[0]))}"></u>` : ""}</div><b>${fmt(s[x[0]])}</b>${C.delta(s[x[0]], ta(x[0]), {vs: "team average"})}</div>`).join("")}</div>
          <div class="small muted" style="margin-top:8px">The line is the team average. Overall ${fmt(s.overall)} (team ${fmt(ta("overall"))}).</div></div>
        <div class="card"><h3>Trend <span class="info">by month</span></h3>${C.trend(d.trend, {w: 520, h: 200})}</div>
      </div>
      <div class="row3">
        <div class="card"><h3>Projects</h3>${C.hbars(d.projects.filter(p => p.overall != null).map(p => ({label: p.repo.split("/").pop(), value: p.overall - 1, text: fmt(p.overall), sub: `${p.prs} owned${p.contributed ? " · " + p.contributed + " shared" : ""}`, color: C.col(p.overall)})), {max: 4, empty: "No scored projects yet"})}</div>
        <div class="card"><h3>PR outcomes</h3><div class="donutw">${C.donut([{label: "Merged", value: states.merged, color: "var(--good)"}, {label: "Open", value: states.open, color: "var(--accent)"}, {label: "Closed unmerged", value: states.closed, color: "var(--bad)"}], {size: 120, center: String(n.owned), sub: "PRs"})}</div></div>
        <div class="card"><h3>Issues in their code</h3><div class="donutw">${C.donut(sevParts, {size: 120, center: String(n.issues), sub: "issues"})}${C.legend(sevParts)}</div></div>
      </div>
      <div class="card"><h3>Weakest PRs <span class="info">lowest score first</span></h3><div id="weak"><span class="muted small">Loading…</span></div></div>`;
    };

    const prsTable = rows => {
      const cols = [{k: "repo", t: "Project"}, {k: "number", t: "PR", f: r => `#${r.number} ${esc(r.title)}`}, {k: "state", t: "State", f: r => `<span class="badge ${r.state === "merged" ? "s-good" : r.state === "closed" ? "s-bad" : "s-ok"}">${esc(r.state === "closed" ? "closed" : r.state)}</span>`},
        {k: "activity_at", t: "Last activity", nw: 1, f: r => d10(r.activity_at)}, {k: "reviewers", t: "Reviewed by"}, {k: "code_quality", t: "Code", n: 1, f: r => badge(r.code_quality)}, {k: "validation", t: "Valid.", n: 1, f: r => badge(r.validation)},
        {k: "overall", t: "Overall", n: 1, f: r => badge(r.overall)},
        {k: "flags", t: "Flags", f: r => [r.reworked ? `<span class="badge s-bad">reworked</span>` : "", r.ignored ? `<span class="badge s-ok">${r.ignored} ignored</span>` : "", r.ci_status === "FAILURE" ? `<span class="badge s-bad">CI red</span>` : ""].join(" ")}];
      return {cols, html: rows.length ? table(cols, rows, 1) : `<div class="empty">No PRs</div>`};
    };

    const draw = async () => {
      const pane = host.querySelector(".prof-pane");
      host.querySelectorAll(".prof-tabs button").forEach(b => b.classList.toggle("on", b.dataset.t === tab));
      if (tab === "overview") {
        pane.innerHTML = overview();
        const p = await part("prs"); const w = host.querySelector("#weak"); if (!w) return;
        const rows = (p.prs || []).filter(r => r.overall != null).sort((a, b) => a.overall - b.overall).slice(0, 5);
        w.innerHTML = rows.length ? rows.map(r => `<div class="issue" style="cursor:pointer" data-pr="${r.id}">${badge(r.overall)}<div><b>${esc(r.repo.split("/")[1])} #${r.number}</b> ${esc(r.title)}<div class="small muted">${[r.reworked ? "reworked later" : "", r.ignored ? r.ignored + " review comment(s) ignored" : "", r.ci_status === "FAILURE" ? "CI red" : ""].filter(Boolean).join(" · ") || "scored " + fmt(r.overall)}</div></div></div>`).join("") : `<div class="small muted">No scored PRs yet.</div>`;
        w.querySelectorAll("[data-pr]").forEach(e => e.onclick = () => openPr(e.dataset.pr));
        return;
      }
      pane.innerHTML = `<div class="card"><div class="empty">Loading…</div></div>`;
      const p = await part(tab); if (!host.isConnected) return;
      if (tab === "prs") {
        const rows0 = p.prs || [], {cols} = prsTable(rows0);
        pane.innerHTML = `<div class="card" style="overflow:auto"><div id="ptab"></div></div>`;
        const redraw = () => { const rows = sortRows(rows0, (rows0[0] && S.sort.key in rows0[0]) ? S.sort.key : "activity_at", S.sort.dir); host.querySelector("#ptab").innerHTML = rows.length ? table(cols, rows, 1) : `<div class="empty">No PRs</div>`; wire(host.querySelector("#ptab"), rows, r => openPr(r.id), redraw); };
        redraw();
      } else if (tab === "reviews") {
        const rows = p.reviews || [];
        pane.innerHTML = `<div class="card" style="overflow:auto">${rows.length ? table([{k: "repo", t: "Project"}, {k: "number", t: "PR", f: r => `#${r.number} ${esc(r.title)}`}, {k: "author", t: "Author"}, {k: "states", t: "Verdict"}, {k: "comments", t: "Comments", n: 1}, {k: "score", t: "Review score", n: 1, f: r => badge(r.score)},
          {k: "missed", t: "Missed", f: r => { const m = JSON.parse(r.missed || "[]"); return m.length ? `<span class="badge s-bad">${m.length} missed</span> <span class="small">${esc(m[0])}</span>` : ""; }}], rows, 1) : `<div class="empty">No reviews given</div>`}</div>`;
        wire(pane, rows, r => openPr(r.pr_id), () => {});
      } else if (tab === "pushes") {
        const rows = p.direct_pushes || [];
        pane.innerHTML = `<div class="card" style="overflow:auto">${rows.length ? table([{k: "repo", t: "Project"}, {k: "sha", t: "Commit", f: r => `<code>${esc(r.sha.slice(0, 8))}</code>`}, {k: "authored_at", t: "Date", nw: 1, f: r => d10(r.authored_at)}, {k: "message", t: "Message", f: r => esc((r.message || "").split("\n")[0])}], rows) : `<div class="empty">No direct pushes to a default or deployment branch</div>`}</div>`;
      } else {
        const iss = p.my_issues || [];
        pane.innerHTML = `<div class="card mini-list">${iss.length ? iss.map(i => `<div class="issue"><span class="badge ${sevCls[i.severity] || "s-na"}">${esc(i.severity)}</span><div><a href="#" data-pr="${i.pr_id}">${esc(i.repo.split("/")[1])} #${i.number}</a> <code>${esc(i.file)}${i.line ? ":" + i.line : ""}</code> ${esc(i.issue)}</div></div>`).join("") : `<div class="small muted">No issues traced to their commits.</div>`}</div>`;
        pane.querySelectorAll("[data-pr]").forEach(a => a.onclick = e => { e.preventDefault(); openPr(a.dataset.pr); });
      }
    };

    const count = {prs: n.prs, reviews: n.reviews, pushes: n.pushes, issues: n.issues};
    host.innerHTML = `<div class="prof-tabs">${TABS.map(t => `<button data-t="${t[0]}">${t[1]}${count[t[0]] != null ? ` <span class="muted">${count[t[0]]}</span>` : ""}</button>`).join("")}</div><div class="prof-pane"></div>`;
    host.querySelectorAll(".prof-tabs button").forEach(b => b.onclick = () => { tab = b.dataset.t; draw(); });
    draw();
  }
  return {show};
})();
