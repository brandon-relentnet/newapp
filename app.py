from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
import os, subprocess, shutil, pathlib, json

SITES_BASE = "/mnt/user/appdata/sites"
DOCKER_NETWORK = "reverse-proxy"
TZ = os.environ.get("TZ", "America/Chicago")
PREFIX = "static_"  # we only manage containers we create

app = FastAPI(title="NewApp UI (React)")

# ---------- helpers ----------
def sanitize(name: str) -> str:
    s = "".join(ch.lower() if (ch.isalnum() or ch in "-_") else "-" for ch in name.strip())
    return s.strip("-_") or "app"

def app_paths(appname: str):
    base = pathlib.Path(SITES_BASE) / appname
    return {
        "base": base,
        "repo": base / "repo",
        "dist": base / "dist",
        "envdir": base / "env",
        "envfile": base / "env" / "build.env",
        "nginx": base / "nginx.conf",
    }

def ensure_network():
    subprocess.run(f"docker network inspect {DOCKER_NETWORK} >/dev/null 2>&1 || docker network create {DOCKER_NETWORK}",
                   shell=True, check=False)

def ensure_spa_nginx(conf_path: pathlib.Path):
    if not conf_path.exists():
        conf_path.write_text("""server {
  listen 80;
  server_name _;
  root /usr/share/nginx/html;
  location /assets/ { try_files $uri =404; expires 30d; add_header Cache-Control "public, max-age=2592000, immutable"; }
  location / { try_files $uri /index.html; add_header Cache-Control "no-store"; }
}
""", encoding="utf-8")

def write_env(envfile: pathlib.Path, raw: str | None):
    envfile.parent.mkdir(parents=True, exist_ok=True)
    if raw and raw.strip():
        lines = [ln.strip() for ln in raw.replace("\r","").split("\n")]
        lines = [ln for ln in lines if ln]
        envfile.write_text("\n".join(lines) + "\n", encoding="utf-8")

def stream_cmd(cmd: str, env: dict | None = None):
    yield f"$ {cmd}\n"
    p = subprocess.Popen(cmd, shell=True, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         env=env, bufsize=1)
    assert p.stdout is not None
    for line in p.stdout:
        yield line
    rc = p.wait()
    if rc != 0:
        yield f"[exit {rc}] {cmd}\n"
        raise RuntimeError(f"Command failed: {cmd}")

def list_managed_containers():
    cmd = "docker ps -a --filter name=^/static_ --format '{{.Names}}||{{.Status}}||{{.State}}||{{.Image}}||{{.Ports}}'"
    try:
        out = subprocess.check_output(cmd, shell=True, text=True).splitlines()
    except subprocess.CalledProcessError:
        out = []
    items = []
    for ln in out:
        parts = (ln.split("||") + ["", "", "", "", ""])[:5]
        name, status, state, image, ports = parts
        if not name.startswith(PREFIX):
            continue
        appname = name[len(PREFIX):]
        items.append({
            "name": name,
            "app": appname,
            "status": status,   # e.g. "Up 3 minutes" / "Exited (0) 2 hours ago"
            "state": state,     # e.g. "running" / "exited" / "restarting"
            "image": image,
            "ports": ports
        })
    return items

def list_apps_from_disk():
    base = pathlib.Path(SITES_BASE)
    apps = []
    if base.exists():
        for p in base.iterdir():
            if p.is_dir():
                apps.append(p.name)
    return sorted(apps)

def allow_container(name: str):
    # safety: only manage our own containers
    if not name.startswith(PREFIX):
        raise ValueError("Refusing to manage non-managed container.")
    app = name[len(PREFIX):]
    # best-effort allowlist using disk apps
    if app not in list_apps_from_disk():
        # still allow but mark as foreign; you can tighten this if you want:
        pass
    return name, app

# ---------- health ----------
@app.get("/healthz")
def healthz():
    return {"ok": True}

@app.head("/healthz")
def healthz_head():
    return PlainTextResponse("")

# ---------- list apps ----------
@app.get("/api/apps")
def list_apps():
    # merge disk apps with container info
    disk_apps = set(list_apps_from_disk())
    containers = list_managed_containers()
    by_app = {c["app"]: c for c in containers}
    result = []
    for appname in sorted(disk_apps | set(by_app.keys())):
        c = by_app.get(appname)
        result.append({
            "name": appname,
            "container": f"{PREFIX}{appname}",
            "state": c["state"] if c else "not-created",
            "status": c["status"] if c else "—",
            "image": c["image"] if c else "nginx:1.27-alpine",
        })
    return {"apps": result}

# ---------- container list ----------
@app.get("/api/containers")
def containers():
    return {"containers": list_managed_containers()}

