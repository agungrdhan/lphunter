# Deploying & Updating on a Linux VPS (systemd)

This is the recommended way to run the bot on a VPS: **systemd keeps it alive,
and the deploy script gives you fast, safe updates without losing state.**

Your bot already reloads ALL of its state (positions, PnL, wallet, AI model,
engine/ai toggles) from `state.json` on every start — so a restart is cheap and
does **not** lose or interrupt any live position.

---

## First-time setup (one time)

On the VPS, as your user (e.g. `ubuntu`):

```bash
# 1. Clone the repo into the dir used by systemd
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git curl
git clone <your-repo-url> /home/ubuntu/meteora-dlmm-bot
cd /home/ubuntu/meteora-dlmm-bot

# 2. Create venv + install deps
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt

# 3. Config
cp .env.example .env
nano .env      # set TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, WALLET_*,
               # WALLET_PASSPHRASE, SOLANA_RPC_URL, etc.

# 4. Install the systemd service
sudo cp deploy/meteorabot.service /etc/systemd/system/meteorabot.service
sudo nano /etc/systemd/system/meteorabot.service   # set User= to your user
sudo systemctl daemon-reload
sudo systemctl enable --now meteorabot

# 5. Verify
systemctl status meteorabot
journalctl -u meteorabot -f
```

> If your `deploy/meteorabot.service` already references the right user/paths,
> skip the `nano` step.

---

## Updating the bot (fast, safe)

While the bot is **live**, on the VPS:

```bash
cd /home/ubuntu/meteora-dlmm-bot
git pull                          # get the new code (from your repo)
bash deploy/deploy.sh             # warm-up check → stop → start → health check
```

That's it. The script:

1. Warm-up compiles/imports the new code **before** touching the live bot.
2. Backs up `state.json`, `.env`, `wallet.json`.
3. Sends you a **Telegram notice** ("maintenance, restarting…").
4. Stops, pulls latest, starts, health-checks.
5. If the new code fails to import, it **rolls back** and restarts the old code.
6. Sends "update complete" when back online.

Restart downtime is only a few seconds; **positions & PnL are preserved.**

For a full dependency rebuild: `bash deploy/deploy.sh --hard`

---

## Pushing changes from your dev machine

Your normal flow:

```bash
# on your machine, after making a fix:
git add -A
git commit -m "fix: ..."
git push

# on the VPS:
cd /home/ubuntu/meteora-dlmm-bot && git pull && bash deploy/deploy.sh
```

---

## Notes / tips

- **Logs:** `journalctl -u meteorabot -f`
- **Restart manually:** `sudo systemctl restart meteorabot`
- **Stop:** `sudo systemctl stop meteorabot` (autonomous op halts; process still
  could be used for manual Telegram actions if you keep it running — see below)
- **Runtime toggles without any restart:** use the **⚙️ Settings → Engine
  Shutdown/Start** and **🧠 AI Learning** toggles — those are read per-scan and
  change instantly, no deploy needed.
- **`state.json` is your source of truth.** Always keep a backup; the deploy
  script makes `state.json.bak.<ts>` automatically.
- **No hot-reload of code** — Python in-memory state can't be patched safely on
  a live process. Use the restart-based deploy flow; it's fast and safe.
