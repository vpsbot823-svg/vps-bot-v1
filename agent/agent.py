"""
Node agent (reverse-connect) - runs on ANY Linux machine.

It dials OUT to the bot over a WebSocket, so the machine needs no public port.
The agent ALWAYS connects (as long as the node token is right). It then picks
the best way to host customer VPS on this machine:

  1. docker  -> real containers with real RAM / CPU / disk limits
  2. proot   -> works without Docker (limits are NOT enforced, needs ptrace)
  3. none    -> still connected, but cannot host VPS (the bot will say so)

Env:
  BOT_URL     wss://your-bot-domain.up.railway.app/ws
  NODE_KEY    L1..L11 or H1..H11
  NODE_TOKEN  the same token you put in the bot's NODES_JSON for this key
  DATA_DIR    optional, default ~/.vps-agent
"""
import asyncio
import datetime
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import aiohttp

try:
    import psutil
except ImportError:  # optional, only used for PRoot stats
    psutil = None

BOT_URL = os.environ["BOT_URL"]
NODE_KEY = os.environ["NODE_KEY"]
NODE_TOKEN = os.environ["NODE_TOKEN"]

DATA = Path(os.getenv("DATA_DIR", str(Path.home() / ".vps-agent")))
VPS_DIR, CACHE, BIN = DATA / "vps", DATA / "cache", DATA / "bin"
for _p in (VPS_DIR, CACHE, BIN):
    _p.mkdir(parents=True, exist_ok=True)

ARCH = "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"
SSHX_ARCH = "aarch64" if ARCH == "arm64" else "x86_64"
SSHX_URL = f"https://s3.amazonaws.com/sshx/sshx-{SSHX_ARCH}-unknown-linux-musl.tar.gz"
SSHX_BIN = BIN / "sshx"

OS_LIST = {
    "ubuntu-20.04": ("ubuntu", "focal"),
    "ubuntu-22.04": ("ubuntu", "jammy"),
    "ubuntu-24.04": ("ubuntu", "noble"),
    "debian-12": ("debian", "bookworm"),
}
DOCKER_IMAGES = {
    "ubuntu-20.04": "ubuntu:20.04",
    "ubuntu-22.04": "ubuntu:22.04",
    "ubuntu-24.04": "ubuntu:24.04",
    "debian-12": "debian:12",
}
ID_RE = re.compile(r"vps-[0-9]+-[0-9]+")
URL_RE = re.compile(r"https://sshx\.io/s/[^\s\x1b]+")
NO_BACKEND = "This node is connected but cannot host VPS (it needs Docker, or PRoot with ptrace allowed)."


def rootfs_url(os_key: str) -> str:
    distro, code = OS_LIST[os_key]
    if distro == "ubuntu":
        return f"https://partner-images.canonical.com/core/{code}/current/ubuntu-{code}-core-cloudimg-{ARCH}-root.tar.gz"
    branch = "dist-arm64v8" if ARCH == "arm64" else "dist-amd64"
    return f"https://raw.githubusercontent.com/debuerreotype/docker-debian-artifacts/{branch}/{code}/rootfs.tar.xz"


class HTTPErr(Exception):
    def __init__(self, status, detail):
        self.status, self.detail = status, detail


def sh(cmd, timeout=600):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return 127, f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def to_mb(text: str) -> float:
    m = re.match(r"\s*([\d.]+)\s*([KMGT]?i?B)", text)
    if not m:
        return 0.0
    n, unit = float(m.group(1)), m.group(2).upper()
    return n * {"B": 1 / 1048576, "KB": 1 / 1024, "KIB": 1 / 1024, "MB": 1, "MIB": 1,
                "GB": 1024, "GIB": 1024, "TB": 1048576, "TIB": 1048576}.get(unit, 0)


SSHX_INSTALL = f"command -v sshx >/dev/null || (curl -sSf {SSHX_URL} | tar -xz -C /usr/local/bin)"


