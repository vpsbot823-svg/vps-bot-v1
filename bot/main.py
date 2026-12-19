"""
VPS Deploy Bot (Discord)
Commands: /create  /help  /manage  /add main-admin  /add admin
The bot itself holds no containers. It talks to "node agents" (see ../agent)
over HTTP, one agent per node. 22 nodes: L1-L11 (Local) and H1-H11 (High Local).
"""
import asyncio
import json
import os
import random
import re
import secrets
import sqlite3
import string
import time
from typing import Optional

import aiohttp
from aiohttp import web
import discord
from discord import app_commands

# ───────────────────────── config ─────────────────────────
TOKEN = os.environ["DISCORD_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])          # bot owner: can add main admins
GUILD_ID = os.getenv("GUILD_ID")                # optional: instant command sync in one server
BRAND = os.getenv("BOT_BRAND", "VPS Bot")
DATA_DIR = os.getenv("DATA_DIR", "./data")      # put a Railway volume here, or records are lost on redeploy
os.makedirs(DATA_DIR, exist_ok=True)

OS_CHOICES = {
    "ubuntu-22.04": "Ubuntu 22.04 LTS",
    "ubuntu-24.04": "Ubuntu 24.04 LTS",
    "ubuntu-20.04": "Ubuntu 20.04 LTS",
    "debian-12": "Debian 12",
}

NODE_KEYS_LOCAL = [f"L{i}" for i in range(1, 12)]
NODE_KEYS_HIGH = [f"H{i}" for i in range(1, 12)]
ALL_NODE_KEYS = NODE_KEYS_LOCAL + NODE_KEYS_HIGH

RED, GREEN, BLURPLE, GREY = 0xED4245, 0x57F287, 0x5865F2, 0x4F545C


def load_nodes() -> dict:
    raw = os.getenv("NODES_JSON")
    if raw:
        return json.loads(raw)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nodes.json")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


NODES = load_nodes()


def node_label(key: str) -> str:
    return ("Local Node " if key[0] == "L" else "High Local Node ") + key[1:]


def node_token_for(key: str):
    """Secret token for a node slot: made by /node-add (database), else from NODES_JSON."""
    r = db.execute("SELECT token FROM node_tokens WHERE node_key=?", (key,)).fetchone()
    if r:
        return r["token"]
    c = NODES.get(key)
    return c.get("token") if c and c.get("token") else None


# ───────────────────────── database ─────────────────────────
db = sqlite3.connect(os.path.join(DATA_DIR, "bot.db"), check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript(
    """
CREATE TABLE IF NOT EXISTS staff(user_id INTEGER PRIMARY KEY, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS node_tokens(node_key TEXT PRIMARY KEY, token TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vps(
  id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, node TEXT NOT NULL,
  ram INTEGER, cpu INTEGER, disk INTEGER, os TEXT, created_at REAL,
  fake_ip TEXT, fake_priv TEXT, fake_user TEXT, fake_pass TEXT
);
"""
)
db.commit()


def role_of(uid: int) -> str:
    if uid == OWNER_ID:
        return "owner"
    r = db.execute("SELECT role FROM staff WHERE user_id=?", (uid,)).fetchone()
    return r["role"] if r else "user"


def can_create(uid: int) -> bool:        # owner + main admins + admins
    return role_of(uid) in ("owner", "main", "admin")


def can_add_admin(uid: int) -> bool:     # owner + main admins (plain admins cannot)
    return role_of(uid) in ("owner", "main")


def is_staff(uid: int) -> bool:          # may manage anyone's VPS
    return role_of(uid) != "user"


def bot_enabled() -> bool:
    r = db.execute("SELECT value FROM settings WHERE key='enabled'").fetchone()
    return r is None or r["value"] == "1"


def set_bot_enabled(on: bool):
    db.execute(
        "INSERT INTO settings VALUES('enabled', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        ("1" if on else "0",),
    )
    db.commit()


def get_vps(vid: str):
    return db.execute("SELECT * FROM vps WHERE id=?", (vid,)).fetchone()


# ───────────────────────── fake credentials ─────────────────────────
def fake_ip() -> str:
    return ".".join(str(random.randint(a, b)) for a, b in ((20, 223), (0, 255), (0, 255), (1, 254)))


def fake_priv() -> str:
    return f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(2, 254)}"


def fake_pass() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(14))


