"""Web → APK: turns a URL into a signed Android WebView APK.

POST /api/build queues a job; a single worker builds one job at a time:
copy android-template, write the URL into assets/config.json, run Gradle,
zipalign and sign with the server keystore. State lives in memory and in
/tmp/web2apk; finished builds are deleted after KEEP_SECONDS.
"""

import asyncio
import collections
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from siteinfo import fetch_site_info, render_icon

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "android-template"
WEB = ROOT / "web"
WORK = Path("/tmp/web2apk")
KEYSTORE = Path("/release/web2apk.keystore")
KEYSTORE_PASS = Path("/release/keystore.password")
BUILD_TOOLS = Path(os.environ["ANDROID_HOME"], "build-tools", "36.1.0")

KEEP_SECONDS = 15 * 60  # a finished build (and its APK) is deleted after this
MAX_QUEUED = 10
GRADLE_TIMEOUT = 10 * 60
# Tasks in one template build, counted by the warm-up build in the Dockerfile.
# Moves the progress bar from 40% to 80% while Gradle runs.
_tasks_file = ROOT / "gradle-tasks"
GRADLE_TASKS = max(1, int(_tasks_file.read_text())) if _tasks_file.exists() else 40


@dataclass
class Job:
    id: str
    url: str
    name: str
    app_id: str
    status: str = "queued"  # queued → preparing → building → signing → done | error
    progress: int = 0
    error: str | None = None
    finished: float | None = None


jobs: dict[str, Job] = {}  # insertion order = queue order
queue: asyncio.Queue[Job] = asyncio.Queue()


def parse_url(raw: str) -> tuple[str, str]:
    """Return (url, host); a missing scheme means https. Raises ValueError."""
    url = raw.strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        url = "https://" + url
    if len(url) > 2000 or re.search(r"\s", url):
        raise ValueError(url)
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError(url)
    parts.port  # a non-numeric port ("javascript:alert(1)" → https://javascript:alert(1)) raises ValueError
    return url, parts.hostname


def app_name(host: str) -> str:
    """example.com → Example, www.shop.example.com → Shop."""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        host = host.encode("ascii").decode("idna")  # xn--... → readable
    except UnicodeError:
        pass
    labels = host.split(".")
    if len(labels) > 2 and labels[0] in ("www", "m"):
        labels = labels[1:]
    name = re.sub(r"[^\w .-]", "", labels[0])[:30] or "App"
    return name[0].upper() + name[1:]


def app_id(url: str) -> str:
    """Same URL → same package, so a rebuild updates the installed app."""
    return "web2apk.generated.a" + hashlib.sha1(url.encode()).hexdigest()[:8]


def ensure_keystore() -> None:
    """One key signs every APK; it is created on first start in the /release volume."""
    if KEYSTORE.exists():
        return
    password = secrets.token_urlsafe(24)
    KEYSTORE_PASS.write_text(password + "\n")
    KEYSTORE_PASS.chmod(0o600)
    subprocess.run(
        ["keytool", "-genkeypair", "-keystore", str(KEYSTORE), "-storetype", "PKCS12",
         "-storepass", password, "-alias", "web2apk", "-keyalg", "RSA", "-keysize", "2048",
         "-validity", "10000", "-dname", "CN=Web2APK"],
        check=True, capture_output=True,
    )
    print("created signing keystore", KEYSTORE, flush=True)


async def run(cmd: list[str], on_line=None, timeout: float = 120) -> None:
    """Run cmd, feed each output line to on_line; raise with a short message on failure."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=1 << 20,
    )
    tail = collections.deque(maxlen=40)

    async def read() -> None:
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            tail.append(line)
            if on_line:
                on_line(line)
        await proc.wait()

    tool = Path(cmd[0]).name
    try:
        await asyncio.wait_for(read(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"{tool}: timeout")
    if proc.returncode != 0:
        print("\n".join(tail), flush=True)
        raise RuntimeError(f"{tool} failed (exit {proc.returncode})")


def android_string(value: str) -> str:
    """Text for a <string> resource: XML-escaped, with aapt's quote and @/? escapes."""
    value = value.replace("\\", "\\\\").replace("'", "\\'").replace('"', '\\"')
    value = escape(value, quote=False)
    return "\\" + value if value[:1] in ("@", "?") else value


def write_icon(res: Path, icon, maskable: bool) -> None:
    """Replace the template's globe with the site's icon."""
    legacy, foreground, background = render_icon(icon, maskable)
    (res / "mipmap/ic_launcher.xml").unlink()
    (res / "mipmap-xxxhdpi").mkdir()
    (res / "mipmap-xxxhdpi/ic_launcher.png").write_bytes(legacy)
    (res / "mipmap-xxxhdpi/ic_launcher_foreground.png").write_bytes(foreground)
    (res / "values/colors.xml").write_text(
        f'<resources>\n    <color name="ic_launcher_background">{background}</color>\n</resources>\n'
    )
    (res / "mipmap-anydpi-v26/ic_launcher.xml").write_text(
        '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
        '    <background android:drawable="@color/ic_launcher_background" />\n'
        '    <foreground android:drawable="@mipmap/ic_launcher_foreground" />\n'
        "</adaptive-icon>\n"
    )


