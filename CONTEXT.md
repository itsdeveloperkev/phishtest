# Check-in system: v2.2 handoff

Attach this file (or the whole zip) at the start of a new chat to pick up where v2.2 left off.

## What it does
Each person gets a unique link, sent by email by hand. Opening it in a browser checks
them in once: there's no check-out, and later clicks show the same page and record
nothing. Multiple independent lists ("sites") can run at the same time. A site's name
is the Worker name (URL), the D1 database name and the local folder name.

## History
- v1: Worker + D1, check-in/out, Go link generator, report.py, emails not tracked.
- v2: check-in only, one Python CLI, autonomous setup (keys generated locally +
  `deploy --secrets-file`), roster.csv, page text pushed to D1.
- v2.1: one-time check-in (not per day); page.txt with HEADING/MESSAGE, same on every visit.
- v2.2: multiple sites (worker name = DB name); names only (no emails);
  unique names per site, with a prompt for a different name; mass import from
  .xlsx/.ods/.csv/.txt (stdlib readers); links.txt copy-paste output;
  `remove` command.

## Layout
```
checkin/
  checkin.py            CLI (stdlib only)
  src/worker.js         Worker, shared by all sites
  schema.sql            attendance, revoked, settings
  package.json          wrangler 4
  sites/<name>/
    config.json         site, db_name, db_id, base_url, secret, admin_key (600)
    wrangler.toml       generated from config.json every run (main = ../../src/worker.js)
    page.txt            HEADING = / MESSAGE = lines
    roster.csv          name, link, checked_in, checkin_time, link_id, old_link_ids (+ extra cols kept)
    links.txt           "name\nlink\n\n" per person
    checkins-log.csv    raw export from last pull
  sites/.last           last used site (menu default)
  deleted-sites/        sites moved here by `remove`
```

## Commands
new NAME | sites | import FILE | add [NAMES] | links [--refresh] | pull | page |
revoke NAME | remove NAME | setup [--new-keys] | deploy | check. Most take `-s SITE`;
with several sites and no -s, a numbered menu.

## Worker (per site)
- GET /c/<token>: verifies HMAC; if already checked in, shows the final page; otherwise
  the page's JS POSTs.
- POST /c/<token>: INSERT … WHERE NOT EXISTS (link_id), so only the first check-in
  counts; returns {message}.
- Admin (Bearer ADMIN_KEY, else 404): GET /admin/ping, GET /admin/export.csv,
  PUT /admin/page {heading, message}, POST /admin/revoke (ids one per line).
- Secrets: CHECKIN_SECRET, ADMIN_KEY. Var: TZ_NAME (IANA timezone, default UTC).

## Links
`https://<site>.<sub>.workers.dev/c/<payload>.<sig>`, where payload =
base64url(JSON {"n": name, "i": 12-hex link id}) and sig = base64url(HMAC-SHA256(secret, payload)[:16]).
Each site has its own secret. Identity is the link id; names are unique per site
(enforced locally, case-insensitive).

## Known limits / ideas
- Forwarded links check in the original person (no PIN/login).
- Scanners that execute JS could still check someone in (rare).
- Links are emailed by hand; a mail-merge (SMTP / n8n) would be a natural next step.
- `new` doesn't detect an existing, unrelated Worker with the same name (it would replace it).