def new_vps_id() -> str:
    n = db.execute("SELECT COUNT(*) c FROM vps").fetchone()["c"] + 1
    return f"vps-{int(time.time() * 1000)}{random.randint(100, 999)}-{n}"


# ───────────────────────── node client ─────────────────────────
class NodeError(Exception):
    pass


# ───────────── reverse-connected nodes ─────────────
# Each node agent (running on any VPS) dials OUT to this bot over a WebSocket.
# No public port is needed on the VPS. The bot sends requests down that socket.
class Hub:
    def __init__(self):
        self.conns: dict = {}      # node key -> websocket
        self.info: dict = {}       # node key -> last health info
        self.pending: dict = {}    # request id -> Future

    async def handler(self, request: web.Request):
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8 * 1024 * 1024)
        await ws.prepare(request)
        key = None
        try:
            hello = await asyncio.wait_for(ws.receive_json(), timeout=15)
            key, token = hello.get("node"), hello.get("token", "")
            expected = node_token_for(key) if key in ALL_NODE_KEYS else None
            if not expected or not secrets.compare_digest(str(expected), str(token)):
                await ws.send_json({"type": "error", "detail": "Bad node key or token"})
                await ws.close()
                return ws
            old = self.conns.get(key)
            if old is not None and not old.closed:
                await old.close()
            self.conns[key] = ws
            self.info[key] = hello.get("info", {})
            await ws.send_json({"type": "ok"})
            print(f"Node {key} connected")
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if data.get("type") == "hello":
                    self.info[key] = data.get("info", {})
                elif data.get("type") == "response":
                    fut = self.pending.pop(data.get("id"), None)
                    if fut and not fut.done():
                        fut.set_result(data)
        except Exception as e:
            print(f"Node socket error: {type(e).__name__}")
        finally:
            if key and self.conns.get(key) is ws:
                self.conns.pop(key, None)
                self.info.pop(key, None)
                print(f"Node {key} disconnected")
        return ws

    async def call(self, key: str, method: str, path: str, body=None, timeout: int = 30):
        ws = self.conns.get(key)
        if ws is None or ws.closed:
            raise NodeError("Node is offline (agent not connected).")
        rid = secrets.token_hex(8)
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        try:
            await ws.send_json({"type": "request", "id": rid, "method": method, "path": path, "body": body})
            res = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            raise NodeError("Node took too long to answer.")
        except ConnectionError:
            raise NodeError("Node disconnected.")
        finally:
            self.pending.pop(rid, None)
        if res.get("status", 500) >= 400:
            raise NodeError(str(res.get("data", {}).get("detail", f"Node returned HTTP {res.get('status')}")))
        return res.get("data", {})


hub = Hub()


async def node_call(key: str, method: str, path: str, body=None, timeout: int = 30):
    return await hub.call(key, method, path, body, timeout)


NODE_ERRORS: dict = {}  # kept for the dropdown text


async def all_node_status() -> dict:
    out = {}
    for k in ALL_NODE_KEYS:
        if k in hub.conns and not hub.conns[k].closed:
            out[k] = hub.info.get(k) or {"running": 0}
            NODE_ERRORS.pop(k, None)
        else:
            out[k] = None
            NODE_ERRORS[k] = "agent not connected" if node_token_for(k) else "not configured"
    return out


def fmt_uptime(s: float) -> str:
    s = int(s)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = [f"{d}d" if d else "", f"{h}h" if (h or d) else "", f"{m}m", f"{s}s"]
    return " ".join(p for p in parts if p)


# ───────────────────────── bot ─────────────────────────
OFF_MESSAGE = "🔴 The bot is currently turned off. Please try again later."


