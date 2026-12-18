"""
Node agent. Run one per node (a Railway service, or any Linux box).
Each "VPS" is a PRoot rootfs (no Docker needed, works inside Railway containers).
The Discord bot talks to this over HTTP using the shared NODE_TOKEN.
"""
import asyncio
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import psutil
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

TOKEN = os.environ["NODE_TOKEN"]
DATA = Path(os.getenv("DATA_DIR", "/data"))
VPS_DIR, CACHE = DATA / "vps", DATA / "cache"
VPS_DIR.mkdir(parents=True, exist_ok=True)
CACHE.mkdir(parents=True, exist_ok=True)

ROOTFS = {
    "ubuntu-20.04": "https://partner-images.canonical.com/core/focal/current/ubuntu-focal-core-cloudimg-amd64-root.tar.gz",
    "ubuntu-22.04": "https://partner-images.canonical.com/core/jammy/current/ubuntu-jammy-core-cloudimg-amd64-root.tar.gz",
    "ubuntu-24.04": "https://partner-images.canonical.com/core/noble/current/ubuntu-noble-core-cloudimg-amd64-root.tar.gz",
    "debian-12": "https://raw.githubusercontent.com/debuerreotype/docker-debian-artifacts/dist-amd64/bookworm/rootfs.tar.xz",
}
URL_RE = re.compile(r"https://sshx\.io/s/[^\s\x1b]+")


def auth(x_token: str = Header(default="")):
    if not secrets.compare_digest(x_token, TOKEN):
        raise HTTPException(401, "Bad node token")


app = FastAPI(dependencies=[Depends(auth)])
procs: dict[str, dict] = {}  # vid -> {"main": Popen, "sshx": Popen|None, "started": float}


class CreateBody(BaseModel):
    os: str
    ram: int
    cpu: int
    disk: int


class OSBody(BaseModel):
    os: str


def vdir(vid: str) -> Path:
    if not re.fullmatch(r"vps-[0-9]+-[0-9]+", vid):
        raise HTTPException(400, "Bad VPS id")
    return VPS_DIR / vid


def must_exist(vid: str) -> Path:
    d = vdir(vid)
    if not (d / "enter.sh").exists():
        raise HTTPException(404, "VPS not found on this node")
    return d


def is_running(vid: str) -> bool:
    p = procs.get(vid)
    return bool(p and p["main"].poll() is None)


def kill(proc):
    if proc and proc.poll() is None:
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


def install(vid: str, os_key: str):
    """Blocking: download (cached) + extract the rootfs and write the enter script."""
    url = ROOTFS[os_key]
    d = vdir(vid)
    root = d / "rootfs"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)

    tarball = CACHE / (os_key + "".join(Path(url).suffixes[-2:]))
    if not tarball.exists():
        part = Path(str(tarball) + ".part")
        urllib.request.urlretrieve(url, part)
        part.rename(tarball)
    subprocess.run(
        ["tar", "-xf", str(tarball), "-C", str(root), "--exclude=./dev/*", "--exclude=dev/*"],
        check=True,
    )

    resolv = root / "etc" / "resolv.conf"
    resolv.parent.mkdir(parents=True, exist_ok=True)
    resolv.unlink(missing_ok=True)
    resolv.write_text("nameserver 1.1.1.1\nnameserver 8.8.8.8\n")
    (root / "etc" / "hostname").write_text(vid + "\n")

    enter = d / "enter.sh"
    enter.write_text(
        f"""#!/bin/bash
if [ $# -eq 0 ]; then set -- /bin/bash -l; fi
exec proot -r {root} -0 -w /root -b /dev -b /proc -b /sys --kill-on-exit \\
  /usr/bin/env -i HOME=/root TERM=xterm-256color LANG=C.UTF-8 \\
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "$@"
"""
    )
    enter.chmod(0o755)


