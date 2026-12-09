#!/usr/bin/env python3
"""Alert on patching problems that unattended-upgrades would otherwise hide.

Run from cron. Sends a Pushover notification when:
  - /var/run/reboot-required has been set for longer than the auto-reboot window,
  - apt-daily or apt-daily-upgrade failed, or unattended-upgrades has not run for days,
  - a package from the automatic origins has been pending for more than 48h.
Packages updated by hand on purpose (Docker engine, Tailscale) only produce one
low-priority reminder per distinct set of versions. A condition re-alerts at most
once per COOLDOWN_S and again right away if it clears and comes back.
PATCH_MONITOR_DRY_RUN=1 prints the findings without notifying or saving state;
`check.py --test` sends a test notification and exits.
"""
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

STATE_DIR = os.path.expanduser("~/.local/state/patch-monitor")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
ENV_FILE = os.path.expanduser("~/.config/vuln-monitor/pushover.env")

REBOOT_FLAG = "/var/run/reboot-required"
UPGRADE_STAMP = "/var/lib/apt/periodic/unattended-upgrades-stamp"
APT_UNITS = ("apt-daily.service", "apt-daily-upgrade.service")

# The upgrade runs around 06:00 UTC and the auto-reboot is set for 04:00 UTC,
# so a pending reboot normally clears within ~22h.
REBOOT_GRACE_S = 30 * 3600
STALE_S = 72 * 3600
PENDING_S = 48 * 3600
COOLDOWN_S = 24 * 3600
# Updated by hand on purpose (their apt repos are not in the automatic origins).
MANUAL_PREFIXES = ("docker-", "containerd", "tailscale")

DRY_RUN = bool(os.environ.get("PATCH_MONITOR_DRY_RUN"))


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


def notify(env, title, message, priority):
    data = urllib.parse.urlencode({
        "token": env["PUSHOVER_TOKEN"], "user": env["PUSHOVER_USER"],
        "title": title[:250], "message": message[:1024], "priority": priority,
    }).encode()
    urllib.request.urlopen("https://api.pushover.net/1/messages.json", data, timeout=30).read()


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, "LANG": "C"})


def age(path, now):
    try:
        return now - os.stat(path).st_mtime
    except FileNotFoundError:
        return None


def failed_units():
    bad = []
    for unit in APT_UNITS:
        result = run(["systemctl", "show", unit, "-p", "Result", "--value"]).stdout.strip()
        if result != "success":
            bad.append(f"{unit}: {result or 'unknown'}")
    return bad


def upgradable():
    pkgs = {}
    for line in run(["apt", "list", "--upgradable"]).stdout.splitlines():
        if "/" in line and "[upgradable from" in line:
            name, rest = line.split("/", 1)
            pkgs[name] = rest.split()[1]
    return pkgs


def gather():
    now = time.time()
    pkgs = []
    try:
        with open(REBOOT_FLAG + ".pkgs") as f:
            pkgs = f.read().split()
    except FileNotFoundError:
        pass
    return {
        "now": now,
        "reboot_age": age(REBOOT_FLAG, now),
        "reboot_pkgs": pkgs,
        "failed_units": failed_units(),
        "stamp_age": age(UPGRADE_STAMP, now),
        "pending": upgradable(),
    }


def evaluate(f, state):
    """Return [(key, title, message, priority)]; tracks first-seen times of pending packages in state."""
    alerts = []
    if f["reboot_age"] is not None and f["reboot_age"] > REBOOT_GRACE_S:
        names = ", ".join(f["reboot_pkgs"][:5]) or "unknown packages"
        alerts.append(("reboot", "Reboot pending",
                       f"reboot-required set for {f['reboot_age'] / 3600:.0f}h ({names}); "
                       "the automatic reboot did not happen", 1))
    if f["failed_units"]:
        alerts.append(("units", "apt upgrade job failed", "; ".join(f["failed_units"]), 1))
    if f["stamp_age"] is None or f["stamp_age"] > STALE_S:
        since = "never" if f["stamp_age"] is None else f"{f['stamp_age'] / 86400:.0f} days ago"
        alerts.append(("stale", "unattended-upgrades not running", f"last run: {since}", 1))

    auto = {n: v for n, v in f["pending"].items() if not n.startswith(MANUAL_PREFIXES)}
    manual = {n: v for n, v in f["pending"].items() if n.startswith(MANUAL_PREFIXES)}
    first_seen = state.setdefault("pending", {})
    for name in list(first_seen):
        if name not in auto:
            del first_seen[name]
    for name in auto:
        first_seen.setdefault(name, f["now"])
    stuck = sorted(n for n, t in first_seen.items() if f["now"] - t > PENDING_S)
    if stuck:
        alerts.append(("stuck", "Updates not being applied",
                       "pending for more than 48h: " + ", ".join(f"{n} {auto[n]}" for n in stuck[:8]), 0))
    if manual:
        versions = ", ".join(f"{n} {v}" for n, v in sorted(manual.items()))
        alerts.append(("manual:" + versions, "Manual update available",
                       f"{versions} (not in the automatic origins; update at a quiet moment)", -1))
    return alerts


def main():
    if "--test" in sys.argv:
        notify(load_env(), "patch-monitor test", "Test notification from patch-monitor", -1)
        log("test notification sent")
        return
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    facts = gather()
    alerts = evaluate(facts, state)
    sent = state.setdefault("sent", {})
    for key in [k for k in sent if k not in {a[0] for a in alerts}]:
        del sent[key]  # condition cleared: a recurrence alerts again right away

    if not alerts:
        stamp = facts["stamp_age"]
        log(f"ok: no reboot pending, last upgrade run {'never' if stamp is None else f'{stamp / 3600:.0f}h ago'}, "
            f"{len(facts['pending'])} upgradable")
    for key, title, message, priority in alerts:
        log(f"{title}: {message}")
        if key in sent and (key.startswith("manual:") or facts["now"] - sent[key] < COOLDOWN_S):
            continue
        if DRY_RUN:
            log(f"dry-run: would notify (priority {priority})")
            continue
        try:
            notify(load_env(), title, message, priority)
        except Exception as e:
            log(f"notify failed: {e}")
            continue
        sent[key] = facts["now"]

    if not DRY_RUN:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"error: {e}")
        sys.exit(1)
