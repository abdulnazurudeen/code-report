// Daily activity: who changed what, in which project, day by day. Made for a project manager.
// #/daily. Uses the helpers of index.html (api, esc, $, nav, leaveAdmin, d10, navSeq, repoVal, openPr, flash, label, S, Charts).
const Daily = (() => {
  const iso = dt => dt.toISOString().slice(0, 10);
  const dt = s => new Date(s + "T00:00:00Z");
  const addDays = (s, n) => { const d = dt(s); d.setUTCDate(d.getUTCDate() + n); return iso(d); };
  const today = () => iso(new Date());
  const monday = s => { const d = dt(s); d.setUTCDate(d.getUTCDate() - (d.getUTCDay() + 6) % 7); return iso(d); };
  const wd = s => dt(s).toLocaleDateString(undefined, {weekday: "short", timeZone: "UTC"});
  const md = s => dt(s).toLocaleDateString(undefined, {day: "numeric", month: "short", timeZone: "UTC"});
  const short = r => (r || "").split("/")[1] || r;
  const num = n => (n || 0).toLocaleString();
  const st = {since: null, until: null, who: "", sel: "", tab: "commits"};      // kept while you move around the app

  const QUICK = [["Today", 0, 0], ["Yesterday", 1, 1], ["Last 7 days", 6, 0], ["Last 14 days", 13, 0], ["Last 30 days", 29, 0], ["Last 90 days", 89, 0]];
  const setRange = (back, to) => { st.since = addDays(today(), -back); st.until = addDays(today(), -to); st.sel = ""; };
  const tbl = (cols, rows, click) => `<div style="overflow:auto"><table><thead><tr>${cols.map(c => `<th class="${c.n ? "n" : ""}" style="cursor:default">${c.t}</th>`).join("")}</tr></thead><tbody>${
    rows.map((r, i) => `<tr class="${click ? "click" : ""} ${r._sel ? "dsel" : ""}" data-i="${i}">${cols.map(c => `<td class="${c.n ? "n" : ""}${c.nw ? " nw" : ""}">${c.f ? c.f(r) : esc(r[c.k] ?? "–")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  const dlt = (cur, prev, better) => prev == null ? "" : Charts.delta(cur, prev, {digits: 0, better: better || "up", vs: "the previous period of the same length"});

  async function show() {
    leaveAdmin();
    const tok = navSeq;
    if (!st.since) setRange(13, 0);
    $("#main").innerHTML = `<div class="empty">Loading the daily activity…</div>`;
    const repo = repoVal();
    const [d, meta] = await Promise.all([api(`/api/daily?since=${st.since}&until=${st.until}&repo=${encodeURIComponent(repo)}`), api("/api/meta")]);
    if (tok !== navSeq) return;
    if (!d) { $("#main").innerHTML = `<div class="empty">Could not load the daily activity.</div>`; return; }
    render(d, meta || {}, repo);
  }

  function render(d, meta, repo) {
    const C = Charts, kp = C.kpi, n = Math.round((dt(st.until) - dt(st.since)) / 864e5) + 1;
    const weekly = n > 62, key = x => weekly ? monday(x) : x;
    const inR = x => x && x >= st.since && x <= st.until;
    const who = st.who, mine = r => !who || r.who === who;
    const commits = d.commits.filter(mine), prs = d.prs.filter(mine), changes = d.changes.filter(c => !who || c.author === who);

    // one bucket per day (or per week when the range is long)
    const B = new Map();
    const mk = k => ({key: k, commits: 0, lines: 0, opened: 0, merged: 0, cr: 0, files: 0, a: 0, x: 0, noappr: 0, people: new Set(), repos: new Set()});
    for (let day = st.since, i = 0; day <= st.until && i < 400; day = addDays(day, 1), i++) { const k = key(day); if (!B.has(k)) B.set(k, mk(k)); }
    const bk = k => B.get(k) || (B.set(k, mk(k)), B.get(k));
    commits.forEach(c => { const b = bk(key(c.d)); b.commits++; b.lines += (c.a || 0) + (c.x || 0); b.people.add(c.who); b.repos.add(c.repo); });
    prs.forEach(p => {
      if (inR(p.opened)) { const b = bk(key(p.opened)); b.opened++; b.people.add(p.who); b.repos.add(p.repo); }
      if (p.state === "merged" && inR(p.merged)) { const b = bk(key(p.merged)); b.merged++; b.files += p.files || 0; b.a += p.a || 0; b.x += p.x || 0; if (!p.approvals) b.noappr++; b.people.add(p.who); b.repos.add(p.repo); }
    });
    changes.forEach(c => { bk(key(c.d)).cr++; });
    const buckets = [...B.values()].sort((a, b) => a.key < b.key ? -1 : 1);
    const label = b => weekly ? "wk " + md(b.key) : md(b.key);
    const sum = f => buckets.reduce((a, b) => a + f(b), 0);
    const T = {commits: sum(b => b.commits), opened: sum(b => b.opened), merged: sum(b => b.merged), cr: sum(b => b.cr), files: sum(b => b.files), a: sum(b => b.a), x: sum(b => b.x), noappr: sum(b => b.noappr)};
    const people = new Set(), repos = new Set();
    buckets.forEach(b => { b.people.forEach(p => people.add(p)); b.repos.forEach(r => repos.add(r)); });
    const rcom = who ? null : d.totals.review_comments;
    const pv = who ? null : d.prev;                       // the previous period is only known for everyone
    const everyone = [...new Set([...d.commits.map(c => c.who), ...d.prs.map(p => p.who)])].sort((a, b) => a.localeCompare(b));
    const selB = st.sel && B.has(st.sel) ? st.sel : "";
    const inSel = x => !selB || key(x) === selB;

    const periodTxt = st.since === st.until ? `${wd(st.since)} ${md(st.since)}` : `${md(st.since)} to ${md(st.until)} (${n} days${weekly ? ", grouped by week" : ""})`;
    const stale = meta.last_run && meta.last_run.slice(0, 10) < st.until ? `<div class="note">Data was last collected on <b>${esc(meta.last_run.slice(0, 10))}</b>, so days after that are empty until you run a collection (Run, then Collect). Dates are UTC.</div>` : `<div class="small muted" style="margin:-6px 0 10px">Dates are UTC. Commits exclude merge commits and bots.</div>`;

    $("#main").innerHTML = `
      <div class="page-h"><div><h2>Daily activity</h2><div class="sub">${esc(periodTxt)}${repo ? ` · project <b>${esc(short(repo))}</b>` : " · all projects"}${who ? ` · <b>${esc(who)}</b>` : ""}</div></div></div>
      <div class="card dctl"><div class="row" id="dq">${QUICK.map((q, i) => `<button data-q="${i}" class="${st.since === addDays(today(), -q[1]) && st.until === addDays(today(), -q[2]) ? "on" : ""}">${q[0]}</button>`).join("")}</div>
        <div class="row" style="margin-top:10px">
          <label class="small muted">From</label><input type="date" id="dFrom" value="${st.since}"><label class="small muted">To</label><input type="date" id="dTo" value="${st.until}">
          <button id="dPrev" title="Previous day" aria-label="Previous day">‹</button><button id="dNext" title="Next day" aria-label="Next day">›</button>
          <input id="dWho" list="dPeople" placeholder="All people (type to search)" value="${esc(who)}" style="min-width:210px" autocomplete="off"><datalist id="dPeople">${everyone.map(w => `<option value="${esc(w)}"></option>`).join("")}</datalist>
          <span class="small muted">Project: use the box in the top bar.</span>${ME.role === "admin" ? `<button id="dNow" title="Ask GitHub for the last 3 days now">↻ Refresh now</button>` : ""}<span class="small muted" title="${esc(meta.last_run || "")}">Data collected ${esc(ago(meta.last_run))}. The app also refreshes by itself.</span></div></div>
      ${stale}
      <div class="kpis">
        ${kp(num(T.commits), "Commits", {delta: dlt(T.commits, pv && pv.commits)})}${kp(num(T.opened), "PRs opened", {delta: dlt(T.opened, pv && pv.prs_opened)})}${kp(num(T.merged), "PRs merged", {delta: dlt(T.merged, pv && pv.prs_merged)})}
        ${kp(num(T.cr), "Changes requested", {tone: T.cr ? "warn" : "", delta: dlt(T.cr, pv && pv.changes_requested, "down"), sub: T.cr ? "" : "none recorded", tip: "Reviews that used GitHub's Request changes"})}
        ${rcom == null ? "" : kp(num(rcom), "Review comments", {sub: "inline, on the code", tip: "Inline comments reviewers left on the code in this period"})}
        ${kp(num(T.files), "Files changed", {delta: dlt(T.files, pv && pv.files), sub: "in merged PRs"})}${kp(`<span style="color:var(--good)">+${num(T.a)}</span> <span style="color:var(--bad)">−${num(T.x)}</span>`, "Lines", {sub: "in merged PRs"})}
        ${kp(num(T.noappr), "Merged, no approval", {tone: T.noappr ? "warn" : "good", sub: "nobody else approved", tip: "PRs merged without an approval from another person"})}
        ${kp(people.size, "Active people")}${kp(repos.size, "Active projects")}
      </div>
      ${T.cr === 0 && !who ? `<div class="small muted" style="margin:-4px 0 14px">No review used "Request changes" in this period. Reviewers in this team approve or comment, so this number reads 0; the review-comment count above is the closer signal of feedback given.</div>` : ""}
      ${d.truncated ? `<div class="note bad">This range has more activity than the page can list, so the oldest rows are cut off. Choose a shorter range.</div>` : ""}
      <div class="card"><h3>${weekly ? "Week by week" : "Day by day"} <span class="info">click a ${weekly ? "week" : "day"} to see only that ${weekly ? "week" : "day"}</span></h3>
        <div id="dchart"></div>
        <div class="legend inline"><div><i style="background:var(--accent)"></i>Commits</div><div><i style="background:var(--major)"></i>PRs opened</div><div><i style="background:var(--good)"></i>PRs merged</div><div><i style="background:var(--bad)"></i>Changes requested</div></div>
        <div id="dtable" style="margin-top:12px"></div></div>
      <div class="rowe"><div class="card"><h3>Who <span class="info">${selB ? esc(label0(selB)) : "whole range"}</span></h3><div id="dwho"></div></div>
        <div class="card"><h3>Which project <span class="info">${selB ? esc(label0(selB)) : "whole range"}</span></h3><div id="drepo"></div></div></div>
      <div class="card"><div class="row" style="justify-content:space-between"><h3 style="margin:0">Details <span class="info">${selB ? esc(label0(selB)) : "whole range"}${selB ? ` · <a href="#" id="dAll">show the whole range</a>` : ""}</span></h3></div>
        <div class="tabs" id="dtabs" style="margin-top:8px"><button data-t="commits">Commits (<span id="n-c"></span>)</button><button data-t="prs">Pull requests (<span id="n-p"></span>)</button><button data-t="cr">Changes requested (<span id="n-r"></span>)</button></div>
        <div id="dbody"></div></div>`;
    function label0(k) { return weekly ? "week of " + md(k) : wd(k) + " " + md(k); }

    // chart: three bars per day, a red mark for requested changes; click selects
    const W = 960, H = 230, L = 36, Bm = 28, Tm = 10, plotW = W - L - 8, plotH = H - Bm - Tm;
    const mx = Math.max(4, ...buckets.map(b => Math.max(b.commits, b.opened, b.merged, b.cr)));
    const slot = plotW / buckets.length, bw = Math.max(2, Math.min(14, slot * 0.8 / 3)), every = Math.ceil(buckets.length / 14);
    const yv = v => Tm + plotH - plotH * v / mx;
    $("#dchart").innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;max-height:300px" role="img" aria-label="Activity per ${weekly ? "week" : "day"}">
      ${[0, .25, .5, .75, 1].map(f => `<line x1="${L}" x2="${W - 8}" y1="${yv(mx * f)}" y2="${yv(mx * f)}" stroke="var(--border)" stroke-width="1"/><text x="${L - 6}" y="${yv(mx * f) + 4}" text-anchor="end">${Math.round(mx * f)}</text>`).join("")}
      ${buckets.map((b, i) => { const x0 = L + i * slot + (slot - bw * 3) / 2, tip = `${label0(b.key)}: ${b.commits} commits, ${b.opened} PRs opened, ${b.merged} PRs merged, ${b.cr} changes requested, ${b.people.size} people`;
        const bar = (v, off, col) => v ? `<rect x="${x0 + off * bw}" y="${yv(v)}" width="${bw - 1}" height="${plotH * v / mx}" rx="2" fill="${col}"/>` : "";
        return `<g class="dbar" data-k="${b.key}" style="cursor:pointer"><title>${esc(tip)}</title><rect x="${L + i * slot}" y="${Tm}" width="${slot}" height="${plotH + Bm}" fill="${b.key === selB ? "var(--accent-soft)" : "transparent"}"/>
          ${bar(b.commits, 0, "var(--accent)")}${bar(b.opened, 1, "var(--major)")}${bar(b.merged, 2, "var(--good)")}${b.cr ? `<circle cx="${x0 + bw * 1.5}" cy="${Tm + 6}" r="5" fill="var(--bad)"/>` : ""}
          ${i % every === 0 ? `<text x="${L + i * slot + slot / 2}" y="${H - 8}" text-anchor="middle">${esc(weekly ? md(b.key) : md(b.key))}</text>` : ""}</g>`; }).join("")}</svg>`;
    document.querySelectorAll("#dchart .dbar").forEach(g => g.onclick = () => select(g.dataset.k));

    // day table
    const drows = [...buckets].reverse().map(b => ({...b, _sel: b.key === selB, people_n: b.people.size, repos_n: b.repos.size}));
    $("#dtable").innerHTML = tbl([{k: "key", t: weekly ? "Week of" : "Day", nw: 1, f: r => `<b>${weekly ? md(r.key) : wd(r.key) + " " + md(r.key)}</b>`}, {k: "commits", t: "Commits", n: 1, f: r => r.commits || "–"}, {k: "opened", t: "PRs opened", n: 1, f: r => r.opened || "–"},
      {k: "merged", t: "PRs merged", n: 1, f: r => r.merged || "–"}, {k: "cr", t: "Changes requested", n: 1, f: r => r.cr ? `<span class="badge s-bad">${r.cr}</span>` : "–"}, {k: "files", t: "Files changed", n: 1, f: r => r.files || "–"},
      {k: "lines", t: "Lines (merged PRs)", n: 1, f: r => r.a || r.x ? `<span style="color:var(--good)">+${num(r.a)}</span> <span style="color:var(--bad)">−${num(r.x)}</span>` : "–"},
      {k: "noappr", t: "Merged, no approval", n: 1, f: r => r.noappr ? `<span class="badge s-ok">${r.noappr}</span>` : "–"}, {k: "people_n", t: "People", n: 1, f: r => r.people_n || "–"}, {k: "repos_n", t: "Projects", n: 1, f: r => r.repos_n || "–"}], drows, true);
    document.querySelectorAll("#dtable tbody tr").forEach(tr => tr.onclick = () => select(drows[+tr.dataset.i].key));

    // who and which project, for the chosen day (or the whole range)
    const cS = commits.filter(c => inSel(c.d)), pOpen = prs.filter(p => inR(p.opened) && inSel(p.opened)), pMrg = prs.filter(p => p.state === "merged" && inR(p.merged) && inSel(p.merged)), chS = changes.filter(c => inSel(c.d));
    const agg = (field) => {
      const m = new Map(), g = k => m.get(k) || (m.set(k, {name: k, commits: 0, opened: 0, merged: 0, cr: 0, files: 0, lines: 0, days: new Set(), other: new Set()}), m.get(k));
      const other = field === "who" ? "repo" : "who";
      cS.forEach(c => { const o = g(c[field]); o.commits++; o.days.add(c.d); o.other.add(c[other]); });
      pOpen.forEach(p => { const o = g(p[field]); o.opened++; o.other.add(p[other]); });
      pMrg.forEach(p => { const o = g(p[field]); o.merged++; o.files += p.files || 0; o.lines += (p.a || 0) + (p.x || 0); o.other.add(p[other]); });
      chS.forEach(c => { const o = g(field === "who" ? c.author : c.repo); o.cr++; });
      return [...m.values()].sort((a, b) => (b.commits + b.merged * 3 + b.opened) - (a.commits + a.merged * 3 + a.opened));
    };
    const byWho = agg("who"), byRepo = agg("repo");
    const chips = (set, fmtr) => [...set].slice(0, 4).map(x => `<span class="badge s-na">${esc(fmtr(x))}</span>`).join(" ") + (set.size > 4 ? ` <span class="small muted">+${set.size - 4}</span>` : "");
    $("#dwho").innerHTML = byWho.length ? tbl([{k: "name", t: "Person", f: r => `<a href="#" data-w="${esc(r.name)}"><b>${esc(r.name)}</b></a>`}, {k: "commits", t: "Commits", n: 1, f: r => r.commits || "–"}, {k: "opened", t: "Opened", n: 1, f: r => r.opened || "–"}, {k: "merged", t: "Merged", n: 1, f: r => r.merged || "–"},
      {k: "cr", t: "Changes req.", n: 1, f: r => r.cr ? `<span class="badge s-bad">${r.cr}</span>` : "–"}, {k: "files", t: "Files", n: 1, f: r => r.files || "–"}, {k: "other", t: "Projects", f: r => chips(r.other, short)}], byWho) : `<div class="empty small">Nobody was active.</div>`;
    $("#drepo").innerHTML = byRepo.length ? tbl([{k: "name", t: "Project", f: r => `<a href="#" data-r="${esc(r.name)}"><b>${esc(short(r.name))}</b></a>`}, {k: "commits", t: "Commits", n: 1, f: r => r.commits || "–"}, {k: "opened", t: "Opened", n: 1, f: r => r.opened || "–"}, {k: "merged", t: "Merged", n: 1, f: r => r.merged || "–"},
      {k: "cr", t: "Changes req.", n: 1, f: r => r.cr ? `<span class="badge s-bad">${r.cr}</span>` : "–"}, {k: "files", t: "Files", n: 1, f: r => r.files || "–"}, {k: "other", t: "People", f: r => chips(r.other, x => x)}], byRepo) : `<div class="empty small">No project activity.</div>`;
    document.querySelectorAll("#dwho [data-w]").forEach(a => a.onclick = e => { e.preventDefault(); st.who = a.dataset.w; show(); });
    document.querySelectorAll("#drepo [data-r]").forEach(a => a.onclick = e => { e.preventDefault(); $("#repo").value = a.dataset.r; $("#repo").dispatchEvent(new Event("change")); });

    // details
    const prsShown = prs.filter(p => (inR(p.opened) && inSel(p.opened)) || (p.state === "merged" && inR(p.merged) && inSel(p.merged)) || (inR(p.closed) && inSel(p.closed)));
    $("#n-c").textContent = cS.length; $("#n-p").textContent = prsShown.length; $("#n-r").textContent = chS.length;
    const drawBody = () => {
      document.querySelectorAll("#dtabs button").forEach(b => b.classList.toggle("on", b.dataset.t === st.tab));
      const host = $("#dbody");
      if (st.tab === "commits") {
        const rows = cS.slice(0, 600);
        host.innerHTML = rows.length ? tbl([{k: "d", t: "When", nw: 1, f: r => `${md(r.d)} <span class="muted small">${esc(r.t || "")}</span>`}, {k: "who", t: "Who"}, {k: "repo", t: "Project", f: r => esc(short(r.repo))}, {k: "msg", t: "What", f: r => esc(r.msg || "")},
          {k: "a", t: "Lines", n: 1, f: r => `<span style="color:var(--good)">+${num(r.a)}</span> <span style="color:var(--bad)">−${num(r.x)}</span>`}, {k: "pr", t: "Review", f: r => r.pr ? `<span class="badge s-good">PR #${r.pr}</span>` : `<span class="badge s-bad">no PR</span>`}], rows) + (cS.length > 600 ? `<div class="small muted" style="margin-top:6px">Showing the latest 600 of ${cS.length}. Pick a day to narrow it down.</div>` : "") : `<div class="empty small">No commits.</div>`;
      } else if (st.tab === "prs") {
        const rows = prsShown.slice(0, 400);
        host.innerHTML = rows.length ? tbl([{k: "number", t: "Pull request", f: r => `<b>#${r.number}</b> ${esc(r.title)}`}, {k: "who", t: "Author"}, {k: "repo", t: "Project", f: r => esc(short(r.repo))},
          {k: "state", t: "Status", f: r => `<span class="badge ${r.state === "merged" ? "s-good" : r.state === "closed" ? "s-bad" : "s-ok"}">${r.state === "closed" ? "closed, not merged" : esc(r.state)}</span>${r.state === "merged" && !r.approvals ? ` <span class="badge s-ok" title="merged without an approval from another person">no approval</span>` : ""}`},
          {k: "opened", t: "Opened", nw: 1, f: r => md(r.opened)}, {k: "merged", t: "Merged", nw: 1, f: r => r.merged ? md(r.merged) + (r.merged_by ? ` <span class="muted small">by ${esc(r.merged_by)}</span>` : "") : "–"},
          {k: "files", t: "Files", n: 1}, {k: "a", t: "Lines", n: 1, f: r => `<span style="color:var(--good)">+${num(r.a)}</span> <span style="color:var(--bad)">−${num(r.x)}</span>`},
          {k: "cr", t: "Changes req.", n: 1, f: r => r.cr ? `<span class="badge s-bad">${r.cr}</span>` : "–"}, {k: "ci", t: "CI", f: r => `<span class="badge ${r.ci === "SUCCESS" ? "s-good" : r.ci === "FAILURE" ? "s-bad" : "s-na"}">${esc(r.ci || "unknown")}</span>`}], rows.map(r => ({...r})), true) : `<div class="empty small">No pull requests.</div>`;
        host.querySelectorAll("tbody tr").forEach(tr => tr.onclick = () => openPr(rows[+tr.dataset.i].id));
      } else {
        host.innerHTML = chS.length ? chS.map(c => `<div class="issue"><span class="badge s-bad">${md(c.d)}</span><div><b>${esc(short(c.repo))} #${c.number}</b> ${esc(c.title)} <span class="muted small">by ${esc(c.author)}, asked by ${esc(c.reviewer)}</span>${c.body ? `<div class="small" style="margin-top:2px">${esc(c.body)}</div>` : ""}</div></div>`).join("")
          : `<div class="empty small">No pull request had changes requested${selB ? " in this " + (weekly ? "week" : "day") : ""}. This team usually approves or comments instead of using "Request changes".</div>`;
      }
    };
    document.querySelectorAll("#dtabs button").forEach(b => b.onclick = () => { st.tab = b.dataset.t; drawBody(); });
    drawBody();
    const all = $("#dAll"); if (all) all.onclick = e => { e.preventDefault(); select(""); };

    // controls
    const now = $("#dNow"); if (now) now.onclick = async () => {
      now.disabled = true; now.textContent = "Refreshing…";
      try {
        const job = await send("POST", "/api/jobs", {kind: "refresh", since: addDays(today(), -3), score: "none"});
        for (let i = 0; i < 150; i++) { await new Promise(r => setTimeout(r, 2000)); const j = await api(`/api/jobs/${job.id}`); if (j && !["queued", "running"].includes(j.status)) { if (j.error) throw new Error(j.error); break; } }
        flash("Data refreshed"); const m = await api("/api/meta"); if (m) { paintMeta(m); FRESH = freshStamp(m); } show();
      } catch (e) { flash(e.message, true); now.disabled = false; now.textContent = "↻ Refresh now"; }
    };
    document.querySelectorAll("#dq button").forEach(b => b.onclick = () => { const q = QUICK[+b.dataset.q]; setRange(q[1], q[2]); show(); });
    const apply = () => { const a = $("#dFrom").value, b = $("#dTo").value; if (!a || !b) return; if (a > b) { flash("The start date is after the end date", true); return; } st.since = a; st.until = b; st.sel = ""; show(); };
    $("#dFrom").onchange = $("#dTo").onchange = apply;
    const step = k => { const a = st.since === st.until ? st.since : st.until; st.since = st.until = addDays(a, k); st.sel = ""; show(); };
    $("#dPrev").onclick = () => step(-1); $("#dNext").onclick = () => step(1);
    $("#dWho").onchange = e => { const v = e.target.value.trim(); st.who = everyone.includes(v) ? v : (v ? (everyone.find(x => x.toLowerCase().includes(v.toLowerCase())) || "") : ""); show(); };
    function select(k) { st.sel = st.sel === k ? "" : k; render(d, meta, repo); }
  }
  return {show};
})();
