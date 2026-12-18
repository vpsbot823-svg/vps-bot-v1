# VPS Deploy Bot

## How it fits together
- **bot/**  – the Discord bot (deploy it as one Railway service, add a Volume mounted at `/data`).
- **agent/** – one node. Deploy it once per node you want (up to 22). Each agent is a separate Railway service
  (or `docker run` on any Linux server) with env `NODE_TOKEN=<long random string>` and a public domain.
  Add a Volume at `/data` if you want VPS files to survive redeploys.

## Setup
1. Discord Developer Portal → create app + bot, copy the token. Invite with scope `bot applications.commands`.
2. Deploy N agents. For each, note its public URL and the token you chose.
3. Copy `bot/nodes.example.json` → `bot/nodes.json` and fill the nodes you have:
   `L1`–`L11` are "Local Node 1–11", `H1`–`H11` are "High Local Node 1–11". Empty ones show as 🔴 Offline.
   (On Railway you can instead paste the same JSON into the `NODES_JSON` variable so tokens stay out of git.)
4. Bot env: `DISCORD_TOKEN`, `OWNER_ID` (your Discord user id), `DATA_DIR=/data`, optional `GUILD_ID`, `BOT_BRAND`.
5. Start it. Owner runs `/add main-admin @user`; main admins run `/create`.

## Roles
| Role | /create | /add admin | /add main-admin | /manage |
|---|---|---|---|---|
| Owner (OWNER_ID) | ✅ | ✅ | ✅ | any user's VPS |
| Main admin | ✅ | ✅ | ❌ | any user's VPS |
| Admin | ❌ | ❌ | ❌ | any user's VPS |
| Normal user | ❌ | ❌ | ❌ | only their own |
