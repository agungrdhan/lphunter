# 🤖 LPHunter Bot — VPS Operating Guide (beginner-friendly)

You are running your Meteora DLMM bot on a **VPS** (a computer in the cloud that
stays on 24/7). This guide tells you the essentials: how to log in, check it's
alive, start/stop it, and update it — in plain language.

---

## 🛠️ INSTALLATION — from zero to fully live

Follow these in order. Copy each command, paste, press Enter. This is the
exact path to get the bot running on a fresh VPS.

### Step 0 — On your computer (do this first)
1. Make sure your repo is pushed to GitHub (private repo `lphunter`).
2. Create a **GitHub Personal Access Token** so the VPS can download your code:
   - GitHub → avatar → **Settings → Developer settings → Personal access tokens
     → Tokens (classic) → Generate new token**
   - Name: `lphunter-vps`, Expiration: e.g. 90 days
   - Scopes: tick **`repo`** (private repos)
   - **Generate** → copy the token (`ghp_...`). Save it — shown only once.
3. Keep your current `.env` values handy (see Step 4).

### Step 1 — Log into the VPS (from your computer's terminal)
```
ssh root@<YOUR_VPS_IP>
```
Type `yes` if asked, then your VPS password.

### Step 2 — Update system + install tools (on the VPS)
```
apt update
apt upgrade -y
apt install -y git curl python3 python3-venv python3-pip
```

### Step 3 — Download your code (with the GitHub token)
```
git config --global credential.helper store
git clone https://github.com/agungrdhan/lphunter.git
```
When it asks for a password, **paste your GitHub token** (`ghp_...`), not your
GitHub password.

### Step 4 — Create your settings file (`.env`)
```
cd lphunter
cp .env.example .env
nano .env
```
Fill in these (your real values):
- `TELEGRAM_BOT_TOKEN=...`
- `TELEGRAM_CHAT_ID=...`
- `WALLET_ADDRESS=...`
- `WALLET_PASSPHRASE=<choose a strong one>`
- `SOLANA_RPC_URL=...`
Leave the rest at defaults.
Save: press `Ctrl+O`, then `Enter`, then `Ctrl+X`.

### Step 5 — Put your wallet keypair on the VPS
```
nano wallet.json
```
Paste your OKX wallet keypair (the array of 64 numbers starting with `[`).
Save: `Ctrl+O`, `Enter`, `Ctrl+X`.
> ⚠️ This is your private key. Only do this inside your SSH session.

### Step 6 — Install dependencies
```
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
.venv/bin/pip install -q cryptography
```

### Step 7 — Fix the service file for root, then install it
```
sed -i 's/User=ubuntu/User=root/; s/Group=ubuntu/Group=root/; s#/home/ubuntu/#/root/#g' deploy/meteorabot.service
sed -i 's#/root/meteora-dlmm-bot#/root/lphunter#g' deploy/meteorabot.service
```
Check it's correct:
```
grep -E "User=|Group=|WorkingDirectory=|ExecStart=" deploy/meteorabot.service
```
It should show `/root/lphunter`. Then:
```
cp deploy/meteorabot.service /etc/systemd/system/meteorabot.service
systemctl daemon-reload
systemctl enable meteorabot
systemctl start meteorabot
```

### Step 8 — Verify it's live
```
systemctl status meteorabot
journalctl -u meteorabot -n 25 --no-pager
```
You should see `active (running)` and (a few seconds later) lines like:
- `telegram.ext.Application: Application started`
- `meteorabot.reconciler: reconcile pass start`
- `meteorabot.watcher: watcher pass start`

### Step 9 — Confirm on your phone
Open Telegram → your bot. Try **📊 Positions** or `/status`. If it replies,
**you're fully live.**

> ⚠️ **Important:** stop any local (Mac) bot first, or you'll get a
> "Conflict" error — only ONE instance can run per Telegram bot.

---

## ❓ The big question: "Will it run even if I log out?"