# ───────────────────────── Docker backend ─────────────────────────
class DockerBackend:
    kind = "docker"

    def exists(self, n):
        return sh(["docker", "inspect", n])[0] == 0

    def running(self, n):
        rc, out = sh(["docker", "inspect", "-f", "{{.State.Running}}", n])
        return rc == 0 and out.strip() == "true"

    def count_running(self):
        rc, out = sh(["docker", "ps", "-q"])
        return len(out.split()) if rc == 0 else 0

    def create(self, n, os_key, ram, cpu, disk):
        args = ["docker", "run", "-d", "--name", n, "--hostname", n, "--restart", "unless-stopped",
                "--memory", f"{ram}g", "--cpus", str(min(cpu, os.cpu_count() or 1)),
                "--storage-opt", f"size={disk}g", DOCKER_IMAGES[os_key], "sleep", "infinity"]
        rc, out = sh(args, timeout=900)
        if rc != 0 and "storage-opt" in out:  # this host has no disk quota support
            i = args.index("--storage-opt")
            del args[i:i + 2]
            rc, out = sh(args, timeout=900)
        if rc != 0:
            raise HTTPErr(500, "docker run failed: " + out.strip()[-300:])
        sh(["docker", "exec", n, "bash", "-lc",
            "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
            "curl ca-certificates sudo nano procps >/dev/null 2>&1"], timeout=600)

    def start(self, n):
        sh(["docker", "start", n])

    def stop(self, n):
        sh(["docker", "stop", "-t", "5", n])

    def reinstall(self, n, os_key, ram, cpu, disk):
        sh(["docker", "rm", "-f", n])
        self.create(n, os_key, ram, cpu, disk)

    def stats(self, n):
        up = self.running(n)
        cpu = mem = uptime = disk = 0.0
        if up:
            rc, out = sh(["docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}", n])
            if rc == 0 and "|" in out:
                c, m = out.strip().split("|", 1)
                try:
                    cpu = float(c.strip().strip("%") or 0)
                except ValueError:
                    pass
                mem = to_mb(m.split("/")[0])
            rc, out = sh(["docker", "inspect", "-f", "{{.State.StartedAt}}", n])
            try:
                t = datetime.datetime.fromisoformat(out.strip()[:19]).replace(tzinfo=datetime.timezone.utc)
                uptime = time.time() - t.timestamp()
            except ValueError:
                pass
            rc, out = sh(["docker", "exec", n, "du", "-sxm", "/"], timeout=30)
            if rc == 0 and out.split():
                try:
                    disk = float(out.split()[0])
                except ValueError:
                    pass
        return {"running": up, "uptime": uptime, "cpu": cpu, "mem_mb": mem, "disk_mb": disk}

    def sshx_prepare(self, n):
        sh(["docker", "exec", n, "bash", "-lc", SSHX_INSTALL], timeout=180)

    def sshx_kill(self, n):
        sh(["docker", "exec", n, "pkill", "-x", "sshx"])

    def sshx_argv(self, n):
        return ["docker", "exec", n, "sshx"]


