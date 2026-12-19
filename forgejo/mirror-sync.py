#!/usr/bin/env python3
"""Keep a Forgejo pull mirror of every GitHub repo owned by OWNER.

Run hourly from cron on the VPS. Forgejo fetches each mirror on its own every
hour; this script only manages the set of mirrors and watches them:

- creates a private mirror for each GitHub repo of OWNER that has none;
- alerts when a repo is renamed, removed or changes visibility on GitHub
  (mirrors are never deleted, except to re-create them on a token change);
- alerts when a mirror's default branch is still behind GitHub two hours after
  the last push, which means Forgejo's syncs are failing;
- alerts when the GitHub token expires within EXPIRY_WARN_DAYS;
- re-creates the mirrors when the GitHub token changes, because Forgejo keeps
  each mirror's credentials in its git remote and its API cannot update them.

Lasting problems are alerted once, and again only if the message changes.
Needs GITHUB_TOKEN_FILE (a fine-grained token with read-only Contents and
Metadata) and FORGEJO_TOKEN_FILE (made by `make mirror-token`, scopes write:repository
and write:user; deleting a user's repo needs the latter).
MIRROR_DRY_RUN=1 reads everything but creates, deletes and sends nothing.
"""
import fcntl
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

OWNER = "wpowiertowski"
FORGEJO_API = "http://127.0.0.1:3000/api/v1"
GITHUB_API = "https://api.github.com"
CONF_DIR = os.path.expanduser("~/.config/forgejo-mirror")
GITHUB_TOKEN_FILE = os.path.join(CONF_DIR, "github.token")
FORGEJO_TOKEN_FILE = os.path.join(CONF_DIR, "forgejo.token")
STATE_DIR = os.path.expanduser("~/.local/state/forgejo-mirror")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
ENV_FILE = os.path.expanduser("~/.config/vuln-monitor/pushover.env")

MIRROR_INTERVAL = "1h"
BEHIND_GRACE = timedelta(hours=2)
EXPIRY_WARN_DAYS = 14
DRY_RUN = bool(os.environ.get("MIRROR_DRY_RUN"))


def log(msg):
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def load_env():
    env = {}
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"'")
    return env


def notify(title, message, priority=0):
    if DRY_RUN:
        log(f"dry-run notify: {title}: {message}")
        return
    try:
        env = load_env()
        data = urllib.parse.urlencode({
            "token": env["PUSHOVER_TOKEN"], "user": env["PUSHOVER_USER"],
            "title": title[:250], "message": message[:1024], "priority": priority,
        }).encode()
        urllib.request.urlopen("https://api.pushover.net/1/messages.json", data, timeout=30).read()
    except Exception as e:
        log(f"notify failed: {e}")


def read_token(path):
    try:
        with open(path) as f:
            token = f.read().strip()
    except FileNotFoundError:
        raise RuntimeError(f"missing {path}")
    if not token:
        raise RuntimeError(f"{path} is empty")
    return token


class HTTPError(RuntimeError):
    def __init__(self, label, status, body):
        super().__init__(f"{label}: HTTP {status} {body[:300]}")
        self.status = status


