#!/usr/bin/env python3
"""Deploy merged changes: fast-forward this clone to origin/main and redeploy touched stacks.

Run from cron. Fetches origin/main and exits quietly when nothing is new.
Otherwise it fast-forwards the checkout, and for every stack in STACKS whose
files changed it pulls images, runs `docker compose up -d --build` (compose
recreates only services whose image or config changed) and restarts services
that bind-mount a changed file, since compose does not notice those edits.
A failed stack is retried on the next run. Sends a Pushover message on
success and on failure. DEPLOY_DRY_RUN=1 prints the commands instead of
running them (the fetch and merge still happen).

It also fast-forwards the separate git checkouts in CHECKOUTS (repos a stack
bind-mounts but this repo ignores, such as the Ghost theme) to their upstream
branch, and restarts the services that mount a changed file. A checkout
change alone pulls no images and recreates nothing. Checkout errors are
alerted once each, until they clear.

When a merge changes this script, it restarts itself on the merged version
before deploying anything, so new code (such as a stack added to STACKS in
the same merge) applies to that merge too.
"""
import fcntl
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELF = os.path.relpath(os.path.abspath(__file__), REPO)  # deploy/sync.py
STATE_DIR = os.path.expanduser("~/.local/state/deploy-sync")
PENDING = os.path.join(STATE_DIR, "pending.json")
CHECKOUT_ERRORS = os.path.join(STATE_DIR, "checkouts.json")
ENV_FILE = os.path.expanduser("~/.config/vuln-monitor/pushover.env")

STACKS = os.environ.get("DEPLOY_STACKS", "forgejo ghost healthloom lumivault ownpost").split()
# Separate clones, relative to REPO, that a stack bind-mounts.
CHECKOUTS = {"ghost": ["ghost/theme"]}
COMPOSE_FILES = ("compose.yml", "docker-compose.yml")
DRY_RUN = bool(os.environ.get("DEPLOY_DRY_RUN"))


def log(msg):
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def run(cmd, cwd=REPO, mutating=True):
    if DRY_RUN and mutating:
        log(f"dry-run [{os.path.relpath(cwd, REPO)}] {' '.join(cmd)}")
        return ""
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {(r.stderr or r.stdout).strip()[-500:]}")
    return r.stdout.strip()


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


def compose_file(stack):
    for name in COMPOSE_FILES:
        if os.path.exists(os.path.join(REPO, stack, name)):
            return name
    raise RuntimeError(f"no compose file in {stack}")


def service_ids(stack, cf):
    cwd = os.path.join(REPO, stack)
    services = json.loads(run(["docker", "compose", "-f", cf, "config", "--format", "json"], cwd, False))["services"]
    return {s: run(["docker", "compose", "-f", cf, "ps", "-q", s], cwd, False) for s in services}, services


def bind_mounted(services, changed_abs):
    """Services that bind-mount a changed file, or a directory containing one."""
    hits = set()
    for name, svc in services.items():
        for v in svc.get("volumes", []):
            src = v.get("source", "")
            if v.get("type") == "bind" and any(p == src or p.startswith(src.rstrip("/") + "/") for p in changed_abs):
                hits.add(name)
    return hits


def in_checkout(path):
    return any(path.startswith(c.rstrip("/") + "/") for cs in CHECKOUTS.values() for c in cs)


def update_checkouts():
    """Fast-forward each checkout to its upstream.

    Returns ({stack: changed paths}, {checkout: error}, {checkout: new short sha}).
    """
    changed, errors, heads = {}, {}, {}
    for stack, checkouts in CHECKOUTS.items():
        if stack not in STACKS:
            continue
        for rel in checkouts:
            cwd = os.path.join(REPO, rel)
            try:
                if not os.path.isdir(os.path.join(cwd, ".git")):
                    raise RuntimeError(f"{rel} is not a git checkout; clone it before deploying {stack}")
                run(["git", "fetch", "-q", "origin"], cwd, mutating=False)
                old = run(["git", "rev-parse", "HEAD"], cwd, mutating=False)
                new = run(["git", "rev-parse", "@{upstream}"], cwd, mutating=False)
                if old == new:
                    continue
                files = run(["git", "diff", "--name-only", old, new], cwd, mutating=False).splitlines()
                run(["git", "merge", "--ff-only", "-q", new], cwd)
                log(f"{rel}: {old[:7]} -> {new[:7]}")
                changed.setdefault(stack, set()).update(f"{rel}/{f}" for f in files)
                heads[rel] = new[:7]
            except Exception as e:
                errors[rel] = str(e)
                log(f"{rel}: FAILED {e}")
    return changed, errors, heads