async def start_vps(vid: str):
    d = must_exist(vid)
    if is_running(vid):
        return
    main = subprocess.Popen(
        [str(d / "enter.sh"), "/bin/sleep", "infinity"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    await asyncio.sleep(1.5)
    if main.poll() is not None:
        raise HTTPException(500, "VPS failed to start (is proot installed on this node?)")
    procs[vid] = {"main": main, "sshx": None, "started": time.time()}


async def stop_vps(vid: str):
    p = procs.pop(vid, None)
    if p:
        await asyncio.to_thread(kill, p["sshx"])
        await asyncio.to_thread(kill, p["main"])


@app.get("/health")
def health():
    return {
        "ok": True,
        "vps": sum(1 for x in VPS_DIR.iterdir() if x.is_dir()),
        "running": sum(1 for v in list(procs) if is_running(v)),
    }


@app.post("/vps/{vid}/create")
async def create(vid: str, body: CreateBody):
    d = vdir(vid)
    if d.exists():
        raise HTTPException(409, "VPS already exists")
    if body.os not in ROOTFS:
        raise HTTPException(400, "Unsupported OS")
    d.mkdir(parents=True)
    try:
        await asyncio.to_thread(install, vid, body.os)
        await start_vps(vid)
    except HTTPException:
        raise
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(500, f"Install failed: {e}")
    return {"ok": True}


@app.post("/vps/{vid}/start")
async def start(vid: str):
    await start_vps(vid)
    return {"ok": True}


@app.post("/vps/{vid}/stop")
async def stop(vid: str):
    must_exist(vid)
    await stop_vps(vid)
    return {"ok": True}


@app.post("/vps/{vid}/reinstall")
async def reinstall(vid: str, body: OSBody):
    must_exist(vid)
    if body.os not in ROOTFS:
        raise HTTPException(400, "Unsupported OS")
    await stop_vps(vid)
    try:
        await asyncio.to_thread(install, vid, body.os)
    except Exception as e:
        raise HTTPException(500, f"Reinstall failed: {e}")
    await start_vps(vid)
    return {"ok": True}


def read_url(proc, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        line = proc.stdout.readline()
        if not line:
            return None
        m = URL_RE.search(line)
        if m:
            return m.group(0)
    return None


@app.post("/vps/{vid}/sshx")
async def sshx(vid: str):
    d = must_exist(vid)
    if not is_running(vid):
        raise HTTPException(409, "VPS is stopped. Press Start first.")
    p = procs[vid]
    await asyncio.to_thread(kill, p["sshx"])  # always a brand-new session/link
    try:
        proc = subprocess.Popen(
            ["sshx", "--shell", str(d / "enter.sh")],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise HTTPException(500, "sshx is not installed on this node")
    p["sshx"] = proc
    url = await asyncio.to_thread(read_url, proc)
    if not url:
        await asyncio.to_thread(kill, proc)
        raise HTTPException(502, "Could not get an SSHX link")
    # keep draining output so sshx never blocks on a full pipe
    threading.Thread(target=lambda: [None for _ in proc.stdout], daemon=True).start()
    return {"url": url}


def collect_stats(vid: str):
    d = must_exist(vid)
    running = is_running(vid)
    cpu = mem = 0.0
    if running:
        try:
            root = psutil.Process(procs[vid]["main"].pid)
            plist = [root] + root.children(recursive=True)
            for x in plist:
                x.cpu_percent(None)
            time.sleep(0.3)
            cpu = sum(x.cpu_percent(None) for x in plist) / (psutil.cpu_count() or 1)
            mem = sum(x.memory_info().rss for x in plist) / 1048576
        except psutil.Error:
            pass
    try:
        out = subprocess.run(["du", "-sb", str(d / "rootfs")], capture_output=True, text=True, timeout=20).stdout.split()[0]
        disk = int(out) / 1048576
    except Exception:
        disk = 0.0
    return {
        "running": running,
        "uptime": time.time() - procs[vid]["started"] if running else 0,
        "cpu": cpu,
        "mem_mb": mem,
        "disk_mb": disk,
    }


@app.get("/vps/{vid}/stats")
async def stats(vid: str):
    return await asyncio.to_thread(collect_stats, vid)
