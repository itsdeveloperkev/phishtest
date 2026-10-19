#!/usr/bin/env python3
"""
Check-in control script. Run it from this folder on the Linux box.

Each "site" is one list of people with its own URL. The Cloudflare Worker,
the D1 database and the folder in sites/ all share the site's name:
  site "hello"  ->  https://hello.<you>.workers.dev, database "hello", sites/hello/

  ./checkin.py new hello              create a site (log in, database, keys, deploy)
  ./checkin.py sites                  list your sites
  ./checkin.py import names.xlsx      mass-add people from Excel / LibreOffice / CSV
  ./checkin.py add                    type names in (or: add "Jane Doe" "Bob Smith")
  ./checkin.py links                  rewrite links.txt (everyone's name + link)
  ./checkin.py pull                   fill roster.csv with who has checked in
  ./checkin.py page                   upload page.txt (heading + message)
  ./checkin.py revoke "Jane Doe"      kill one person's link
  ./checkin.py remove hello           delete a site (Worker + database), keeps a local copy
  ./checkin.py setup                  re-run setup for a site (redeploy, re-upload keys)
  ./checkin.py deploy | check

With more than one site, put the site name at the end (or -s NAME), or pick from the menu:
  ./checkin.py import names.csv hello      ./checkin.py pull hello
Python standard library only; Cloudflare work goes through `npx wrangler`.
"""
import argparse
import base64
import csv
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SITES = HERE / "sites"
DELETED = HERE / "deleted-sites"
LAST_SITE = SITES / ".last"
WORKER_JS = HERE / "src" / "worker.js"
PUBLIC = HERE / "public"   # logo.* and background.* here are uploaded with the Worker (anyone can view them)
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg")
SCHEMA = HERE / "schema.sql"
TZ_NAME = "UTC"   # IANA timezone for check-in timestamps, e.g. "America/New_York", "Europe/London"

ROSTER_COLS = ["name", "link", "checked_in", "checkin_time", "flag", "link_id", "old_link_ids"]
# User-Agents that look like a link scanner / bot rather than a person (checked by pull)
SCANNER_RE = re.compile(r"headless|bot\b|bot/|crawl|spider|slurp|preview|scan|python|curl/|wget|go-http|java/|okhttp|"
                        r"libwww|httpclient|phantomjs|selenium|puppeteer|playwright|safelinks|proofpoint|mimecast|barracuda",
                        re.I)
DROP_COLS = {"email", "first_checkin", "last_checkin", "days_checked_in"}   # from earlier versions
UA = "checkin-cli/2.2"
ENV = {**os.environ, "WRANGLER_SEND_METRICS": "false"}
NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

PAGE_TEMPLATE = """\
# ---------------------------------------------------------------------------
#  CHECK-IN PAGE TEXT
#  Change the text after the = signs, save, then run:   ./checkin.py page
#  It goes live straight away (no redeploy).
#
#  {name}  = the person's name
#  {time}  = when they checked in, e.g. 9:14 am
#  {date}  = the day they checked in, e.g. Mon, 20 Oct
#
#  PROMPT shows for a moment while it checks them in automatically.
#  BUTTON only appears if the browser looks automated (an email security
#  scanner) or the check-in fails; a real person can tap it.
#  MESSAGE shows after, and on every later visit (it's a one-time check-in).
#  For more lines, add more MESSAGE = lines (a blank MESSAGE = adds a gap).
# ---------------------------------------------------------------------------

HEADING = Hi {name}

PROMPT = Please Wait…
BUTTON = Check in

MESSAGE = You're checked in. Thank you!
"""


# ================================================================ small helpers

def die(msg):
    sys.exit(f"\n✗ {msg}")


def step(msg):
    print(f"\n→ {msg}")


def ask(prompt, default=""):
    try:
        return input(prompt).strip() or default
    except EOFError:
        return default


def yes(prompt, default=False):
    a = ask(prompt + (" [Y/n] " if default else " [y/N] ")).lower()
    return default if not a else a.startswith("y")