def request(method, url, token, body=None, accept="application/json", timeout=60, label=None):
    """Returns (parsed JSON or text, response headers)."""
    headers = {"Authorization": f"token {token}", "Accept": accept, "User-Agent": "forgejo-mirror-sync"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # The label never contains the token; urllib errors only name the host.
    label = label or f"{method} {urllib.parse.urlsplit(url).path}"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            hdrs = r.headers
    except urllib.error.HTTPError as e:
        raise HTTPError(label, e.code, e.read().decode(errors="replace").strip())
    except urllib.error.URLError as e:
        raise RuntimeError(f"{label}: {e.reason}")
    if accept == "application/json":
        return (json.loads(raw) if raw else None), hdrs
    return raw.strip(), hdrs


def github_repos(token):
    """Repos owned by OWNER that the token can read, and the token's expiry header."""
    repos, expiry, page = {}, None, 1
    while True:
        batch, hdrs = request("GET", f"{GITHUB_API}/user/repos?affiliation=owner&per_page=100&page={page}", token)
        expiry = expiry or hdrs.get("github-authentication-token-expiration")
        for r in batch:
            if r["owner"]["login"] == OWNER:
                repos[str(r["id"])] = r
        if len(batch) < 100:
            return repos, expiry
        page += 1


def forgejo_repos(token):
    repos, page = {}, 1
    while True:
        batch, _ = request("GET", f"{FORGEJO_API}/user/repos?limit=50&page={page}", token)
        for r in batch:
            if r["owner"]["login"] == OWNER:
                repos[r["name"]] = r
        if len(batch) < 50:
            return repos
        page += 1


def parse_expiry(value):
    """GitHub sends e.g. '2027-12-19 08:00:00 UTC' or '2027-12-19 08:00:00 -0800'."""
    for fmt in ("%Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S %z"):
        try:
            t = datetime.strptime(value, fmt)
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def create_mirror(repo, gh_token, fj_token):
    body = {
        "clone_addr": repo["clone_url"],
        "service": "git",
        "auth_username": OWNER,
        "auth_password": gh_token,
        "repo_owner": OWNER,
        "repo_name": repo["name"],
        "mirror": True,
        "mirror_interval": MIRROR_INTERVAL,
        "private": True,
        "wiki": bool(repo.get("has_wiki")),
        "description": (repo.get("description") or "")[:2048],
    }
    if DRY_RUN:
        log(f"dry-run create mirror {repo['name']}")
        return
    request("POST", f"{FORGEJO_API}/repos/migrate", fj_token, body, timeout=900,
            label=f"create mirror {repo['name']}")


def delete_mirror(name, fj_token):
    if DRY_RUN:
        log(f"dry-run delete mirror {name}")
        return
    request("DELETE", f"{FORGEJO_API}/repos/{OWNER}/{urllib.parse.quote(name)}", fj_token,
            label=f"delete mirror {name}")


def behind(repo, mirror, gh_token, fj_token, now):
    """A message if the mirror's default branch differs from GitHub's after the grace period."""
    if repo.get("size", 0) == 0 or not repo.get("pushed_at"):
        return None  # empty repo: no branch to compare
    pushed = datetime.fromisoformat(repo["pushed_at"].replace("Z", "+00:00"))
    if now - pushed < BEHIND_GRACE:
        return None
    branch = repo["default_branch"]
    quoted = urllib.parse.quote(branch, safe="")
    try:
        gh_sha, _ = request("GET", f"{GITHUB_API}/repos/{OWNER}/{urllib.parse.quote(repo['name'])}/commits/{quoted}",
                            gh_token, accept="application/vnd.github.sha")
    except HTTPError as e:
        if e.status in (404, 409):  # no commits yet
            return None
        raise
    try:
        fj, _ = request("GET", f"{FORGEJO_API}/repos/{OWNER}/{urllib.parse.quote(mirror['name'])}/branches/{quoted}",
                        fj_token)
        fj_sha = fj["commit"]["id"]
    except HTTPError as e:
        if e.status != 404:
            raise
        fj_sha = None
    if fj_sha == gh_sha:
        return None
    have = fj_sha[:7] if fj_sha else "no such branch"
    return f"{mirror['name']}: {branch} is {have} here, {gh_sha[:7]} on GitHub"


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(os.path.join(STATE_DIR, "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return

    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    known = state.get("github", {})  # GitHub repo id -> {"name", "private"}
    old_alerts = state.get("alerts", {})
    made_with = state.get("made_with", {})  # mirror name -> sha256 of the GitHub token it was created with
    alerts = {}  # lasting problems this run: key -> message
    events = []  # one-off news this run
    now = datetime.now(timezone.utc)

    try:
        gh_token = read_token(GITHUB_TOKEN_FILE)
        fj_token = read_token(FORGEJO_TOKEN_FILE)
        gh, expiry = github_repos(gh_token)
        fj = forgejo_repos(fj_token)
    except Exception as e:
        alerts["error"] = str(e)
        # Nothing else was checked: keep the earlier problems so they are not re-sent next run.
        alerts.update({k: v for k, v in old_alerts.items() if k != "error"})
        gh = None

    if gh is not None:
        token_sha = hashlib.sha256(gh_token.encode()).hexdigest()

        # GitHub-side changes since the last run.
        for rid, old in known.items():
            new = gh.get(rid)
            if new is None:
                events.append(f"{old['name']} is gone from GitHub (deleted, transferred, or the token lost access); its mirror is kept")
            elif new["name"] != old["name"]:
                events.append(f"{old['name']} was renamed to {new['name']} on GitHub; mirroring it as {new['name']}, delete the {old['name']} mirror when you no longer need it")
            elif new["private"] != old["private"]:
                events.append(f"{new['name']} is now {'private' if new['private'] else 'public'} on GitHub")

        # Forgejo keeps each mirror's credentials in its git remote, and its API cannot change
        # them, so a mirror made with an older token is deleted and created again below.
        for name, m in fj.items():
            if m.get("mirror"):
                made_with.setdefault(name, token_sha)  # adopt mirrors this script has no record of
        redo = [r["name"] for r in gh.values()
                if r["name"] in fj and fj[r["name"]].get("mirror") and made_with.get(r["name"]) != token_sha]
        deleted = 0
        for name in redo:
            try:
                delete_mirror(name, fj_token)
                del fj[name]
                made_with.pop(name, None)
                deleted += 1
            except Exception as e:
                alerts[f"rotate:{name}"] = str(e)
        if deleted:
            events.append(f"GitHub token changed: re-creating {deleted} mirror{'s' if deleted != 1 else ''} with it")

        created = []
        for r in sorted(gh.values(), key=lambda r: r["name"]):
            m = fj.get(r["name"])
            if m is None:
                try:
                    create_mirror(r, gh_token, fj_token)
                    made_with[r["name"]] = token_sha
                    created.append(r["name"])
                except Exception as e:
                    alerts[f"create:{r['name']}"] = str(e)
            elif not m.get("mirror"):
                alerts[f"create:{r['name']}"] = f"{r['name']} exists on Forgejo but is not a mirror"
            else:
                try:
                    msg = behind(r, m, gh_token, fj_token, now)
                except Exception as e:
                    msg = f"{r['name']}: could not compare with GitHub: {e}"
                if msg:
                    alerts[f"behind:{r['name']}"] = msg
        if created:
            events.append(f"New mirrors: {', '.join(created)}")

        if expiry:
            t = parse_expiry(expiry)
            if t is None:
                alerts["expiry"] = f"cannot parse the GitHub token's expiry '{expiry}'"
            elif t - now < timedelta(days=EXPIRY_WARN_DAYS):
                days = (t - now).days
                # The message changes only when crossing into the last 3 days, so this alerts at most twice.
                alerts["expiry"] = (f"GitHub token expires on {t:%Y-%m-%d}"
                                    + (" (within 3 days)" if days < 3 else "")
                                    + f"; replace {GITHUB_TOKEN_FILE}")

        known = {rid: {"name": r["name"], "private": r["private"]} for rid, r in gh.items()}

    fresh = {k: v for k, v in alerts.items() if old_alerts.get(k) != v}
    cleared = [k for k in old_alerts if k not in alerts]
    for k, v in alerts.items():
        log(f"problem {k}: {v}")
    for e in events:
        log(e)

    state["github"] = known
    state["made_with"] = made_with
    state["alerts"] = alerts
    if not DRY_RUN:
        with open(STATE_FILE + ".tmp", "w") as f:
            json.dump(state, f, indent=1)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)

    if events:
        notify("Git mirrors", "\n".join(events), priority=-1)
    if fresh:
        notify("Git mirrors: problem", "\n".join(fresh.values()), priority=1)
    if cleared:
        notify("Git mirrors: resolved", ", ".join(sorted(cleared)), priority=-1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"error: {e}")
        notify("Git mirrors: script error", str(e), priority=1)
        sys.exit(1)
