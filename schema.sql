-- PR / code-review audit store (GitHub). Natural keys + UPSERTs => overlapping runs never duplicate.
PRAGMA foreign_keys = ON;

-- Users are discovered automatically from the repos.
-- uid = 'gh:<GitHub numeric user id>' (stable even if the login is renamed)
--       'email:<address>' only for commit authors not linked to any GitHub account
CREATE TABLE IF NOT EXISTS users (
  uid        TEXT PRIMARY KEY,
  login      TEXT,
  name       TEXT,
  is_bot     INTEGER DEFAULT 0
);

-- Every login / commit email that maps to a user (one person, many emails => one uid)
CREATE TABLE IF NOT EXISTS user_aliases (
  alias  TEXT PRIMARY KEY COLLATE NOCASE,
  uid    TEXT NOT NULL REFERENCES users(uid) ON UPDATE CASCADE
);

CREATE TABLE IF NOT EXISTS repos (
  id             INTEGER PRIMARY KEY,
  full_name      TEXT NOT NULL UNIQUE,          -- owner/name
  url            TEXT,
  default_branch TEXT
);

CREATE TABLE IF NOT EXISTS pull_requests (
  id            INTEGER PRIMARY KEY,
  repo_id       INTEGER NOT NULL REFERENCES repos(id),
  number        INTEGER NOT NULL,
  title         TEXT,
  body          TEXT,
  author_uid    TEXT REFERENCES users(uid) ON UPDATE CASCADE,
  state         TEXT,                           -- open / merged / closed
  base_branch   TEXT,
  head_branch   TEXT,
  kind          TEXT DEFAULT 'change',   -- change / promotion (branch-to-branch merge, not scored)
  head_sha      TEXT,                           -- changes => PR is re-evaluated
  created_at    TEXT,
  merged_at     TEXT,
  merged_by_uid TEXT,
  closed_at     TEXT,
  activity_at   TEXT,                           -- latest of created / merged / closed / last commit
  additions     INTEGER, deletions INTEGER, changed_files INTEGER,
  ci_status     TEXT,                           -- SUCCESS / FAILURE / PENDING / unknown
  files         TEXT,                           -- JSON list of changed paths
  url           TEXT,
  last_synced   TEXT,
  UNIQUE (repo_id, number)
);
CREATE INDEX IF NOT EXISTS ix_pr_author  ON pull_requests(author_uid, created_at);

CREATE TABLE IF NOT EXISTS commits (
  repo_id      INTEGER NOT NULL REFERENCES repos(id),
  sha          TEXT NOT NULL,
  author_uid   TEXT REFERENCES users(uid) ON UPDATE CASCADE,
  authored_at  TEXT,
  message      TEXT,
  additions    INTEGER, deletions INTEGER,
  pr_id        INTEGER REFERENCES pull_requests(id),
  direct_push  INTEGER DEFAULT 0,
  PRIMARY KEY (repo_id, sha)
);
CREATE INDEX IF NOT EXISTS ix_commit_author ON commits(author_uid, authored_at);

-- Extra authors of a commit ("Co-authored-by:" trailers). The main author is commits.author_uid.
CREATE TABLE IF NOT EXISTS commit_coauthors (
  repo_id  INTEGER NOT NULL REFERENCES repos(id),
  sha      TEXT NOT NULL,
  uid      TEXT REFERENCES users(uid) ON UPDATE CASCADE,
  PRIMARY KEY (repo_id, sha, uid)
);

