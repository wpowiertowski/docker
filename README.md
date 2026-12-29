# About

Docker setups I use for hobby projects. Most directories have a `Makefile` with the usual commands (`make up`, `make down`, `make pull`, …).

## VPS stacks

These run on the VPS. Merging to `main` deploys them: `deploy/sync.py` runs from cron, fast-forwards the checkout to `origin/main` and redeploys each stack whose files changed.

- `ghost` -> Ghost 6 blog with MySQL 8.4, Caddy, a Cloudflare Tunnel, Tinybird traffic analytics, posse (syndicates posts elsewhere) and volume backups
- `forgejo` -> Forgejo 15 LTS with private, read-only mirrors of the `wpowiertowski/*` GitHub repos, behind Cloudflare Access
- `healthloom`, `lumivault`, `ownpost` -> nginx static sites for the HealthLoom, LumiVault and Ownpost apps, each behind its own Cloudflare Tunnel

## VPS monitors

Python scripts run from cron on the VPS. They send Pushover notifications.

- `deploy` -> `sync.py`, the auto-deploy described above
- `patch-monitor` -> alerts on unattended-upgrades failures, packages pending too long and reboots that don't happen
- `resource-monitor` -> flags containers whose CPU, memory, network or disk use departs from a 7-day baseline, and containers that crash or restart
- `vuln-monitor` -> daily check of the running images against new pwn.watch incidents

## Other setups

- `devbox` -> Ubuntu 24.04 dev container with Python 3.14, Poetry and SSH on port 2222
- `gh-runner-coordinator` -> GitHub Actions runner coordinator that starts worker machines with Wake-on-LAN
- `homebridge` -> Homebridge container for HomeKit integration
- `python` -> base "hello-world" docker setup with Poetry for dependency resolution and VS Code debug capabilities
- `schwab-trading` -> Python 3.12 dev environment for automated trading with the Charles Schwab API (schwab-py)
- `sp500` -> rebalancer for S&P 500 + FTSE Developed ex-US that caps the buy list to the top N names
- `vcmi` -> VCMI (Heroes of Might and Magic III engine) with web-based GUI via noVNC (ARM64)
- `verilator` -> minimal Verilator + cocotb image for RTL simulation (based on the OpenTitan container setup)