def write_private(path, text, newline=None, encoding="utf-8"):
    """Write a file only you can read (links are bearer tokens; logs hold IPs)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline=newline, encoding=encoding) as f:
        f.write(text)
    os.chmod(path, 0o600)


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def https_ok(url):
    """Admin requests carry the admin key, so only send them over https (plain http only to this machine, for testing)."""
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"))


def clean_name(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def name_key(s):
    return clean_name(s).casefold()


b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()


# ================================================================ sites

class Site:
    def __init__(self, name):
        self.name = name
        self.dir = SITES / name
        self.config_path = self.dir / "config.json"
        self.toml = self.dir / "wrangler.toml"
        self.page = self.dir / "page.txt"
        self.roster = self.dir / "roster.csv"
        self.links = self.dir / "links.txt"
        self.log = self.dir / "checkins-log.csv"
        self.cfg = json.loads(self.config_path.read_text()) if self.config_path.exists() else {}

    @property
    def ready(self):
        return all(self.cfg.get(k) for k in ("base_url", "secret", "admin_key"))

    def save(self):
        private_dir(self.dir)
        write_private(self.config_path, json.dumps(self.cfg, indent=2) + "\n")

    def need_ready(self):
        if not self.ready:
            die(f"Site '{self.name}' isn't set up yet. Run ./checkin.py setup -s {self.name}")

    def write_toml(self):
        """wrangler config for this site; regenerated every time so it always matches config.json."""
        rel = os.path.relpath(WORKER_JS, self.dir)
        images, assets = "", ""
        for stem, var in (("logo", "LOGO"), ("background", "BACKGROUND")):
            f = public_image(stem)
            if f:   # ?v= changes when the file changes, so browsers fetch the new one
                images += f'{var} = "/{f.name}?v={int(f.stat().st_mtime)}"\n'
        if images:
            assets = f'\n[assets]\ndirectory = "{os.path.relpath(PUBLIC, self.dir)}"\n'
        self.toml.write_text(f'''# Generated by checkin.py, edits are overwritten.
name = "{self.name}"
main = "{rel}"
compatibility_date = "2026-10-01"
workers_dev = true
{assets}
[vars]
TZ_NAME = "{TZ_NAME}"
{images}
[[d1_databases]]
binding = "DB"
database_name = "{self.cfg.get('db_name', self.name)}"
database_id = "{self.cfg.get('db_id', '')}"
''')


def public_image(stem):
    """public/logo.jpg, public/background.png, … (first match), or None."""
    for ext in IMAGE_EXTS:
        for f in (PUBLIC / f"{stem}{ext}", PUBLIC / f"{stem}{ext.upper()}"):
            if f.is_file():
                return f
    return None


def all_sites():
    if not SITES.exists():
        return []
    return sorted(p.name for p in SITES.iterdir() if p.is_dir() and (p / "config.json").exists())


def pick_site(name):
    """Site from -s, or the only site, or a menu."""
    sites = all_sites()
    if name:
        if name not in sites:
            die(f"No site called '{name}'. Your sites: {', '.join(sites) or 'none yet'}. "
                f"Make one with ./checkin.py new {name}")
        chosen = name
    elif not sites:
        die("No sites yet. Make one with ./checkin.py new <name>")
    elif len(sites) == 1:
        chosen = sites[0]
    else:
        last = LAST_SITE.read_text().strip() if LAST_SITE.exists() else ""
        print("Which site?")
        for i, s in enumerate(sites, 1):
            print(f"  {i}) {s}{'   (last used)' if s == last else ''}")
        a = ask(f"Number or name{f' [Enter = {last}]' if last in sites else ''}: ", last if last in sites else "")
        chosen = sites[int(a) - 1] if a.isdigit() and 0 < int(a) <= len(sites) else a
        if chosen not in sites:
            die("No such site.")
    LAST_SITE.write_text(chosen + "\n")
    print(f"[site: {chosen}]")
    return Site(chosen)


# ================================================================ wrangler + HTTP

def node_ok():
    if not shutil.which("node") or not shutil.which("npx"):
        die("Node.js isn't installed. Fedora: sudo dnf install nodejs24-bin nodejs24-npm-bin")
    v = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip()
    m = re.match(r"v(\d+)", v)
    if not m or int(m.group(1)) < 22:
        die(f"Wrangler needs Node 22+, you have {v or 'none'}. Fedora: sudo dnf install nodejs24-bin nodejs24-npm-bin")
    if not (HERE / "node_modules" / "wrangler").exists():
        step("Installing wrangler (npm install)")
        if subprocess.run(["npm", "install", "--no-fund", "--no-audit"], cwd=HERE).returncode:
            die("npm install failed.")


def wrangler(*args, site=None, capture=True, check=True):
    cmd = ["npx", "--no-install", "wrangler", *args]
    if site:
        site.write_toml()
        cmd += ["--config", str(site.toml)]
    if not capture:
        r = subprocess.run(cmd, cwd=HERE, env=ENV)
        if check and r.returncode:
            die(f"wrangler {' '.join(args[:2])} failed.")
        return r
    r = subprocess.run(cmd, cwd=HERE, env=ENV, text=True, capture_output=True, stdin=subprocess.DEVNULL)
    if check and r.returncode:
        print(r.stdout, r.stderr, sep="\n")
        die(f"wrangler {' '.join(args[:2])} failed (output above).")
    return r


def json_from(text):
    starts = [i for i in (text.find("["), text.find("{")) if i >= 0]
    if not starts:
        raise ValueError("no JSON in wrangler output")
    return json.loads(text[min(starts):])


def worker_exists(name):
    """True / False, or None if wrangler's answer couldn't be read."""
    r = wrangler("deployments", "list", "--name", name, "--json", check=False)
    if r.returncode == 0:
        return True
    if re.search(r"10007|does not exist|not found", r.stdout + r.stderr, re.I):
        return False
    return None


def logged_in():
    return wrangler("whoami", "--json", check=False).returncode == 0


def list_dbs():
    return json_from(wrangler("d1", "list", "--json").stdout)


def http(site, method, path, body=None, auth=True, soft=False):
    url = site.cfg["base_url"].rstrip("/") + path
    req = urllib.request.Request(url, method=method, data=body.encode() if isinstance(body, str) else body)
    req.add_header("User-Agent", UA)
    if auth:
        if not https_ok(url):
            die(f"base_url must start with https:// (it's {site.cfg['base_url']}). Fix it in sites/{site.name}/config.json")
        req.add_header("Authorization", f"Bearer {site.cfg['admin_key']}")
        if site.cfg.get("access_client_id"):   # optional Cloudflare Access service token in front of /admin/*
            req.add_header("CF-Access-Client-Id", site.cfg["access_client_id"])
            req.add_header("CF-Access-Client-Secret", site.cfg.get("access_client_secret", ""))
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        if soft:
            return 0, str(getattr(e, "reason", e))
        die(f"Couldn't reach {site.cfg['base_url']}: {getattr(e, 'reason', e)}")


def admin(site, method, path, body=None):
    status, text = http(site, method, path, body)
    if status == 404:
        die(f"The '{site.name}' Worker rejected the admin key. Run ./checkin.py setup -s {site.name}")
    if status != 200:
        die(f"{method} {path} returned HTTP {status}: {text[:200]}")
    return text


def make_link(site, name, link_id):
    """base64url(JSON {n, i}) . base64url(HMAC-SHA256(secret)[:16])"""
    payload = b64(json.dumps({"n": name, "i": link_id}, separators=(",", ":"), ensure_ascii=False).encode())
    sig = b64(hmac.new(site.cfg["secret"].encode(), payload.encode(), hashlib.sha256).digest()[:16])
    return f"{site.cfg['base_url'].rstrip('/')}/c/{payload}.{sig}"


# ================================================================ new / setup / remove

def cmd_new(a):
    name = (a.name or ask("Site name (lowercase, e.g. hello). The URL and database get this name: ")).lower()
    if not NAME_RE.fullmatch(name):
        die("Use lowercase letters, numbers and dashes (not at the start or end), up to 63 characters.")
    if Site(name).config_path.exists():
        die(f"Site '{name}' already exists here. To redo its setup: ./checkin.py setup -s {name}")
    site = Site(name)
    site.cfg = {"site": name, "db_name": name}
    site.save()
    if not site.page.exists():
        write_private(site.page, PAGE_TEMPLATE)
    run_setup(site, new=True)


def cmd_setup(a):
    run_setup(pick_site(a.site), new=False, new_keys=a.new_keys)


def run_setup(site, new, new_keys=False):
    node_ok()
    step("Checking Cloudflare login")
    if not logged_in():
        print("  Not logged in, opening the Cloudflare login page in your browser…")
        wrangler("login", capture=False)
        if not logged_in():
            die("Still not logged in. Try `npx wrangler login`, then run this again.")
    print("  Logged in.")

    if new:
        step(f"Checking for an existing Worker called '{site.name}'")
        exists = worker_exists(site.name)
        if exists is False:
            print("  None, good.")
        else:
            has = "already has" if exists else "may already have (couldn't check)"
            print(f"  Your Cloudflare account {has} "
                  f"a Worker called '{site.name}'.\n  Carrying on REPLACES its code with the check-in Worker.")
            if ask("  Type the site name to replace it, or press Enter to stop: ") != site.name:
                shutil.rmtree(site.dir)
                die(f"Stopped, nothing changed. Pick another name: ./checkin.py new <name>")

    db_name = site.cfg.get("db_name", site.name)
    step(f"Database '{db_name}'")
    db = next((d for d in list_dbs() if d.get("name") == db_name), None)
    if db and new:
        print(f"  A database called '{db_name}' already exists in your Cloudflare account.\n"
              f"  Only reuse it if this tool made it for check-ins: its tables would be shared,\n"
              f"  and `remove` will leave it alone (it won't delete a database it didn't create).")
        if not yes("  Use it for this site? (No = stop, so you can pick another name)"):
            shutil.rmtree(site.dir)
            die("Stopped. Run ./checkin.py new with a different name.")
        site.cfg["db_created"] = False
    if db:
        print("  Using the existing database.")
    else:
        wrangler("d1", "create", db_name)   # add --location <hint> (e.g. weur, enam, apac) to pin a region
        db = next((d for d in list_dbs() if d.get("name") == db_name), None)
        if not db:
            die("Created the database but couldn't find it in `d1 list`.")
        site.cfg["db_created"] = True
        print("  Created.")
    site.cfg["db_id"] = db["uuid"]
    site.save()

    step("Creating tables")
    wrangler("d1", "execute", db_name, "--remote", "--yes", "--file", str(SCHEMA), site=site)
    print("  Done.")

    step("Keys")
    if new_keys:
        site.cfg.pop("secret", None)
        site.cfg.pop("admin_key", None)
        print("  --new-keys: every link made before now will stop working (run ./checkin.py links --refresh).")
    if not site.cfg.get("secret"):
        site.cfg["secret"] = secrets.token_hex(32)
        print("  Generated a link-signing secret (HMAC-SHA256, 256-bit).")
    if not site.cfg.get("admin_key"):
        site.cfg["admin_key"] = secrets.token_hex(24)
        print("  Generated an admin key.")
    site.save()
    print(f"  Saved in sites/{site.name}/config.json (only you can read it).")

    step(f"Deploying Worker '{site.name}' and uploading the keys")
    fd, tmp = tempfile.mkstemp(prefix=".secrets-", suffix=".json", dir=site.dir)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"CHECKIN_SECRET": site.cfg["secret"], "ADMIN_KEY": site.cfg["admin_key"]}, f)
        out = wrangler("deploy", "--secrets-file", tmp, site=site)
    finally:
        os.unlink(tmp)
    urls = re.findall(r"https://[^\s]+\.workers\.dev", out.stdout + out.stderr)
    base = site.cfg.get("base_url") or (urls[0] if urls else "")
    while not base or not https_ok(base):
        if base:
            print(f"  '{base}' isn't an https:// address; the admin key must never go over plain http.")
        base = ask("Couldn't read the Worker URL from wrangler. Paste it (https://…): ")
        if not base:
            die(f"No URL. Run ./checkin.py setup -s {site.name} again.")
    site.cfg["base_url"] = base.rstrip("/")
    site.save()
    print(f"  Live at {site.cfg['base_url']}")

    step("Waiting for the new address to come online")
    for _ in range(int(os.environ.get("CHECKIN_WAIT", "30"))):
        if http(site, "GET", "/admin/ping", soft=True)[0] == 200:
            break
        time.sleep(3)
    else:
        die(f"Deployed, but it isn't answering yet. Wait a minute, then: ./checkin.py check -s {site.name}")
    print("  Connected.")

    push_page(site, quiet=True)
    run_check(site, quiet=True)
    LAST_SITE.write_text(site.name + "\n")
    print(f"""