def report_checkout_errors(errors):
    """Alert on new or changed checkout errors only, and forget the ones that cleared."""
    old = json.load(open(CHECKOUT_ERRORS)) if os.path.exists(CHECKOUT_ERRORS) else {}
    fresh = {k: v for k, v in errors.items() if old.get(k) != v}
    if not DRY_RUN:
        with open(CHECKOUT_ERRORS, "w") as f:
            json.dump(errors, f)
    if fresh:
        notify("Checkout update FAILED", "\n".join(f"{k}: {v}" for k, v in fresh.items()), priority=1)


def deploy(stack, changed):
    cf = compose_file(stack)
    cwd = os.path.join(REPO, stack)
    before, services = service_ids(stack, cf)
    changed_abs = [os.path.join(REPO, p) for p in changed]
    if all(in_checkout(p) for p in changed):
        # Only a mounted checkout changed: restart its readers, leave images and containers alone.
        restart = sorted(s for s in bind_mounted(services, changed_abs) if before.get(s))
        if restart:
            run(["docker", "compose", "-f", cf, "restart", *restart], cwd)
        return [f"{s} (restarted)" for s in restart]
    run(["docker", "compose", "-f", cf, "pull", "--ignore-buildable"], cwd)
    run(["docker", "compose", "-f", cf, "up", "-d", "--build"], cwd)
    after, _ = service_ids(stack, cf)
    # Restart only services compose left running that read a changed bind mount.
    restart = sorted(s for s in bind_mounted(services, changed_abs) if before.get(s) and before[s] == after.get(s))
    if restart:
        run(["docker", "compose", "-f", cf, "restart", *restart], cwd)
    recreated = sorted(s for s in after if before.get(s) != after[s])
    return recreated + [f"{s} (restarted)" for s in restart]


def restart(lock, old):
    """Run the merged version of this script in place of this one, starting from commit `old`.

    The new process inherits the lock, so no other run can slip in between.
    """
    os.set_inheritable(lock.fileno(), True)
    env = dict(os.environ, DEPLOY_SYNC_FROM=old, DEPLOY_SYNC_LOCK_FD=str(lock.fileno()))
    os.execve(sys.executable, [sys.executable, os.path.join(REPO, SELF)], env)


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    # Set only when an earlier run of this script restarted itself after updating it.
    restarted_from = os.environ.pop("DEPLOY_SYNC_FROM", None)
    lock_fd = os.environ.pop("DEPLOY_SYNC_LOCK_FD", None)
    if lock_fd is not None:
        lock = os.fdopen(int(lock_fd), "w")  # still locked: flock locks survive exec
    else:
        lock = open(os.path.join(STATE_DIR, "lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return

    pending = json.load(open(PENDING)) if os.path.exists(PENDING) else {}
    work = {s: set(c["files"]) for s, c in pending.items()}

    run(["git", "fetch", "-q", "origin", "main"], mutating=False)
    old = restarted_from or run(["git", "rev-parse", "HEAD"], mutating=False)
    new = run(["git", "rev-parse", "origin/main"], mutating=False)
    if old != new:
        files = run(["git", "diff", "--name-only", old, new], mutating=False).splitlines()
        run(["git", "merge", "--ff-only", "-q", new])
        log(f"{old[:7]} -> {new[:7]}")
        if SELF in files and not restarted_from and not DRY_RUN:
            # This process still runs the old code, whose STACKS and logic may be out of date
            # (a stack added in this merge would be skipped for good). Let the new code decide.
            log(f"{SELF} changed: restarting with the new version")
            restart(lock, old)
        for p in files:
            stack = p.split("/", 1)[0]
            if stack in STACKS:
                work.setdefault(stack, set()).add(p)
    co_changed, co_errors, co_heads = update_checkouts()
    for stack, files in co_changed.items():
        work.setdefault(stack, set()).update(files)
    report_checkout_errors(co_errors)
    if not work:
        return

    done, failed, errors = {}, [], {}
    for stack, files in sorted(work.items()):
        try:
            done[stack] = deploy(stack, sorted(files))
            log(f"{stack}: ok {done[stack]}")
        except Exception as e:
            failed.append(stack)
            errors[stack] = str(e)
            log(f"{stack}: FAILED {e}")

    # Failed stacks stay pending so the next run retries them; alert only when the error changes.
    new_pending = {s: {"files": sorted(work[s]), "error": errors[s]} for s in failed}
    if not DRY_RUN:
        with open(PENDING, "w") as f:
            json.dump(new_pending, f)
    short = run(["git", "rev-parse", "--short", "HEAD"], mutating=False)
    if done:
        lines = [f"{s}: {', '.join(v) or 'no container changes'}" for s, v in done.items()]
        lines += [f"{rel} at {sha}" for rel, sha in co_heads.items()]
        notify(f"Deployed {short}", "\n".join(lines), priority=-1)
    fresh = [s for s in failed if pending.get(s, {}).get("error") != errors[s]]
    if fresh:
        notify(f"Deploy FAILED at {short}", "\n".join(f"{s}: {errors[s]}" for s in fresh), priority=1)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"error: {e}")
        notify("deploy-sync error", str(e), priority=1)
        sys.exit(1)