**YES.** ✅

- Your VPS is a computer that stays **always on** in the cloud.
- Your bot runs as a **background service** (called `meteorabot`).
- Once it's running, it keeps running **by itself, 24/7** — even if you close your
  laptop, log out of the VPS, or turn off your phone.
- It only stops if: (a) the VPS itself is turned off, (b) you manually stop it,
  or (c) it crashes (and even then it **auto-restarts** in ~3 seconds).

So: **start it once → it runs forever on its own.**

---

## 1. How to log into your VPS (from your computer)

Open **Terminal** (Mac) or **PowerShell** (Windows), then type:

```
ssh root@<YOUR_VPS_IP>
```

- `<YOUR_VPS_IP>` = the IP address your VPS provider gave you.
- It will ask for a password (or use your SSH key if you set one up).
- You'll see a prompt like: `root@sumopod-...:~#`  ← this means you're in.

> If you forget the IP, log into your VPS provider's website (e.g. Contabo,
> DigitalOcean, Hostinger) → your server's dashboard shows it.

---

## 2. Check the bot is alive (the #1 thing you'll do)

```
systemctl status meteorabot
```

Look for a green line: **`Active: active (running)`**

- If it says `active (running)` → ✅ the bot is running.
- If it says `failed` or `activating` → the bot crashed; it usually restarts
  itself, but if it keeps failing, follow section 5 below.

---

## 3. Watch what the bot is doing (live)

```
journalctl -u meteorabot -f --no-pager
```

This shows the bot's activity as it happens (scanning pools, TP/SL, rebalance,
wallet checks). To stop watching, press **Ctrl + C**.

> Tip: `-f` = follow (live). If you just want the last 50 lines without it
> freezing, use: `journalctl -u meteorabot -n 50 --no-pager`

---

## 4. Start / Stop / Restart the bot

| Action | Command |
|--------|---------|
| Stop the bot | `systemctl stop meteorabot` |
| Start the bot | `systemctl start meteorabot` |
| Restart it | `systemctl restart meteorabot` |
| Enable auto-start on VPS boot | `systemctl enable meteorabot` (already done) |

> **Stop = the bot stops trading.** Your positions are **not** closed or lost;
> they just stay as they are until you start the bot again.

---

## 5. Something looks wrong — what to do

1. Check status: `systemctl status meteorabot`
2. Read the last errors: `journalctl -u meteorabot -n 50 --no-pager`
3. Copy the error text and send it to me (the developer) — it helps me fix it.

---

## 6. Updating the bot (when I push a new fix/feature)

```
cd /root/lphunter
git pull
bash deploy/deploy.sh
```

This:
- Pulls the new code,
- Restarts the bot safely,
- Keeps your `state.json` (positions/PnL) and wallet untouched,
- Takes only a few seconds.

---

## 7. Daily "is it still working?" quick check

Do this once in a while (or when you're curious):

```
systemctl status meteorabot
```

If it's `active (running)`, you're good. If you want proof it's actually trading,
open your Telegram bot and tap **📊 Positions** or `/status`.

---

## 8. Important reminders

1. **Run only ONE instance.** Don't run the bot on your Mac at the same time as
   the VPS — they share the same Telegram bot token and will fight each other.
2. **Your keys live on the VPS.** `.env` and `wallet.json` are there. Don't share
   them with anyone.
3. **The VPS must stay powered on.** If your VPS provider has a "stop" or
   "power off" setting and it's off, the bot isn't running.
4. **Updates are safe.** The deploy script backs up your state automatically.

---

## Quick cheat-sheet

```
systemctl status meteorabot      # is it running?
journalctl -u meteorabot -f --no-pager   # watch it live (Ctrl+C to exit)
systemctl restart meteorabot     # restart it
systemctl stop meteorabot        # stop it
systemctl start meteorabot       # start it
cd /root/lphunter && git pull && bash deploy/deploy.sh   # update it
```
