# AWS primary watcher (systemd)

An always-on Linux server runs `dump_chart.py` as the systemd unit **`ga6-watch`**, checking every
30 s. GitHub Actions stays on standby: it polls only when `status.json` (`"host": "aws"`) is more
than 15 min old. We added the server because GitHub's cron trigger proved unreliable and once
left a 7.6-hour gap overnight.

Before this guide, finish README sections 3 and 4: you need a working `GA6_QUERY` and your own
public repo (`OWNER/NAME`).

| File | Goes to |
|---|---|
| `ga6-watch.service` | `/etc/systemd/system/ga6-watch.service` on the server |
| `ga6-night-chart.env.example` | `~/ga6-night-chart.env` on the server (mode 600, real values) |
| `ga6-set-link.sh` | runs on **your laptop**; sends a fresh chart link to the server and restarts it |

Tested on Ubuntu 26.04, t3.micro (1 GB RAM + 2 GB swap), Python 3.14, Playwright 1.66.

---

## Step 1: Create the server

1. AWS Console → EC2 → **Launch instance**: Ubuntu LTS, `t3.micro` (free tier eligible), a new
   key pair (download the `.pem`), and a security group that allows **SSH (22) from My IP**. No
   other inbound ports are needed: the watcher only makes outbound requests.
2. On your laptop:
   ```bash
   chmod 400 ~/Downloads/<key>.pem && mv ~/Downloads/<key>.pem ~/.ssh/
   ssh -i ~/.ssh/<key>.pem ubuntu@<server-public-ip>      # answer "yes" once
   ```
   Any always-on Ubuntu/Debian machine works the same way.

## Step 2: Install (on the server)

```bash
sudo apt update && sudo apt install -y git python3 python3-venv curl
# 1 GB RAM is tight for Chromium: add 2 GB swap (skip if `swapon --show` already lists some)
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

REPO=OWNER/NAME                                     # <- your repo from README section 4
git clone "https://github.com/$REPO.git" ~/ga6-night-chart
cd ~/ga6-night-chart
python3 -m venv .venv && .venv/bin/pip install -q playwright
sudo .venv/bin/python -m playwright install-deps chromium
.venv/bin/python -m playwright install chromium
.venv/bin/python -c "from playwright.sync_api import sync_playwright as s; p=s().start(); b=p.chromium.launch(); print('chromium ok'); b.close(); p.stop()"
```

The last line must print `chromium ok`.

## Step 3: Create a GitHub token for pushing

GitHub → Settings → Developer settings → **Fine-grained tokens** → Generate:
* Repository access: **Only select repositories** → your repo
* Permissions: **Contents: Read and write** (nothing else)
* Expiration: after the GA6 close date

## Step 4: Write the secrets file and the git credential helper

```bash
cp ~/ga6-night-chart/deploy/aws/ga6-night-chart.env.example ~/ga6-night-chart.env
chmod 600 ~/ga6-night-chart.env
nano ~/ga6-night-chart.env      # fill GA6_QUERY, GH_PUSH_TOKEN, GITHUB_REPOSITORY (+ optional fallbacks)
```

Keep the file in systemd format: one `KEY=value` per line, no quotes, and no comment after a
value on the same line.

Then let git push with that token. The helper reads `$GH_PUSH_TOKEN` from the environment
systemd provides, so the token is never written into `.git/config`:

```bash
cd ~/ga6-night-chart
git config credential.helper '!f() { echo username=x-access-token; echo "password=$GH_PUSH_TOKEN"; }; f'
GH_PUSH_TOKEN="$(grep '^GH_PUSH_TOKEN=' ~/ga6-night-chart.env | cut -d= -f2-)" git push --dry-run && echo "push ok"
```

You should see `push ok`. If not, check the token's repo and permission.

## Step 5 (optional): Claude fallback

The Claude fallback is used only when the direct parsers find fewer than 3 date codes. Claude
gets only `chart.png`, read-only.

```bash
curl -fsSL https://claude.ai/install.sh | bash        # installs ~/.local/bin/claude
~/.local/bin/claude --version
```

On your laptop, run `claude setup-token` and copy the token. Put it in `~/ga6-night-chart.env` as
`CLAUDE_CODE_OAUTH_TOKEN=...`, and set `CLAUDE_BIN=/home/ubuntu/.local/bin/claude`.
`GEMINI_API_KEY=...` also works as a second fallback.

## Step 6: Install and start the service

```bash
sudo cp ~/ga6-night-chart/deploy/aws/ga6-watch.service /etc/systemd/system/
# the unit assumes user "ubuntu" and /home/ubuntu; edit User=/paths first if yours differ
sudo systemctl daemon-reload
sudo systemctl enable --now ga6-watch
sleep 70; systemctl is-active ga6-watch; tail -5 ~/ga6-night-chart.out
```

Expected: `active`, and `no chart open` lines about 30 s apart. Within ~8 minutes, `status.json` on
GitHub shows `"host": "aws"`. From then on the Actions runs log that they are on standby.

The unit stops itself at **21 Dec 2026 00:30 IST** (GA6 closes 20 Dec 23:59:59 IST). It restarts
on failure (`Restart=on-failure`), and starts again after a reboot (`enable`).
`MemoryMax=700M` + `OOMScoreAdjust=500` protect other services on the same box if Chromium spikes.

## Step 7: Updating the chart link later (from your laptop)

```bash
GA6_HOST=ubuntu@<server-public-ip> GA6_KEY=~/.ssh/<key>.pem bash deploy/aws/ga6-set-link.sh
```

Paste the link (the input is hidden). The script checks the link with GA6 first (it must return
HTTP 200), replaces `GA6_QUERY` in the env file, restarts the unit, and shows the last log lines.
If you use the Actions backup too, update that secret as well (README section 7).

## Operate

```bash
systemctl status ga6-watch                 # running?
tail -f ~/ga6-night-chart.out              # live log
sudo systemctl restart ga6-watch           # restart (coverage gap of a few seconds)
cd ~/ga6-night-chart && git pull --rebase  # pick up code changes, then restart
```

Kill switch: set `control.json` to `{"paused": true}` (dashboard button or a GitHub edit). Both
the AWS and Actions watchers read it on every tick.