# ---------- container actions ----------
@app.post("/api/containers/{container}/action")
async def container_action(container: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    action = str(payload.get("action", "")).lower().strip()
    purge = bool(payload.get("purge", False))

    try:
        full_name, appname = allow_container(container)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    if action not in {"start", "stop", "restart", "remove"}:
        return JSONResponse({"error": "Unsupported action"}, status_code=400)

    if action == "start":
        rc = subprocess.call(f"docker start {full_name}", shell=True)
    elif action == "stop":
        rc = subprocess.call(f"docker stop -t 5 {full_name}", shell=True)
    elif action == "restart":
        rc = subprocess.call(f"docker restart -t 5 {full_name}", shell=True)
    else:  # remove
        rc = subprocess.call(f"docker rm -f {full_name}", shell=True)
        if rc == 0 and purge:
            # delete app files
            p = app_paths(appname)
            try:
                if p["base"].exists():
                    shutil.rmtree(p["base"])
            except Exception as ex:
                return JSONResponse({"ok": True, "warning": f"container removed but purge failed: {ex}"})

    if rc != 0:
        return JSONResponse({"ok": False, "exit_code": rc}, status_code=500)

    return {"ok": True}

# ---------- container logs (optional streaming) ----------
@app.get("/api/containers/{container}/logs")
def container_logs(container: str, tail: int = 200, follow: int = 0):
    try:
        full_name, _ = allow_container(container)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    tail = max(1, min(int(tail), 5000))
    follow_flag = "-f" if int(follow) else ""
    def runner():
        cmd = f"docker logs {follow_flag} --tail {tail} {full_name}"
        p = subprocess.Popen(cmd, shell=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1)
        assert p.stdout is not None
        for line in p.stdout:
            yield line
        p.wait()

    return StreamingResponse(runner(), media_type="text/plain",
                             headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})

# ---------- deploy (unchanged logic) ----------
@app.post("/api/deploy")
async def deploy(request: Request):
    body = await request.body()
    try:
        payload = json.loads(body or "{}")
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    appname = sanitize(str(payload.get("appname", "")))
    giturl  = str(payload.get("giturl", ""))
    branch  = str(payload.get("branch", "main") or "main")
    envtext = str(payload.get("env", ""))

    if not appname or not giturl:
        return JSONResponse({"error": "appname and giturl are required"}, status_code=400)

    p = app_paths(appname)

    def runner():
        yield f"Deploying '{appname}' from {giturl} (branch {branch})\n\n"

        ensure_network()
        p["base"].mkdir(parents=True, exist_ok=True)
        ensure_spa_nginx(p["nginx"])
        write_env(p["envfile"], envtext)

        # Git
        yield "== Git clone/update ==\n"
        env_git = os.environ.copy()
        env_git.setdefault("GIT_SSH_COMMAND", "ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null")
        if not (p["repo"] / ".git").exists():
            yield from stream_cmd(f"git clone --depth 1 --branch {branch} {giturl} {p['repo']}", env_git)
        else:
            for cmd in [
                f"git -C {p['repo']} fetch origin {branch} --depth 1",
                f"git -C {p['repo']} checkout -f {branch}",
                f"git -C {p['repo']} reset --hard origin/{branch}",
                f"git -C {p['repo']} clean -fd",
            ]:
                yield from stream_cmd(cmd, env_git)
        try:
            commit = subprocess.check_output(f"git -C {p['repo']} rev-parse --short HEAD", shell=True, text=True).strip()
            yield f"Checked out commit: {commit}\n"
        except Exception:
            pass
        yield "\n"

        # Build
        yield "== Build with Node (docker) ==\n"
        subprocess.run("docker volume create newapp_npm_cache >/dev/null 2>&1", shell=True, check=False)
        env_flag = f"--env-file {p['envfile']}" if (p['envfile'].exists() and p['envfile'].stat().st_size > 0) else ""
        cmd_build = (
            f"docker run --rm -v {p['repo']}:/app -w /app -v newapp_npm_cache:/npm-cache "
            f"{env_flag} node:20-alpine sh -lc "
            f"'set -e; npm config set cache /npm-cache --global && corepack enable || true && "
            f"npm ci --no-audit --no-fund || npm install --no-audit --no-fund; npm run build'"
        )
        try:
            yield from stream_cmd(cmd_build)
        except RuntimeError as ex:
            yield f"\nBuild failed: {str(ex)}\n"
            return
        yield "\n"

        # Publish
        yield "== Publish with Nginx ==\n"
        src = p["repo"] / "dist"
        if not src.exists():
            yield "ERROR: build did not produce a dist/ directory.\n"
            return
        if p["dist"].exists():
            shutil.rmtree(p["dist"])
        p["dist"].mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            dst = p["dist"] / item.name
            if item.is_dir():
                shutil.copytree(item, dst)
            else:
                shutil.copy2(item, dst)

        container = f"{PREFIX}{appname}"
        subprocess.run(f"docker rm -f {container} >/dev/null 2>&1", shell=True, check=False)
        ensure_network()
        run_cmd = (
            f"docker run -d --name {container} --restart unless-stopped "
            f"--network {DOCKER_NETWORK} "
            f"-v {p['dist']}:/usr/share/nginx/html:ro "
            f"-v {p['nginx']}:/etc/nginx/conf.d/default.conf:ro "
            f"-e TZ='{TZ}' nginx:1.27-alpine"
        )
        yield from stream_cmd(run_cmd)
        yield f"\nReady. In NPM → Forward Hostname/IP: {container} | Port: 80 (network: {DOCKER_NETWORK})\n"

    return StreamingResponse(runner(), media_type="text/plain",
                             headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})

# ---------- Static UI ----------
if os.path.isdir("static"):
    app.mount("/", StaticFiles(directory="static", html=True), name="static")