✓ Site '{site.name}' is ready: {site.cfg['base_url']}

Next:
  ./checkin.py import names.xlsx -s {site.name}    mass-add from a spreadsheet
  ./checkin.py add -s {site.name}                  or type names in
""")


def cmd_remove(a):
    site = pick_site(a.site)
    db_name = site.cfg.get("db_name", site.name)
    print(f"\nThis deletes the Worker '{site.name}' ({site.cfg.get('base_url', '?')}) and, if this tool created it,\n"
          f"the database '{db_name}' with all its check-ins. Every link for this site stops working.")
    if ask(f"Type the site name to confirm: ") != site.name:
        die("Didn't match, nothing deleted.")
    node_ok()
    if site.ready:
        # keep a final copy of the data first
        status, text = http(site, "GET", "/admin/export.csv", soft=True)
        if status == 200:
            write_private(site.log, text)
            print(f"  Saved a final copy of the check-ins to {site.log.name}")
    step("Deleting the Worker (wrangler asks you to confirm)")
    wrangler("delete", site.name, site=site, capture=False, check=False)
    created = site.cfg.get("db_created")
    if created is None:   # sites made before this was recorded
        created = yes(f"  Was the database '{db_name}' created by this tool for this site? Delete it?")
    if created:
        step("Deleting the database")
        wrangler("d1", "delete", db_name, "--skip-confirmation", check=False, capture=False)
    else:
        print(f"\n  Left the database '{db_name}' alone: this tool didn't create it.")
    if LAST_SITE.exists() and LAST_SITE.read_text().strip() == site.name:
        LAST_SITE.unlink()
    if yes("\nKeep a private local copy of this site's names, links and check-ins in deleted-sites/?"):
        private_dir(DELETED)
        dest = DELETED / f"{site.name}-{datetime.now():%Y%m%d-%H%M}"
        shutil.move(str(site.dir), dest)
        print(f"\n✓ Site '{site.name}' removed. Local copy: {dest.relative_to(HERE)}")
    else:
        shutil.rmtree(site.dir)
        print(f"\n✓ Site '{site.name}' removed, local files deleted too.")


def cmd_sites(a):
    sites = all_sites()
    if not sites:
        print("No sites yet. Make one with ./checkin.py new <name>")
        return
    for s in sites:
        site = Site(s)
        rows, _ = read_roster(site.roster)
        done = sum(1 for r in rows if r.get("checked_in") == "Yes")
        state = site.cfg.get("base_url") or "not set up"
        print(f"  {s:<20} {len(rows):>4} people  {done:>4} checked in (as of last pull)   {state}")


# ================================================================ roster + links.txt

def read_roster(path):
    if not path.exists():
        return [], list(ROSTER_COLS)
    with path.open(newline="", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f)
        rows = [{k.strip(): (v or "").strip() for k, v in r.items() if k} for r in rd]
        header = [h.strip() for h in (rd.fieldnames or []) if h]
    extras = [h for h in header if h not in ROSTER_COLS and h not in DROP_COLS]
    return [r for r in rows if r.get("name")], ROSTER_COLS + extras


def write_roster(path, rows, cols):
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def write_links_txt(site, rows):
    live = [r for r in rows if r.get("link")]
    lines = [f"Check-in links for {site.name}  ({len(live)} people, {datetime.now():%Y-%m-%d %H:%M})", ""]
    for r in live:
        lines += [r["name"], r["link"], ""]
    write_private(site.links, "\n".join(lines))


def fill_links(site, rows, refresh=False):
    new = []
    for r in rows:
        if refresh and r.get("link_id"):
            r["link"] = make_link(site, r["name"], r["link_id"])
        if not r.get("link_id"):
            r["link_id"] = secrets.token_hex(6)
            r["link"] = ""
        if not r.get("link"):
            r["link"] = make_link(site, r["name"], r["link_id"])
            new.append(r)
    return new


def add_names(site, names, label=lambda i: ""):
    """Add names to the site's roster. A name that's already taken (here or earlier in
    the same batch) asks for a different one, e.g. with a last name."""
    rows, cols = read_roster(site.roster)
    taken = {name_key(r["name"]) for r in rows}
    interactive = sys.stdin.isatty()
    added, skipped = [], []
    for i, raw in enumerate(names):
        name = clean_name(raw)
        while name and name_key(name) in taken:
            if not interactive:
                print(f"  skipped {label(i)}'{name}': already on the list")
                skipped.append(name)
                name = ""
                break
            print(f"  {label(i)}'{name}' is already on the {site.name} list.")
            name = clean_name(ask("    Type a different name (e.g. add their last name), or Enter to skip: "))
            if not name:
                skipped.append(clean_name(raw))
        if not name:
            continue
        taken.add(name_key(name))
        rows.append({"name": name})
        added.append(name)
    new = fill_links(site, rows)
    write_roster(site.roster, rows, cols)
    write_links_txt(site, rows)
    return rows, new, skipped


def report_added(site, rows, new, skipped):
    if len(new) <= 15:
        for r in new:
            print(f"\n  {r['name']}\n  {r['link']}")
    print(f"\n✓ {len(new)} new link{'s' if len(new) != 1 else ''} for {site.name} "
          f"({len(rows)} people total{f', {len(skipped)} skipped' if skipped else ''}).")
    print(f"  Copy-paste list:  sites/{site.name}/links.txt")
    print(f"  Spreadsheet:      sites/{site.name}/roster.csv")


# ================================================================ spreadsheet reading

def read_table(path):
    """Rows (lists of strings) from .xlsx, .ods, .csv or .txt (first sheet)."""
    ext = path.suffix.lower()
    if ext in (".csv", ".tsv"):
        with path.open(newline="", encoding="utf-8-sig") as f:
            sample = f.read(4096)
            f.seek(0)
            try:
                dialect = csv.Sniffer().sniff(sample, ",;\t")
            except csv.Error:          # one column (just names): no delimiter to find
                dialect = csv.excel
            return [list(r) for r in csv.reader(f, dialect)]
    if ext == ".txt":
        return [[line] for line in path.read_text(encoding="utf-8-sig").splitlines()]
    if ext in (".xlsx", ".xlsm"):
        return read_xlsx(path)
    if ext == ".ods":
        return read_ods(path)
    if ext == ".xls":
        die("Old .xls files aren't supported. In Excel/LibreOffice use Save As → .xlsx (or .csv) and try again.")
    die(f"Don't know how to read {ext} files. Use .xlsx, .ods, .csv or .txt.")


def read_xlsx(path):
    M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(f"{M}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{M}t")))
        # first sheet in workbook order
        sheet = "xl/worksheets/sheet1.xml"
        try:
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            rid = next(wb.iter(f"{M}sheet")).get(f"{R}id")
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            target = next(r.get("Target") for r in rels if r.get("Id") == rid)
            sheet = target.lstrip("/") if target.startswith("/") else "xl/" + target
        except (KeyError, StopIteration):
            pass
        rows = []
        for row in ET.fromstring(z.read(sheet)).iter(f"{M}row"):
            cells = {}
            for c in row.iter(f"{M}c"):
                col = 0
                for ch in re.match(r"[A-Z]+", c.get("r", "A")).group():
                    col = col * 26 + ord(ch) - 64
                t, v = c.get("t"), c.find(f"{M}v")
                if t == "s" and v is not None:
                    val = shared[int(v.text)]
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(f"{M}t"))
                else:
                    val = v.text if v is not None and v.text else ""
                cells[col - 1] = val
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
        return rows


def read_ods(path):
    T = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    X = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("content.xml"))
    table = next(root.iter(f"{T}table"), None)
    rows = []
    if table is None:
        return rows
    for row in table.iter(f"{T}table-row"):
        cells = []
        for c in row:
            if c.tag not in (f"{T}table-cell", f"{T}covered-table-cell"):
                continue
            text = "\n".join("".join(p.itertext()) for p in c.iter(f"{X}p"))
            cells += [text] * min(int(c.get(f"{T}number-columns-repeated", "1")), 1000)
        rep = min(int(row.get(f"{T}number-rows-repeated", "1")), 1000)
        rows += [cells] * (rep if any(x.strip() for x in cells) else 1)
    return rows


def names_from_table(rows):
    """Find the names: a 'name' column, or first + last name columns, or else the first column."""
    rows = [[clean_name(c) for c in r] for r in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return [], "the file is empty"
    head = [c.casefold() for c in rows[0]]
    find = lambda *opts: next((i for i, h in enumerate(head) if h in opts), None)
    full = find("name", "full name", "fullname", "full_name", "student", "student name", "person", "names")
    first = find("first name", "firstname", "first_name", "first", "given name")
    last = find("last name", "lastname", "last_name", "surname", "last", "family name")
    get = lambda r, i: r[i] if i is not None and i < len(r) else ""
    if full is not None:
        return [get(r, full) for r in rows[1:]], f"column '{rows[0][full]}'"
    if first is not None:
        return ([clean_name(f"{get(r, first)} {get(r, last)}") for r in rows[1:]],
                f"columns '{rows[0][first]}'" + (f" + '{rows[0][last]}'" if last is not None else ""))
    return [r[0] if r else "" for r in rows], "the first column (no 'Name' header found)"


# ================================================================ commands: people

def cmd_import(a):
    site = pick_site(a.site)
    site.need_ready()
    path = Path(a.file).expanduser()
    if not path.exists():
        die(f"Can't find {path}")
    names, source = names_from_table(read_table(path))
    names = [n for n in names if n]
    if not names:
        die(f"No names found in {path.name}.")
    preview = ", ".join(names[:5]) + (f", … (+{len(names) - 5} more)" if len(names) > 5 else "")
    print(f"Found {len(names)} names in {path.name}, from {source}:\n  {preview}")
    if sys.stdin.isatty() and not a.yes and not yes(f"Make links for them on '{site.name}'?", default=True):
        return
    rows, new, skipped = add_names(site, names, label=lambda i: f"row {i + 2}: ")
    report_added(site, rows, new, skipped)


def cmd_add(a):
    if not a.site and a.names and a.names[-1] in all_sites():   # `add "Jane Doe" family`
        a.site = a.names.pop()
    site = pick_site(a.site)
    site.need_ready()
    names = a.names
    if not names:
        print(f"Add people to '{site.name}'. Press Enter on a blank name to finish.")
        names = []
        rows, _ = read_roster(site.roster)
        taken = {name_key(r["name"]) for r in rows}
        while True:
            n = clean_name(ask("  Name: "))
            if not n:
                break
            while n and (name_key(n) in taken):
                print(f"    '{n}' is already on the list.")
                n = clean_name(ask("    Type a different name (e.g. add their last name), or Enter to skip: "))
            if n:
                taken.add(name_key(n))
                names.append(n)
    if not names:
        return
    report_added(site, *add_names(site, names))


def cmd_links(a):
    site = pick_site(a.site)
    site.need_ready()
    rows, cols = read_roster(site.roster)
    if not rows:
        die(f"No people on '{site.name}' yet. Use ./checkin.py import or ./checkin.py add")
    new = fill_links(site, rows, refresh=a.refresh)
    write_roster(site.roster, rows, cols)
    write_links_txt(site, rows)
    print(f"✓ sites/{site.name}/links.txt has {len(rows)} links" + (f" ({len(new)} new)" if new else "") + ".")


def cmd_pull(a):
    site = pick_site(a.site)
    site.need_ready()
    rows, cols = read_roster(site.roster)
    if not rows:
        die(f"No people on '{site.name}' yet.")
    text = admin(site, "GET", "/admin/export.csv")
    write_private(site.log, text)
    by_id = defaultdict(list)
    for e in csv.DictReader(text.splitlines()):
        by_id[e["link_id"]].append(e)

    known, not_in, flagged = set(), [], []
    for r in rows:
        ids = [i for i in [r.get("link_id", "")] + r.get("old_link_ids", "").split(";") if i]
        known.update(ids)
        evs = sorted((e for i in ids for e in by_id.get(i, [])), key=lambda e: e["time_utc"])
        if evs:
            ua = evs[0].get("user_agent", "")
            m = SCANNER_RE.search(ua)
            flag = "" if ua and not m else f"possible scanner ({m.group(0) if m else 'no browser info'})"
            r.update(checked_in="Yes", checkin_time=evs[0]["time_local"][:16], flag=flag)
            if flag:
                flagged.append(f"{r['name']} [{flag}]")
        else:
            r.update(checked_in="No", checkin_time="", flag="")
            not_in.append(r["name"])
    write_roster(site.roster, rows, cols)

    print(f"✓ sites/{site.name}/roster.csv updated: {len(rows) - len(not_in)} of {len(rows)} checked in.")
    if not_in:
        print(f"  Not checked in yet: {', '.join(not_in)}")
    if flagged:
        print(f"  Check these by hand, the check-in looks automated: {', '.join(flagged)}")
    stray = sorted({e["name"] for i, es in by_id.items() if i not in known for e in es})
    if stray:
        print(f"  Check-ins from links not in the roster: {', '.join(stray)}")


def cmd_revoke(a):
    site = pick_site(a.site)
    site.need_ready()
    rows, cols = read_roster(site.roster)
    ids = []
    for who in a.who:
        w = name_key(who)
        match = [r for r in rows if w in (name_key(r["name"]), r.get("link_id", ""))]
        if not match:
            print(f"  {who}: not on the {site.name} list")
            continue
        for r in match:
            if r.get("link_id"):
                ids.append(r["link_id"])
                old = [i for i in r.get("old_link_ids", "").split(";") if i]
                r["old_link_ids"] = ";".join(old + [r["link_id"]])
                r["link_id"] = r["link"] = ""
                print(f"  {r['name']}: link revoked")
    if not ids:
        return
    admin(site, "POST", "/admin/revoke", "\n".join(ids))
    write_roster(site.roster, rows, cols)
    write_links_txt(site, rows)
    print("✓ Done. ./checkin.py links gives them a new link; or delete their row in roster.csv.")


# ================================================================ commands: page / deploy / check

def read_page(site):
    if not site.page.exists():
        write_private(site.page, PAGE_TEMPLATE)
    text, message = {}, []
    for n, line in enumerate(site.page.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"\s*(HEADING|MESSAGE|PROMPT|BUTTON)\s*=(.*)$", line, re.I)
        if not m:
            die(f"sites/{site.name}/page.txt line {n} should start with HEADING =, PROMPT =, BUTTON = or MESSAGE =\n  {line}")
        if m.group(1).upper() == "MESSAGE":
            message.append(m.group(2).strip())
        else:
            text[m.group(1).lower()] = m.group(2).strip()
    text["message"] = "\n".join(message).strip()
    return text


def push_page(site, quiet=False):
    text = read_page(site)
    admin(site, "PUT", "/admin/page", json.dumps(text))
    if quiet:
        print(f"  Page text uploaded from sites/{site.name}/page.txt.")
        return
    print(f"✓ '{site.name}' check-in page updated:\n")
    print(f"  {text.get('heading') or 'Hi {name}'}")
    print(f"  loading: {text.get('prompt') or 'Checking you in…'}   (fallback button: {text.get('button') or 'Check in'})")
    for i, line in enumerate((text["message"] or "You're checked in. Thank you!").splitlines()):
        print(f"  {'after:   ' if i == 0 else '         '}  {line}")


def cmd_page(a):
    site = pick_site(a.site)
    site.need_ready()
    push_page(site)


def cmd_deploy(a):
    site = pick_site(a.site)
    site.need_ready()
    node_ok()
    wrangler("deploy", site=site, capture=False)


def run_check(site, quiet=False):
    ok_health = http(site, "GET", "/healthz", auth=False, soft=True)[0] == 200
    ok_admin = http(site, "GET", "/admin/ping", soft=True)[0] == 200
    path = urllib.parse.urlparse(make_link(site, "Setup test", "000000000000")).path
    ok_link = http(site, "GET", path, auth=False, soft=True)[0] == 200
    good = ok_health and ok_admin and ok_link
    if not quiet or not good:
        print(f"  Worker reachable   {'✓' if ok_health else '✗'}  {site.cfg['base_url']}")
        print(f"  Admin key matches  {'✓' if ok_admin else '✗'}")
        print(f"  Links verify       {'✓' if ok_link else '✗'}")
    if not good:
        die(f"Something's off. ./checkin.py setup -s {site.name} redeploys and re-uploads the keys.")
    if quiet:
        print("  Worker, admin key and link signing all check out.")


def cmd_check(a):
    site = pick_site(a.site)
    site.need_ready()
    run_check(site)


# ================================================================ main

def main():
    ap = argparse.ArgumentParser(description="Check-in links", formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 2)[2])
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")
    site_opt = argparse.ArgumentParser(add_help=False)
    site_opt.add_argument("-s", "--site", help="which site (default: the only one, or a menu)")

    p = sub.add_parser("new", help="create a new site (Worker + database with this name)")
    p.add_argument("name", nargs="?")
    p.set_defaults(fn=cmd_new)

    sub.add_parser("sites", help="list sites").set_defaults(fn=cmd_sites)

    p = sub.add_parser("import", parents=[site_opt], help="mass-add names from .xlsx/.ods/.csv/.txt")
    p.add_argument("file")
    p.add_argument("site_pos", nargs="?", metavar="site", help="which site (same as -s)")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask before making the links")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("add", parents=[site_opt], help="add people by name")
    p.add_argument("names", nargs="*", help='e.g. "Jane Doe" "Bob Smith" (none = type them in)')
    p.set_defaults(fn=cmd_add)

    p = sub.add_parser("links", parents=[site_opt], help="rewrite links.txt (and fill missing links)")
    p.add_argument("--refresh", action="store_true", help="rebuild every link (after new keys or URL)")
    p.add_argument("site_pos", nargs="?", metavar="site")
    p.set_defaults(fn=cmd_links)

    p = sub.add_parser("pull", parents=[site_opt], help="fill roster.csv with who checked in")
    p.add_argument("site_pos", nargs="?", metavar="site")
    p.set_defaults(fn=cmd_pull)
    p = sub.add_parser("page", parents=[site_opt], help="upload page.txt")
    p.add_argument("site_pos", nargs="?", metavar="site")
    p.set_defaults(fn=cmd_page)

    p = sub.add_parser("revoke", parents=[site_opt], help="disable someone's link")
    p.add_argument("who", nargs="+", help="name or link_id")
    p.set_defaults(fn=cmd_revoke)

    p = sub.add_parser("remove", parents=[site_opt], help="delete a site's Worker + database")
    p.add_argument("name", nargs="?", help="site to delete")
    p.set_defaults(fn=lambda a: cmd_remove(argparse.Namespace(site=a.name or a.site)))

    p = sub.add_parser("setup", parents=[site_opt], help="redo setup for a site (redeploy, re-upload keys)")
    p.add_argument("--new-keys", action="store_true", help="fresh keys (old links stop working)")
    p.add_argument("site_pos", nargs="?", metavar="site")
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("deploy", parents=[site_opt], help="redeploy after editing src/worker.js")
    p.add_argument("site_pos", nargs="?", metavar="site")
    p.set_defaults(fn=cmd_deploy)
    p = sub.add_parser("check", parents=[site_opt], help="test connection, keys, link signing")
    p.add_argument("site_pos", nargs="?", metavar="site")
    p.set_defaults(fn=cmd_check)

    a = ap.parse_args()
    if getattr(a, "site_pos", None) and not getattr(a, "site", None):
        a.site = a.site_pos
    private_dir(SITES)
    if DELETED.exists():
        os.chmod(DELETED, 0o700)
    try:
        a.fn(a)
    except KeyboardInterrupt:
        print()
        sys.exit(130)


if __name__ == "__main__":
    main()
