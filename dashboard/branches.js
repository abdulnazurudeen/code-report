// Branch review: repos that keep one long-lived branch per app or deployment (e.g. instapract-android).
// #/branches (all tracked branches) and #/branches/<owner>/<repo>/<branch> (every commit on that branch).
// Uses the helpers of index.html (api, esc, $, qs, nav, leaveAdmin, d10, navSeq, Charts, ME, KIOSK).
const Branches = (() => {
  const short = r => r.split("/")[1] || r;
  const pct = (a, b) => b ? Math.round(100 * a / b) : 0;

  async function show(parts) {
    leaveAdmin();
    const tok = navSeq;
    $("#main").innerHTML = `<div class="empty">Loading the branches…</div>`;
    if (parts && parts.length >= 3) return detail(parts[0] + "/" + parts[1], parts.slice(2).join("/"), tok);
    const d = await api(`/api/branches?${qs()}`);
    if (tok !== navSeq) return;
    if (!d) { $("#main").innerHTML = `<div class="empty">Could not load the branches.</div>`; return; }
    const C = Charts, kp = C.kpi, rows = d.branches;
    if (!rows.length) { $("#main").innerHTML = `<div class="page-h"><h2>Branches</h2></div><div class="card empty">No branches are tracked yet. Tell the app which branches to review with <code>py audit.py branches --repo owner/name --set Label=branch …</code>, then refresh the data.</div>`; return; }
    const commits = rows.reduce((a, r) => a + r.commits, 0), direct = rows.reduce((a, r) => a + r.direct, 0), via = rows.reduce((a, r) => a + r.via_pr, 0);
    const repos = [...new Set(rows.map(r => r.repo))];
    $("#main").innerHTML = `<div class="page-h"><div><h2>Branches</h2><div class="sub">${esc(d.period.since)} to ${esc(d.period.until)} · one row per app or deployment branch. A commit is "reviewed" only when a feature-branch pull request contains it.</div></div></div>
      <div class="kpis">${kp(rows.length, "Branches tracked")}${kp(commits, "Commits")}${kp(via, "Through a PR", {sub: pct(via, commits) + "%"})}${kp(direct, "Straight to the branch", {tone: direct ? "bad" : "", sub: pct(direct, commits) + "% no PR"})}${kp(rows.filter(r => !r.commits).length, "Quiet branches", {sub: "no commits in the period"})}</div>
      ${repos.map(repo => `<div class="card"><h3>${esc(short(repo))} <span class="info">${esc(repo)}</span></h3><div style="overflow:auto"><table><thead><tr><th>App</th><th>Branch</th><th class="n">Commits</th><th class="n">Through a PR</th><th class="n">No PR</th><th>Who committed</th><th class="n">PRs merged in</th><th class="n">Merged unapproved</th><th>Last commit</th></tr></thead><tbody>
        ${rows.filter(r => r.repo === repo).map(r => `<tr class="click" data-r="${esc(r.repo)}" data-b="${esc(r.branch)}"><td><b>${esc(r.label)}</b></td><td><code>${esc(r.branch)}</code></td><td class="n">${r.commits}</td><td class="n">${r.via_pr}</td>
          <td class="n">${r.direct ? `<span class="badge s-bad">${r.direct}</span>` : "–"}</td>
          <td>${r.people.slice(0, 4).map(p => `<span class="badge s-na" title="${p.direct} of ${p.commits} without a PR">${esc(p.name)} ${p.commits}</span>`).join(" ") || `<span class="muted small">nobody</span>`}</td>
          <td class="n">${r.prs_merged || "–"}</td><td class="n">${r.unapproved ? `<span class="badge s-ok">${r.unapproved}</span>` : "–"}</td><td class="nw">${r.last ? esc(r.last) : "–"}</td></tr>`).join("")}</tbody></table></div></div>`).join("")}`;
    document.querySelectorAll("tr[data-r]").forEach(tr => tr.onclick = () => { location.hash = `#/branches/${tr.dataset.r}/${encodeURIComponent(tr.dataset.b)}`; });
  }

  async function detail(repo, branch, tok) {
    branch = decodeURIComponent(branch);
    const d = await api(`/api/branches/${repo}?branch=${encodeURIComponent(branch)}&${qs()}`);
    if (tok !== navSeq) return;
    if (!d) { $("#main").innerHTML = `<a href="#/branches">← All branches</a><div class="empty">Could not load this branch.</div>`; return; }
    const c = d.commits, who = [...new Set(c.map(x => x.author))];
    let only = "";
    const draw = () => {
      const list = c.filter(x => !only || x.author === only);
      $("#bl").innerHTML = table([{k: "authored_at", t: "Date", nw: 1, f: r => d10(r.authored_at)}, {k: "author", t: "Author"}, {k: "sha", t: "Commit", f: r => `<code>${esc(r.sha.slice(0, 8))}</code>`},
        {k: "message", t: "Message", f: r => esc((r.message || "").split("\n")[0])},
        {k: "via_pr", t: "Review", f: r => r.is_merge ? `<span class="badge s-na">merge commit</span>` : r.via_pr ? `<span class="badge s-good">PR #${r.via_pr}</span>` : `<span class="badge s-bad">no PR</span>`}], list) || "";
      document.querySelectorAll("#bwho button").forEach(b => b.classList.toggle("on", b.dataset.w === only));
    };
    $("#main").innerHTML = `<a href="#/branches">← All branches</a>
      <div class="page-h"><div><h2>${esc(branch)}</h2><div class="sub">${esc(repo)} · ${c.length} commit${c.length === 1 ? "" : "s"}${c.length >= 500 ? " (latest 500)" : ""} in the period · <a href="https://github.com/${esc(repo)}/commits/${encodeURIComponent(branch)}" target="_blank" rel="noopener">open on GitHub ↗</a></div></div></div>
      <div class="tabs" id="bwho"><button data-w="" class="on">Everyone</button>${who.map(w => `<button data-w="${esc(w)}">${esc(w)}</button>`).join("")}</div>
      <div class="card" style="overflow:auto" id="bl"></div>`;
    document.querySelectorAll("#bwho button").forEach(b => b.onclick = () => { only = b.dataset.w; draw(); });
    draw();
  }
  return {show};
})();