-- Who answers for what in a PR. The owner (PR author) answers for validation and review response;
-- every person whose commits are in the PR answers for the commit messages and code quality of their own
-- commits. Single-author PRs have one row (the owner, with the PR's scores).
CREATE TABLE IF NOT EXISTS pr_contributions (
  pr_id           INTEGER NOT NULL REFERENCES pull_requests(id),
  head_sha        TEXT NOT NULL,
  rubric_version  TEXT NOT NULL,
  uid             TEXT NOT NULL REFERENCES users(uid) ON UPDATE CASCADE,
  is_owner        INTEGER NOT NULL DEFAULT 0,
  commits         INTEGER, additions INTEGER, deletions INTEGER,
  commit_msg      REAL, code_quality REAL, validation REAL, review_response REAL,
  overall         REAL,
  notes           TEXT,
  PRIMARY KEY (pr_id, head_sha, rubric_version, uid)
);
CREATE INDEX IF NOT EXISTS ix_contrib_uid ON pr_contributions(uid);

CREATE TABLE IF NOT EXISTS reviews (
  host_id       TEXT PRIMARY KEY,
  pr_id         INTEGER NOT NULL REFERENCES pull_requests(id),
  reviewer_uid  TEXT REFERENCES users(uid) ON UPDATE CASCADE,
  state         TEXT,                           -- APPROVED / CHANGES_REQUESTED / COMMENTED / DISMISSED
  body          TEXT,
  submitted_at  TEXT
);

CREATE TABLE IF NOT EXISTS review_threads (
  thread_id        TEXT PRIMARY KEY,
  pr_id            INTEGER NOT NULL REFERENCES pull_requests(id),
  path             TEXT,
  line             INTEGER,
  is_resolved      INTEGER,
  is_outdated      INTEGER,
  resolved_by_uid  TEXT
);

-- kind = 'review' (inline, belongs to a thread) or 'conversation' (PR timeline comment)
CREATE TABLE IF NOT EXISTS comments (
  host_id     TEXT PRIMARY KEY,
  pr_id       INTEGER NOT NULL REFERENCES pull_requests(id),
  thread_id   TEXT REFERENCES review_threads(thread_id),
  kind        TEXT,
  author_uid  TEXT REFERENCES users(uid) ON UPDATE CASCADE,
  body        TEXT,
  created_at  TEXT
);

-- ===== Claude's evaluations (keyed by code version + rubric version) =====
CREATE TABLE IF NOT EXISTS pr_evaluations (
  pr_id            INTEGER NOT NULL REFERENCES pull_requests(id),
  head_sha         TEXT NOT NULL,
  rubric_version   TEXT NOT NULL,
  commit_msg       INTEGER, code_quality INTEGER, validation INTEGER, review_response INTEGER,
  overall          REAL,
  tests_added      INTEGER,
  commit_notes     TEXT,
  validation_notes TEXT,
  code_issues      TEXT,     -- JSON
  summary          TEXT,
  talking_points   TEXT,     -- JSON
  evaluated_at     TEXT,
  PRIMARY KEY (pr_id, head_sha, rubric_version)
);

-- one row per review thread (keyed by the thread's first comment id)
CREATE TABLE IF NOT EXISTS thread_evaluations (
  comment_id     TEXT NOT NULL,
  pr_id          INTEGER NOT NULL REFERENCES pull_requests(id),
  head_sha       TEXT NOT NULL,
  rubric_version TEXT NOT NULL,
  validity       TEXT,       -- valid / nitpick / invalid
  resolution     TEXT,       -- fixed_in_code / explained / dismissed / open
  fix_sha        TEXT,
  note           TEXT,
  PRIMARY KEY (comment_id, head_sha, rubric_version)
);

CREATE TABLE IF NOT EXISTS reviewer_evaluations (
  pr_id          INTEGER NOT NULL REFERENCES pull_requests(id),
  head_sha       TEXT NOT NULL,
  rubric_version TEXT NOT NULL,
  reviewer_uid   TEXT NOT NULL,
  score          INTEGER,
  missed         TEXT,       -- JSON
  notes          TEXT,
  PRIMARY KEY (pr_id, head_sha, rubric_version, reviewer_uid)
);

-- Rework: pr_id (later) fixes/reverts original_pr. Proposed by heuristics, confirmed by Claude.
CREATE TABLE IF NOT EXISTS rework_links (
  pr_id        INTEGER NOT NULL REFERENCES pull_requests(id),
  original_pr  INTEGER NOT NULL REFERENCES pull_requests(id),
  kind         TEXT,         -- self_fix / fixed_by_other / revert
  reason       TEXT,         -- why it was proposed
  confirmed    INTEGER,      -- NULL = not reviewed yet, 1 = confirmed, 0 = rejected
  evidence     TEXT,
  PRIMARY KEY (pr_id, original_pr)
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, kind TEXT, started_at TEXT, repos TEXT, since TEXT, until TEXT, stats TEXT
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Indexes for the joins the dashboard runs on every page (without them each PR row triggers table scans)
CREATE INDEX IF NOT EXISTS ix_commits_pr      ON commits(pr_id);
CREATE INDEX IF NOT EXISTS ix_reviews_pr      ON reviews(pr_id, reviewer_uid);
CREATE INDEX IF NOT EXISTS ix_threads_pr      ON review_threads(pr_id);
CREATE INDEX IF NOT EXISTS ix_comments_pr     ON comments(pr_id, kind);
CREATE INDEX IF NOT EXISTS ix_comments_thread ON comments(thread_id);
CREATE INDEX IF NOT EXISTS ix_thread_eval_pr  ON thread_evaluations(pr_id, head_sha, rubric_version);
CREATE INDEX IF NOT EXISTS ix_reviewer_eval   ON reviewer_evaluations(pr_id, head_sha, rubric_version);
CREATE INDEX IF NOT EXISTS ix_contrib_pr      ON pr_contributions(pr_id, head_sha, rubric_version);
CREATE INDEX IF NOT EXISTS ix_rework_pr       ON rework_links(pr_id);
CREATE INDEX IF NOT EXISTS ix_rework_orig     ON rework_links(original_pr);
CREATE INDEX IF NOT EXISTS ix_pr_activity     ON pull_requests(activity_at);
CREATE INDEX IF NOT EXISTS ix_eval_pr         ON pr_evaluations(pr_id, head_sha);

-- ===== Application / control-plane tables (the web app: settings, who may log in, background jobs) =====
-- Non-secret settings only (model routing, limits, schedule). API keys and tokens live in environment variables.
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY, value TEXT, updated_at TEXT, updated_by TEXT
);

-- Repos the admin chose to keep up to date.
CREATE TABLE IF NOT EXISTS tracked_repos (
  full_name         TEXT PRIMARY KEY,
  enabled           INTEGER NOT NULL DEFAULT 1,
  added_by          TEXT, added_at TEXT,
  last_collected_at TEXT
);

-- Maps a login (GitHub account / email) to a person in `users` and a role: admin | viewer | self.
CREATE TABLE IF NOT EXISTS app_users (
  id         INTEGER PRIMARY KEY,
  gh_id      INTEGER,
  gh_login   TEXT COLLATE NOCASE,
  email      TEXT COLLATE NOCASE,
  name       TEXT,
  role       TEXT NOT NULL DEFAULT 'self',
  uid        TEXT,                                -- users.uid this person's data lives under (self view)
  active     INTEGER NOT NULL DEFAULT 1,
  created_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_app_users_gh_id    ON app_users(gh_id)    WHERE gh_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_app_users_gh_login ON app_users(gh_login) WHERE gh_login IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_app_users_email    ON app_users(email)    WHERE email IS NOT NULL;

-- Background work started from the UI (collect + score, try-on-PR). status: queued|running|done|failed|cancelled
CREATE TABLE IF NOT EXISTS jobs (
  id               INTEGER PRIMARY KEY,
  kind             TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'queued',
  params           TEXT,                          -- JSON
  state            TEXT,                          -- JSON the runner needs to resume (e.g. batch ids)
  summary          TEXT,                          -- JSON result
  error            TEXT,
  created_by       TEXT, created_at TEXT, started_at TEXT, finished_at TEXT,
  progress_done    INTEGER DEFAULT 0, progress_total INTEGER DEFAULT 0,
  cancel_requested INTEGER DEFAULT 0,
  input_tokens     INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0, cost_usd REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), ts TEXT, level TEXT, message TEXT
);
CREATE INDEX IF NOT EXISTS ix_job_events ON job_events(job_id, id);

-- Strict feedback written by the model for one person (latest only), and the manager's own notes from 1:1s.
CREATE TABLE IF NOT EXISTS feedback_notes (
  uid TEXT PRIMARY KEY, since TEXT, until TEXT, text TEXT, model TEXT, skill_hash TEXT, cost_usd REAL, created_at TEXT, created_by TEXT
);
CREATE TABLE IF NOT EXISTS meeting_notes (
  id INTEGER PRIMARY KEY, uid TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT, created_by TEXT
);
CREATE INDEX IF NOT EXISTS ix_meeting_notes ON meeting_notes(uid, id);

-- Edited copies of the scoring skill (SKILL.md, rubric, agents). The files in the repo are the default.
CREATE TABLE IF NOT EXISTS skill_versions (
  hash TEXT PRIMARY KEY, created_at TEXT, created_by TEXT, note TEXT, files TEXT   -- files: JSON {name: text}
);

-- Repos where each deployment / app has its own long-lived branch (one repo, many branches): the branches to review.
CREATE TABLE IF NOT EXISTS tracked_branches (
  full_name TEXT NOT NULL, branch TEXT NOT NULL, label TEXT, enabled INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (full_name, branch)
);
-- Every commit seen on a tracked branch within the collected window (its author and whether a feature PR contained it).
CREATE TABLE IF NOT EXISTS branch_commits (
  repo_id INTEGER NOT NULL, branch TEXT NOT NULL, sha TEXT NOT NULL,
  author_uid TEXT, authored_at TEXT, message TEXT, is_merge INTEGER DEFAULT 0, via_pr INTEGER,   -- via_pr: number of the feature PR that contains it
  PRIMARY KEY (repo_id, branch, sha)
);
CREATE INDEX IF NOT EXISTS ix_branch_commits_date ON branch_commits(repo_id, branch, authored_at);

-- Size of a PR without generated files (lockfiles, snapshots, minified, images), so 'too big to review' is not inflated by package-lock.json
CREATE TABLE IF NOT EXISTS pr_sizes (
  pr_id      INTEGER PRIMARY KEY REFERENCES pull_requests(id),
  head_sha   TEXT,
  total      INTEGER,      -- additions + deletions as GitHub reports
  reviewable INTEGER,      -- the same without generated files
  excluded   TEXT          -- JSON [{file, lines}] of what was left out
);

-- Repo audits (run on request): one row per repo per run; the newest row per repo is the current state.
CREATE TABLE IF NOT EXISTS repo_audits (
  id              INTEGER PRIMARY KEY,
  full_name       TEXT NOT NULL,
  run_at          TEXT NOT NULL,
  job_id          INTEGER,
  score           INTEGER, grade TEXT, coverage INTEGER,
  counts          TEXT,        -- JSON {critical, high, medium, low} failing findings
  permission_gaps TEXT,        -- JSON list of checks the token could not read
  facts           TEXT,        -- JSON as collected
  findings        TEXT,        -- JSON list
  templates       TEXT         -- JSON {key: {title, filename, content, note}}
);
CREATE INDEX IF NOT EXISTS ix_repo_audits ON repo_audits(full_name, run_at);

-- Latest evaluation for the PR's current code under the current rubric
CREATE VIEW IF NOT EXISTS v_pr AS
SELECT p.*, r.full_name AS repo, u.login AS author_login,
       e.commit_msg, e.code_quality, e.validation, e.review_response, e.overall, e.tests_added,
       e.commit_notes, e.validation_notes, e.code_issues, e.summary, e.talking_points, e.evaluated_at,
       e.rubric_version, e.engine, e.model, e.agent, e.skill_hash, e.cost_usd
FROM pull_requests p
JOIN repos r ON r.id = p.repo_id
LEFT JOIN users u ON u.uid = p.author_uid
LEFT JOIN pr_evaluations e ON e.pr_id = p.id AND e.head_sha = p.head_sha
     AND e.rubric_version = (SELECT value FROM meta WHERE key = 'rubric_version');