# ───────────────────────── PRoot backend ─────────────────────────
class ProotBackend:
    kind = "proot"

    def __init__(self):
        self.procs = {}

    def d(self, n):
        return VPS_DIR / n

    def exists(self, n):
        return (self.d(n) / "enter.sh").exists()

    def running(self, n):
        p = self.procs.get(n)
        return bool(p and p["main"].poll() is None)

    def count_running(self):
        return sum(1 for n in list(self.procs) if self.running(n))

    def _install(self, n, os_key):
        url = rootfs_url(os_key)
        root = self.d(n) / "rootfs"
        shutil.rmtree(root, ignore_errors=True)
        root.mkdir(parents=True)
        tarball = CACHE / f"{os_key}-{ARCH}{''.join(Path(url).suffixes[-2:])}"
        if not tarball.exists():
            part = Path(str(tarball) + ".part")
            urllib.request.urlretrieve(url, part)
            part.rename(tarball)
        rc, out = sh(["tar", "-xf", str(tarball), "-C", str(root), "--exclude=./dev/*", "--exclude=dev/*"])
        if rc != 0:
            raise HTTPErr(500, "extract failed: " + out.strip()[-200:])
        resolv = root / "etc" / "resolv.conf"
        resolv.parent.mkdir(parents=True, exist_ok=True)
        resolv.unlink(missing_ok=True)
        resolv.write_text("nameserver 1.1.1.1\nnameserver 8.8.8.8\n")
        (root / "etc" / "hostname").write_text(n + "\n")
        enter = self.d(n) / "enter.sh"
        enter.write_text(
            f"""#!/bin/bash
if [ $# -eq 0 ]; then set -- /bin/bash -l; fi
exec proot -r {root} -0 -w /root -b /dev -b /proc -b /sys --kill-on-exit \\
  /usr/bin/env -i HOME=/root TERM=xterm-256color LANG=C.UTF-8 \\
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "$@"
"""
        )
        enter.chmod(0o755)

    def create(self, n, os_key, ram, cpu, disk):
        self.d(n).mkdir(parents=True)
        try:
            self._install(n, os_key)
            self.start(n)
        except Exception:
            shutil.rmtree(self.d(n), ignore_errors=True)
            raise

    def start(self, n):
        if self.running(n):
            return
        main = subprocess.Popen([str(self.d(n) / "enter.sh"), "/bin/sleep", "infinity"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        time.sleep(1.5)
        if main.poll() is not None:
            raise HTTPErr(500, "VPS failed to start (PRoot refused to run here).")
        self.procs[n] = {"main": main, "started": time.time()}

    def stop(self, n):
        p = self.procs.pop(n, None)
        if p:
            kill_group(p["main"])

    def reinstall(self, n, os_key, ram, cpu, disk):
        self.stop(n)
        self._install(n, os_key)
        self.start(n)

    def stats(self, n):
        up = self.running(n)
        cpu = mem = uptime = disk = 0.0
        if up:
            uptime = time.time() - self.procs[n]["started"]
            if psutil:
                try:
                    root = psutil.Process(self.procs[n]["main"].pid)
                    plist = [root] + root.children(recursive=True)
                    for x in plist:
                        x.cpu_percent(None)
                    time.sleep(0.3)
                    cpu = sum(x.cpu_percent(None) for x in plist) / (psutil.cpu_count() or 1)
                    mem = sum(x.memory_info().rss for x in plist) / 1048576
                except psutil.Error:
                    pass
        rc, out = sh(["du", "-sxm", str(self.d(n) / "rootfs")], timeout=30)
        if rc == 0 and out.split():
            try:
                disk = float(out.split()[0])
            except ValueError:
                pass
        return {"running": up, "uptime": uptime, "cpu": cpu, "mem_mb": mem, "disk_mb": disk}

    def sshx_prepare(self, n):
        if SSHX_BIN.exists():
            return
        tgz = BIN / "sshx.tgz"
        urllib.request.urlretrieve(SSHX_URL, tgz)
        sh(["tar", "-xzf", str(tgz), "-C", str(BIN)])
        tgz.unlink(missing_ok=True)
        SSHX_BIN.chmod(0o755)

    def sshx_kill(self, n):
        pass

    def sshx_argv(self, n):
        return [str(SSHX_BIN), "--shell", str(self.d(n) / "enter.sh")]


def kill_group(proc):
    """Stop a subprocess.Popen started with start_new_session=True, and everything under it."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ───────────────────────── backend detection ─────────────────────────
def detect():
    if sh(["docker", "info"], timeout=30)[0] == 0:
        return DockerBackend()
    if shutil.which("proot") is None and hasattr(os, "geteuid") and os.geteuid() == 0 and shutil.which("apt-get"):
        sh(["apt-get", "update", "-qq"], timeout=300)
        sh(["apt-get", "install", "-y", "-qq", "proot", "tar", "curl", "xz-utils"], timeout=600)
    if shutil.which("proot") and sh(["proot", "-0", "/bin/true"], timeout=30)[0] == 0:
        return ProotBackend()
    return None


backend = None
SSHX_PROCS = {}


def health():
    return {"ok": True, "backend": backend.kind if backend else "none",
            "running": backend.count_running() if backend else 0}


async def drain(proc):
    while await proc.stdout.readline():
        pass


async def kill_sshx(name):
    p = SSHX_PROCS.pop(name, None)
    if p and p.returncode is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    await asyncio.to_thread(backend.sshx_kill, name)


async def handle(method, path, body):
    if path == "/health":
        return await asyncio.to_thread(health)
    parts = path.strip("/").split("/")
    if len(parts) != 3 or parts[0] != "vps":
        raise HTTPErr(404, "Not Found")
    if backend is None:
        raise HTTPErr(501, NO_BACKEND)
    name, action = parts[1], parts[2]
    if not ID_RE.fullmatch(name):
        raise HTTPErr(400, "Bad VPS id")
    B = backend
    lim = (body.get("ram", 2), body.get("cpu", 1), body.get("disk", 10))

    if action == "create":
        if await asyncio.to_thread(B.exists, name):
            raise HTTPErr(409, "VPS already exists")
        if body.get("os") not in OS_LIST:
            raise HTTPErr(400, "Unsupported OS")
        try:
            await asyncio.to_thread(B.create, name, body["os"], *lim)
        except HTTPErr:
            raise
        except Exception as e:
            raise HTTPErr(500, f"Install failed: {type(e).__name__}: {e}")
        return {"ok": True}

    if not await asyncio.to_thread(B.exists, name):
        raise HTTPErr(404, "VPS not found on this node")

    if action == "start":
        await asyncio.to_thread(B.start, name)
        return {"ok": True}
    if action == "stop":
        await kill_sshx(name)
        await asyncio.to_thread(B.stop, name)
        return {"ok": True}
    if action == "reinstall":
        if body.get("os") not in OS_LIST:
            raise HTTPErr(400, "Unsupported OS")
        await kill_sshx(name)
        try:
            await asyncio.to_thread(B.reinstall, name, body["os"], *lim)
        except HTTPErr:
            raise
        except Exception as e:
            raise HTTPErr(500, f"Reinstall failed: {type(e).__name__}: {e}")
        return {"ok": True}
    if action == "stats":
        return await asyncio.to_thread(B.stats, name)
    if action == "sshx":
        if not await asyncio.to_thread(B.running, name):
            raise HTTPErr(409, "VPS is stopped. Press Start first.")
        await kill_sshx(name)  # always a brand-new session / link
        try:
            await asyncio.to_thread(B.sshx_prepare, name)
        except Exception as e:
            raise HTTPErr(500, f"Could not install sshx: {type(e).__name__}")
        try:
            proc = await asyncio.create_subprocess_exec(
                *B.sshx_argv(name), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        except FileNotFoundError:
            raise HTTPErr(500, "sshx is not installed on this node")
        SSHX_PROCS[name] = proc
        url = None

        async def read():
            nonlocal url
            while True:
                line = await proc.stdout.readline()
                if not line:
                    return
                m = URL_RE.search(line.decode(errors="ignore"))
                if m:
                    url = m.group(0)
                    return

        try:
            await asyncio.wait_for(read(), timeout=40)
        except asyncio.TimeoutError:
            pass
        if not url:
            await kill_sshx(name)
            raise HTTPErr(502, "Could not get an SSHX link")
        asyncio.create_task(drain(proc))
        return {"url": url}
    raise HTTPErr(404, "Not Found")


# ───────────────────────── connection to the bot ─────────────────────────
async def serve_once():
    global backend
    backend = await asyncio.to_thread(detect)
    print("VPS backend on this machine:", backend.kind if backend else "none")
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(BOT_URL, heartbeat=20, max_msg_size=8 * 1024 * 1024) as ws:
            await ws.send_json({"node": NODE_KEY, "token": NODE_TOKEN, "info": await asyncio.to_thread(health)})
            first = await ws.receive_json()
            if first.get("type") != "ok":
                print("Bot refused us:", first.get("detail"))
                await asyncio.sleep(30)
                return
            print(f"Connected to bot as node {NODE_KEY}")

            async def work(msg):
                try:
                    data = await handle(msg["method"], msg["path"], msg.get("body") or {})
                    out = {"type": "response", "id": msg["id"], "status": 200, "data": data}
                except HTTPErr as e:
                    out = {"type": "response", "id": msg["id"], "status": e.status, "data": {"detail": e.detail}}
                except Exception as e:
                    out = {"type": "response", "id": msg["id"], "status": 500,
                           "data": {"detail": f"{type(e).__name__}: {e}"}}
                await ws.send_json(out)

            async def beat():
                while True:
                    await asyncio.sleep(25)
                    try:
                        await ws.send_json({"type": "hello", "info": await asyncio.to_thread(health)})
                    except Exception:
                        return

            hb = asyncio.create_task(beat())
            try:
                async for m in ws:
                    if m.type == aiohttp.WSMsgType.TEXT:
                        msg = json.loads(m.data)
                        if msg.get("type") == "request":
                            asyncio.create_task(work(msg))
            finally:
                hb.cancel()


async def main():
    while True:
        try:
            await serve_once()
        except Exception as e:
            print("Connection lost:", type(e).__name__, e)
        await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
