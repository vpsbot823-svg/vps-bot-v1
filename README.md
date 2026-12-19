# VPS Deploy Bot

The agent connects OUT to the bot, so a node VPS needs no public port. It works on any Linux VPS.

## 1. Bot on Railway
Variables: DISCORD_TOKEN, OWNER_ID, DATA_DIR=/data, PORT=8080.
Then Settings > Networking > Generate Domain (port 8080). Railway fills in RAILWAY_PUBLIC_DOMAIN by itself.

## 2. Add a node (the easy way)
In Discord run:  /node-add  and pick a node (Local Node 1-11 or High Local Node 1-11).
The bot makes a secret token and replies with ONE command. Paste it on the VPS as root.
Running /node-add again for the same node makes a new token and disconnects the old one.

(Optional older way: put {"L1":{"token":"..."}} in the NODES_JSON variable instead.)

## What the agent does
It always connects, then picks how to host VPS:
  docker : real containers, RAM/CPU/disk limits enforced
  proot  : works without Docker, limits NOT enforced, needs ptrace allowed
  none   : connected but cannot host VPS (for example a VPS that is itself a container with ptrace blocked)
/create shows the backend next to each node.