class GuardedTree(app_commands.CommandTree):
    """When the bot is switched off, only the owner can use commands."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if bot_enabled() or interaction.user.id == OWNER_ID:
            return True
        await interaction.response.send_message(OFF_MESSAGE, ephemeral=True)
        return False


class VPSBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = GuardedTree(self)

    async def setup_hook(self):
        app = web.Application()
        app.router.add_get("/ws", hub.handler)
        app.router.add_get("/", lambda r: web.Response(text="ok"))
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()
        if GUILD_ID:
            g = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=g)
            await self.tree.sync(guild=g)
        else:
            await self.tree.sync()

    async def on_ready(self):
        print(f"Logged in as {self.user} | nodes configured: {sum(1 for k in ALL_NODE_KEYS if node_token_for(k))}/22 (agents connect on /ws)")


bot = VPSBot()


class OwnedView(discord.ui.View):
    """Only the person who opened the menu can press its buttons."""

    def __init__(self, uid: int, timeout: float = 600):
        super().__init__(timeout=timeout)
        self.uid = uid

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not bot_enabled() and interaction.user.id != OWNER_ID:
            await interaction.response.send_message(OFF_MESSAGE, ephemeral=True)
            return False
        if interaction.user.id != self.uid:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return False
        return True


# ───────────────────────── /create flow ─────────────────────────
class CreateFlow:
    def __init__(self, admin_id, target, ram, cpu, disk, status):
        self.admin_id, self.target = admin_id, target
        self.ram, self.cpu, self.disk, self.status = ram, cpu, disk, status
        self.node: Optional[str] = None

    def embed(self, step: str) -> discord.Embed:
        node = f"**Node:** {node_label(self.node)}\n" if self.node else ""
        return discord.Embed(
            title="🚀 Create VPS",
            color=BLURPLE,
            description=(
                f"**User:** {self.target.mention} (`{self.target}`)\n"
                f"**RAM:** {self.ram}GB • **CPU:** {self.cpu} Core(s) • **Disk:** {self.disk}GB\n"
                f"{node}\n{step}"
            ),
        )


class CancelButton(discord.ui.Button):
    def __init__(self, row: int):
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary, row=row)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


class NodeSelect(discord.ui.Select):
    def __init__(self, flow: CreateFlow, keys, placeholder: str, row: int):
        opts = []
        for k in keys:
            info = flow.status.get(k)
            if info:
                b = info.get("backend", "?")
                desc = "Online • no VPS backend" if b == "none" else f"Online • {b} • {info.get('running', 0)} running"
            else:
                desc = f"Offline • {NODE_ERRORS.get(k, 'unknown')}"[:100]
            opts.append(
                discord.SelectOption(label=node_label(k), value=k, description=desc, emoji="🟢" if info else "🔴")
            )
        super().__init__(placeholder=placeholder, options=opts, row=row)
        self.flow = flow

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        if not self.flow.status.get(key):
            return await interaction.response.send_message("That node is offline. Pick another.", ephemeral=True)
        if self.flow.status[key].get("backend") == "none":
            return await interaction.response.send_message(
                "That node is connected but can't host VPS (no Docker or PRoot). Pick another.", ephemeral=True
            )
        self.flow.node = key
        await interaction.response.edit_message(embed=self.flow.embed("**Select an operating system:**"), view=OSView(self.flow))


class NodeView(OwnedView):
    def __init__(self, flow: CreateFlow):
        super().__init__(flow.admin_id, timeout=300)
        self.add_item(NodeSelect(flow, NODE_KEYS_LOCAL, "🖥️ Local Nodes (1–11)", 0))
        self.add_item(NodeSelect(flow, NODE_KEYS_HIGH, "⚡ High Local Nodes (1–11)", 1))
        self.add_item(CancelButton(2))


class OSSelect(discord.ui.Select):
    def __init__(self, flow: CreateFlow):
        opts = [discord.SelectOption(label=label, value=key, emoji="🐧") for key, label in OS_CHOICES.items()]
        super().__init__(placeholder="Select an OS", options=opts, row=0)
        self.flow = flow

    async def callback(self, interaction: discord.Interaction):
        f = self.flow
        os_key = self.values[0]
        await interaction.response.edit_message(
            embed=f.embed(f"⏳ Deploying **{OS_CHOICES[os_key]}** on **{node_label(f.node)}**… this can take a few minutes."),
            view=None,
        )
        vid = new_vps_id()
        try:
            await node_call(f.node, "POST", f"/vps/{vid}/create", {"os": os_key, "ram": f.ram, "cpu": f.cpu, "disk": f.disk}, timeout=780)
        except NodeError as e:
            return await interaction.edit_original_response(
                embed=discord.Embed(title="❌ Deploy failed", description=str(e), color=RED), view=None
            )

        creds = (fake_ip(), fake_priv(), "root", fake_pass())
        db.execute(
            "INSERT INTO vps VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (vid, f.target.id, f.node, f.ram, f.cpu, f.disk, os_key, time.time(), *creds),
        )
        db.commit()

        dm = discord.Embed(title="✅ Your VPS is ready", color=GREEN)
        dm.description = (
            f"**VPS ID:** `{vid}`\n**Node:** {node_label(f.node)}\n"
            f"**RAM:** {f.ram}GB • **CPU:** {f.cpu} Core(s) • **Disk:** {f.disk}GB\n"
            f"**OS:** {OS_CHOICES[os_key]}\n\n"
            f"**Username:** `{creds[2]}`\n**IPv4:** `{creds[0]}`\n**Private IPv4:** `{creds[1]}`\n**Password:** `{creds[3]}`\n\n"
            "Use `/manage` → **SSHX** for a live terminal."
        )
        dm.set_footer(text=f"{BRAND} • Cloud Services")
        try:
            await f.target.send(embed=dm)
            note = "📩 Details sent to the user's DMs."
        except discord.Forbidden:
            note = "⚠️ Couldn't DM the user (DMs closed). They can still use `/manage`."

        done = discord.Embed(title="✅ VPS created", color=GREEN, description=f"`{vid}` for {f.target.mention}\n{note}")
        await interaction.edit_original_response(embed=done, view=None)


class OSView(OwnedView):
    def __init__(self, flow: CreateFlow):
        super().__init__(flow.admin_id, timeout=300)
        self.add_item(OSSelect(flow))
        self.add_item(CancelButton(1))


@bot.tree.command(name="create", description="Create a VPS for a user (main admins only)")
@app_commands.describe(user="Who gets the VPS", ram="RAM in GB", cpu="CPU cores", disk="Disk in GB")
async def create(
    interaction: discord.Interaction,
    user: discord.User,
    ram: app_commands.Range[int, 1, 2048],
    cpu: app_commands.Range[int, 1, 128],
    disk: app_commands.Range[int, 1, 8192],
):
    if not can_create(interaction.user.id):
        return await interaction.response.send_message("⛔ Only the owner, main admins and admins can create VPS.", ephemeral=True)
    if user.bot:
        return await interaction.response.send_message("Bots can't own a VPS.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    flow = CreateFlow(interaction.user.id, user, ram, cpu, disk, await all_node_status())
    await interaction.followup.send(embed=flow.embed("**Select a node:** 🟢 online • 🔴 offline"), view=NodeView(flow), ephemeral=True)


# ───────────────────────── /manage ─────────────────────────
async def send_dm(interaction: discord.Interaction, embed: discord.Embed, ok: str):
    embed.set_footer(text=f"{BRAND} • Cloud Services")
    try:
        await interaction.user.send(embed=embed)
        await interaction.followup.send(ok, ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send("❌ I can't DM you. Enable DMs from server members and try again.", ephemeral=True)


class ConfirmReinstall(OwnedView):
    def __init__(self, uid: int, vid: str):
        super().__init__(uid, timeout=120)
        self.vid = vid

    @discord.ui.button(label="Yes, reinstall", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        v = get_vps(self.vid)
        await interaction.response.edit_message(content="⏳ Reinstalling… this can take a few minutes.", view=None)
        try:
            await node_call(v["node"], "POST", f"/vps/{v['id']}/reinstall", {"os": v["os"], "ram": v["ram"], "cpu": v["cpu"], "disk": v["disk"]}, timeout=780)
            await interaction.edit_original_response(content="✅ Reinstall complete. The VPS is running.")
        except NodeError as e:
            await interaction.edit_original_response(content=f"❌ {e}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled.", view=None)


class ManagePanel(OwnedView):
    def __init__(self, uid: int, vid: str):
        super().__init__(uid, timeout=840)
        self.vid = vid

    def vps(self):
        return get_vps(self.vid)

    async def embed(self) -> discord.Embed:
        v = self.vps()
        if not v:
            return discord.Embed(title="VPS not found", color=RED)
        stats, status = None, "NODE OFFLINE"
        try:
            stats = await node_call(v["node"], "GET", f"/vps/{v['id']}/stats", timeout=10)
            status = "RUNNING" if stats["running"] else "STOPPED"
        except NodeError:
            pass
        running = status == "RUNNING"
        uptime = fmt_uptime(stats["uptime"]) if running else "—"
        cpu = f"{stats['cpu']:.1f}%" if stats and running else "N/A"
        mem = f"{stats['mem_mb']:.0f} MB used" if stats and running else "N/A"
        disk = f"{stats['disk_mb'] / 1024:.2f} GB used" if stats else "Unknown"
        e = discord.Embed(
            title="💻 VPS Management",
            color=GREEN if running else (GREY if stats else RED),
            description=(
                f"Managing VPS\n`{v['id']}`\n\n"
                f"### ⇒▷ Resources\n"
                f"**Plan:** Custom\n**Status:** `{status}`\n**Node:** {node_label(v['node'])}\n"
                f"**RAM:** {v['ram']}GB\n**CPU:** {v['cpu']} Core(s)\n**Storage:** {v['disk']}GB\n"
                f"**OS:** {OS_CHOICES.get(v['os'], v['os'])}\n**Uptime:** {uptime}\n\n"
                f"### ⇒▷ Live Usage\n**CPU Usage:** {cpu}\n**Memory:** {mem}\n**Disk:** {disk}\n\n"
                f"### ⇒▷ Controls\nUse the buttons below to manage your VPS"
            ),
        )
        e.set_footer(text=f"{BRAND} • Cloud Services")
        return e

    async def _power(self, interaction: discord.Interaction, action: str):
        await interaction.response.defer()
        v = self.vps()
        try:
            await node_call(v["node"], "POST", f"/vps/{v['id']}/{action}", timeout=60)
        except NodeError as e:
            await interaction.followup.send(f"❌ {e}", ephemeral=True)
        await interaction.edit_original_response(embed=await self.embed(), view=self)

    # row 0
    @discord.ui.button(label="Reinstall", emoji="🔄", style=discord.ButtonStyle.danger, row=0)
    async def b_reinstall(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "⚠️ **Reinstall wipes everything on this VPS.** Continue?", view=ConfirmReinstall(self.uid, self.vid), ephemeral=True
        )

    @discord.ui.button(label="Start", emoji="▶️", style=discord.ButtonStyle.success, row=0)
    async def b_start(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._power(interaction, "start")

    @discord.ui.button(label="Stop", emoji="⏸️", style=discord.ButtonStyle.secondary, row=0)
    async def b_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._power(interaction, "stop")

    # row 1
    @discord.ui.button(label="SSH", emoji="🔑", style=discord.ButtonStyle.primary, row=1)
    async def b_ssh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        v = self.vps()
        e = discord.Embed(
            title="🔑 SSH Details",
            color=BLURPLE,
            description=(
                f"```ssh {v['fake_user']}@{v['fake_ip']}```**Port:** 22\n**Username:** `{v['fake_user']}`\n\n"
                "For a live terminal use the **SSHX** button in `/manage`."
            ),
        )
        await send_dm(interaction, e, "📩 SSH details sent to your DMs.")

    @discord.ui.button(label="SSHX", emoji="🔗", style=discord.ButtonStyle.success, row=1)
    async def b_sshx(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        v = self.vps()
        try:
            data = await node_call(v["node"], "POST", f"/vps/{v['id']}/sshx", timeout=60)
        except NodeError as e:
            return await interaction.followup.send(f"❌ {e}", ephemeral=True)
        link = discord.ui.View()
        link.add_item(discord.ui.Button(label="Open SSHX Terminal", emoji="🔗", url=data["url"]))
        await interaction.followup.send(
            "🔗 **New SSHX session created.** Tap to open it in a new terminal.\n"
            "-# Every press makes a fresh link; the previous one is closed.",
            view=link,
            ephemeral=True,
        )

    # row 2
    @discord.ui.button(label="Private IP", emoji="🌐", style=discord.ButtonStyle.primary, row=2)
    async def b_priv(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        v = self.vps()
        await send_dm(interaction, discord.Embed(title="🌐 Private IPv4", color=BLURPLE, description=f"`{v['fake_priv']}`"), "📩 Sent to your DMs.")

    @discord.ui.button(label="Password", emoji="🔑", style=discord.ButtonStyle.secondary, row=2)
    async def b_pass(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        v = self.vps()
        e = discord.Embed(title="🔑 Password", color=BLURPLE, description=f"**Username:** `{v['fake_user']}`\n**Password:** `{v['fake_pass']}`")
        await send_dm(interaction, e, "📩 Sent to your DMs.")

    # row 3
    @discord.ui.button(label="Network & Ports", emoji="🔌", style=discord.ButtonStyle.secondary, row=3)
    async def b_net(self, interaction: discord.Interaction, button: discord.ui.Button):
        v = self.vps()
        e = discord.Embed(
            title="🔌 Network & Ports",
            color=BLURPLE,
            description=f"**Node:** {node_label(v['node'])}\n**SSH:** port 22 (use the SSHX button for a live terminal)\n**IPv4 / Private IP:** sent to your DMs via the buttons.",
        )
        await interaction.response.send_message(embed=e, ephemeral=True)

    @discord.ui.button(label="New IPv4", emoji="🌐", style=discord.ButtonStyle.primary, row=3)
    async def b_newip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        ip = fake_ip()
        db.execute("UPDATE vps SET fake_ip=? WHERE id=?", (ip, self.vid))
        db.commit()
        await send_dm(interaction, discord.Embed(title="🌐 New IPv4", color=BLURPLE, description=f"`{ip}`"), "📩 New IPv4 sent to your DMs.")


class PickView(OwnedView):
    def __init__(self, uid: int, rows):
        super().__init__(uid, timeout=300)
        opts = [
            discord.SelectOption(
                label=r["id"][:100],
                value=r["id"],
                description=f"{node_label(r['node'])} • {r['ram']}GB / {r['cpu']} cores / {r['disk']}GB"[:100],
                emoji="💻",
            )
            for r in rows[:25]
        ]
        sel = discord.ui.Select(placeholder="Select the VPS you want to manage", options=opts)

        async def picked(interaction: discord.Interaction):
            await interaction.response.defer()
            panel = ManagePanel(uid, sel.values[0])
            await interaction.edit_original_response(content=None, embed=await panel.embed(), view=panel)

        sel.callback = picked
        self.add_item(sel)


@bot.tree.command(name="manage", description="Manage your VPS")
@app_commands.describe(user="(Staff only) manage this user's VPS")
async def manage(interaction: discord.Interaction, user: Optional[discord.User] = None):
    target = user or interaction.user
    if target.id != interaction.user.id and not is_staff(interaction.user.id):
        return await interaction.response.send_message("⛔ You can only manage your own VPS.", ephemeral=True)
    rows = db.execute("SELECT * FROM vps WHERE owner_id=? ORDER BY created_at", (target.id,)).fetchall()
    if not rows:
        who = "You don't" if target.id == interaction.user.id else f"{target.mention} doesn't"
        return await interaction.response.send_message(f"{who} have any VPS.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if len(rows) == 1:
        panel = ManagePanel(interaction.user.id, rows[0]["id"])
        return await interaction.followup.send(embed=await panel.embed(), view=panel, ephemeral=True)
    await interaction.followup.send(
        content=f"**{len(rows)} VPS found.** Choose one:", view=PickView(interaction.user.id, rows), ephemeral=True
    )


# ───────────────────────── /add ─────────────────────────
add_group = app_commands.Group(name="add", description="Add staff members")


@add_group.command(name="main-admin", description="Make someone a main admin (owner only)")
@app_commands.describe(user="The person to promote")
async def add_main_admin(interaction: discord.Interaction, user: discord.User):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("⛔ Only the bot owner can add main admins.", ephemeral=True)
    if user.id == OWNER_ID or user.bot:
        return await interaction.response.send_message("That user can't be made a main admin.", ephemeral=True)
    db.execute("INSERT INTO staff VALUES(?, 'main') ON CONFLICT(user_id) DO UPDATE SET role='main'", (user.id,))
    db.commit()
    await interaction.response.send_message(f"✅ {user.mention} is now a **Main Admin** (can create VPS and add admins).")


@add_group.command(name="admin", description="Make someone an admin (main admins and owner)")
@app_commands.describe(user="The person to promote")
async def add_admin(interaction: discord.Interaction, user: discord.User):
    if not can_add_admin(interaction.user.id):
        return await interaction.response.send_message("⛔ Only the owner and main admins can add admins.", ephemeral=True)
    if user.bot or role_of(user.id) in ("owner", "main"):
        return await interaction.response.send_message("That user already has a higher role.", ephemeral=True)
    db.execute("INSERT INTO staff VALUES(?, 'admin') ON CONFLICT(user_id) DO UPDATE SET role='admin'", (user.id,))
    db.commit()
    await interaction.response.send_message(f"✅ {user.mention} is now an **Admin** (can manage VPS).")


bot.tree.add_command(add_group)


# ───────────────────────── /bot on|off ─────────────────────────
@bot.tree.command(name="bot", description="Turn the bot on or off (owner only)")
@app_commands.describe(state="on = everyone can use the bot, off = only the owner can")
@app_commands.choices(state=[app_commands.Choice(name="on", value="on"), app_commands.Choice(name="off", value="off")])
async def bot_switch(interaction: discord.Interaction, state: app_commands.Choice[str]):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("⛔ Only the bot owner can do this.", ephemeral=True)
    on = state.value == "on"
    set_bot_enabled(on)
    await interaction.response.send_message(
        "🟢 Bot is now **ON**. Everyone can use it again."
        if on
        else "🔴 Bot is now **OFF**. Only you can use commands. Running VPS are not affected."
    )


# ───────────────────────── /node-add ─────────────────────────
NODE_CHOICES = [app_commands.Choice(name=node_label(k), value=k) for k in ALL_NODE_KEYS]


def bot_ws_url():
    dom = (os.getenv("PUBLIC_URL") or os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    dom = re.sub(r"^(https?|wss?)://", "", dom).rstrip("/")
    return f"wss://{dom}/ws" if dom else None


@bot.tree.command(name="node-add", description="Get the one-line install command for a node (owner / main admin)")
@app_commands.describe(node="Which node slot this VPS will be")
@app_commands.choices(node=NODE_CHOICES)
async def node_add(interaction: discord.Interaction, node: app_commands.Choice[str]):
    if not can_add_admin(interaction.user.id):
        return await interaction.response.send_message("⛔ Only the owner and main admins can add nodes.", ephemeral=True)
    key = node.value
    token = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    db.execute(
        "INSERT INTO node_tokens VALUES(?, ?) ON CONFLICT(node_key) DO UPDATE SET token=excluded.token", (key, token)
    )
    db.commit()
    old = hub.conns.get(key)  # a new token replaces the old one, so drop any agent using it
    if old is not None and not old.closed:
        await old.close()
    url = bot_ws_url()
    repo = os.getenv("REPO_URL", "https://github.com/vpsbot823-svg/vps-bot-v1.git")
    folder = repo.rstrip("/").removesuffix(".git").split("/")[-1]
    cmd = (
        f"git clone {repo} && cd {folder}/agent && "
        f"BOT_URL={url or 'wss://YOUR-BOT-DOMAIN/ws'} NODE_KEY={key} NODE_TOKEN={token} bash install.sh"
    )
    msg = (
        f"**{node_label(key)}**: run this on the VPS as root:\n```bash\n{cmd}\n```\n"
        "Keep it private, the token is this node's password. Running `/node-add` again for the same node "
        "makes a new token and disconnects the old one."
    )
    if not url:
        msg += (
            "\n\n⚠️ I don't know this bot's public address yet. Generate a domain for the bot service on Railway "
            "(or set the `PUBLIC_URL` variable), then run `/node-add` again."
        )
    await interaction.response.send_message(msg, ephemeral=True)


# ───────────────────────── /help ─────────────────────────
@bot.tree.command(name="help", description="Show all commands and how to use them")
async def help_cmd(interaction: discord.Interaction):
    role = role_of(interaction.user.id)
    e = discord.Embed(title="📖 Help", color=BLURPLE)
    e.add_field(
        name="/manage",
        value="Open your VPS panel. If you own more than one VPS you'll pick which one first.\n"
        "**Start / Stop / Reinstall**, **SSHX** (live terminal in a new tab), **SSH / Password / IPs** (sent to your DMs).",
        inline=False,
    )
    e.add_field(name="/help", value="Show this message.", inline=False)
    if role in ("owner", "main", "admin"):
        e.add_field(
            name="/create `user` `ram` `cpu` `disk`",
            value="Create a VPS. Then pick a **node** (Local 1–11 or High Local 1–11) and an **OS**. The user gets their details by DM.",
            inline=False,
        )
    if role in ("owner", "main"):
        e.add_field(name="/add admin `user`", value="Give someone the Admin role.", inline=False)
        e.add_field(name="/node-add `node`", value="Get the one-line install command to connect a VPS as that node.", inline=False)
    if role == "owner":
        e.add_field(name="/add main-admin `user`", value="Give someone the Main Admin role.", inline=False)
        e.add_field(name="/bot `on|off`", value="Turn the bot on or off for everyone except you.", inline=False)
    if role in ("owner", "main", "admin"):
        e.add_field(name="/manage `user`", value="Staff can open any user's VPS panel.", inline=False)
    e.set_footer(text=f"Your role: {role} • {BRAND}")
    await interaction.response.send_message(embed=e, ephemeral=True)


if __name__ == "__main__":
    bot.run(TOKEN)