async def build(job: Job) -> None:
    job.status, job.progress = "preparing", 5
    out = WORK / job.id
    out.mkdir(parents=True)
    project = out / "project"
    await asyncio.to_thread(shutil.copytree, TEMPLATE, project)
    job.progress = 10

    # Name and icon from the site itself; the domain name and the globe otherwise.
    site = await fetch_site_info(job.url)
    if site.name:
        job.name = site.name
    print(f"[{job.id}] name {job.name!r}, icon {site.icon.size if site.icon else None}"
          f"{' maskable' if site.maskable else ''}", flush=True)
    job.progress = 20

    main = project / "app/src/main"
    (main / "assets/config.json").write_text(json.dumps({"url": job.url}) + "\n")
    (main / "res/values/strings.xml").write_text(
        f'<resources>\n    <string name="app_name">{android_string(job.name)}</string>\n</resources>\n',
        encoding="utf-8",
    )
    job.progress = 25
    if site.icon:
        await asyncio.to_thread(write_icon, main / "res", site.icon, site.maskable)
    job.progress = 35

    job.status, job.progress = "building", 40
    tasks = 0

    def on_gradle_line(line: str) -> None:
        nonlocal tasks
        if line.startswith("> Task "):
            tasks += 1
            job.progress = 40 + min(39, 40 * tasks // GRADLE_TASKS)

    await run(
        ["gradle", "--offline", "--console=plain", "-p", str(project),
         f"-Pweb2apk.appId={job.app_id}", "assembleRelease"],
        on_gradle_line, GRADLE_TIMEOUT,
    )
    job.progress = 80

    job.status, job.progress = "signing", 90
    unsigned = project / "app/build/outputs/apk/release/app-release-unsigned.apk"
    aligned = out / "aligned.apk"
    await run([str(BUILD_TOOLS / "zipalign"), "-f", "-p", "4", str(unsigned), str(aligned)])
    await run([str(BUILD_TOOLS / "apksigner"), "sign", "--ks", str(KEYSTORE),
               "--ks-key-alias", "web2apk", "--ks-pass", f"file:{KEYSTORE_PASS}",
               "--v4-signing-enabled", "false",
               "--out", str(out / "app.apk"), str(aligned)])
    aligned.unlink()
    await asyncio.to_thread(shutil.rmtree, project)


async def worker() -> None:
    while True:
        job = await queue.get()
        started = time.time()
        print(f"[{job.id}] build {job.url} as {job.app_id}", flush=True)
        try:
            await build(job)
            job.status, job.progress = "done", 100
            print(f"[{job.id}] done in {time.time() - started:.0f}s", flush=True)
        except Exception as e:
            job.status, job.error = "error", str(e) or type(e).__name__
            print(f"[{job.id}] error: {job.error}", flush=True)
        job.finished = time.time()


async def cleaner() -> None:
    while True:
        await asyncio.sleep(60)
        now = time.time()
        for job in [j for j in jobs.values() if j.finished and now - j.finished > KEEP_SECONDS]:
            del jobs[job.id]
            await asyncio.to_thread(shutil.rmtree, WORK / job.id, ignore_errors=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True)
    await asyncio.to_thread(ensure_keystore)
    tasks = [asyncio.create_task(worker()), asyncio.create_task(cleaner())]
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class BuildRequest(BaseModel):
    url: str
    turnstile: str = ""


# Cloudflare Turnstile on the build form (widget "web2apk build form"; secret in
# a local environment file). Without TURNSTILE_SECRET (local runs) it is skipped.
TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET", "")


async def turnstile_ok(token: str, ip: str | None) -> bool:
    if not TURNSTILE_SECRET:
        return True
    if not token:
        return False
    data = {"secret": TURNSTILE_SECRET, "response": token}
    if ip:
        data["remoteip"] = ip
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post("https://challenges.cloudflare.com/turnstile/v0/siteverify", data=data)
        return r.json().get("success") is True
    except (httpx.HTTPError, ValueError):
        return False


def get_job(build_id: str) -> Job:
    job = jobs.get(build_id)
    if not job:
        raise HTTPException(404, "Збірку не знайдено")
    return job


@app.post("/api/build")
async def start_build(req: BuildRequest, request: Request):
    if not await turnstile_ok(req.turnstile, request.headers.get("cf-connecting-ip")):
        raise HTTPException(403, "Перевірка «я не бот» не пройшла, онови сторінку й спробуй ще раз")
    try:
        url, host = parse_url(req.url)
    except ValueError:
        raise HTTPException(400, "Невірне посилання")
    if sum(j.status == "queued" for j in jobs.values()) >= MAX_QUEUED:
        raise HTTPException(429, "Забагато збірок у черзі, спробуй за хвилину")
    job = Job(id=secrets.token_hex(4), url=url, name=app_name(host), app_id=app_id(url))
    jobs[job.id] = job
    queue.put_nowait(job)
    return {"id": job.id}


@app.get("/api/build/{build_id}")
async def build_status(build_id: str):
    job = get_job(build_id)
    body = {"status": job.status, "progress": job.progress, "name": job.name}
    if job.status == "queued":
        body["position"] = [j for j in jobs.values() if j.status == "queued"].index(job) + 1
    if job.error:
        body["error"] = job.error
    return body


@app.get("/api/build/{build_id}/download")
async def download(build_id: str):
    job = get_job(build_id)
    if job.status != "done":
        raise HTTPException(409, "APK ще не готовий")
    return FileResponse(
        WORK / job.id / "app.apk",
        media_type="application/vnd.android.package-archive",
        filename=(re.sub(r'[\\/:*?"<>|]', "", job.name).strip() or "app") + ".apk",
    )


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
