#!/usr/bin/env python3
"""forge-agent: Forge's resident agent ("clone") on a target machine.

Single file, Python standard library only (runs on stock macOS / Linux python3).

The brain (Forge, on the home machine) deploys this agent ONCE over SSH
(bootstrap). After that, all interaction is over this HTTP API -- no more
SSH logins per task:

  GET  /health                    no auth; liveness probe
  GET  /sysinfo                   hostname / OS / chip / CPU / RAM / disk
  POST /exec    {cmd, timeout}    run a shell command, return stdout/stderr/exit
  POST /file/read  {path}         return file bytes as base64
  POST /file/write {path, content_b64}
  GET  /skills                    list skills in ~/.forge-agent/skills/
  POST /skills/push {name, files:{relpath: content_b64}}
  POST /skills/run  {name, script, args, timeout}

Auth: every endpoint except /health requires
  Authorization: Bearer <token>
where <token> is read from ~/.forge-agent/token (chmod 600) at startup.
The token is never hardcoded here.

Binds 0.0.0.0:8799. Intended to be reached only over the tailnet
(Tailscale) -- token + tailnet membership is the security model.
"""

import base64
import hmac
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.0.0"
PORT = 8799
AGENT_HOME = Path.home() / ".forge-agent"
TOKEN_FILE = AGENT_HOME / "token"
SKILLS_DIR = AGENT_HOME / "skills"
LOG_FILE = AGENT_HOME / "agent.log"
MAX_BODY = 64 * 1024 * 1024          # 64 MB request cap
MAX_OUT = 4 * 1024 * 1024            # 4 MB stdout/stderr cap per response


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        AGENT_HOME.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def load_token():
    try:
        return TOKEN_FILE.read_text().strip()
    except Exception:
        return ""


TOKEN = load_token()


# ---------------------------------------------------------------- sysinfo

def _sysctl(key):
    try:
        out = subprocess.run(["sysctl", "-n", key], capture_output=True,
                             text=True, timeout=5)
        return out.stdout.strip()
    except Exception:
        return ""


def sysinfo():
    system = platform.system()
    chip = ""
    mem = None
    if system == "Darwin":
        chip = _sysctl("machdep.cpu.brand_string")
        try:
            mem = int(_sysctl("hw.memsize"))
        except Exception:
            mem = None
    elif system == "Linux":
        chip = platform.processor() or platform.machine()
        try:
            with open("/proc/meminfo") as f:
                for ln in f:
                    if ln.startswith("MemTotal:"):
                        mem = int(ln.split()[1]) * 1024
                        break
        except Exception:
            mem = None
    du = shutil.disk_usage(str(Path.home()))
    return {
        "hostname": socket.gethostname(),
        "os": system,
        "os_version": platform.mac_ver()[0] if system == "Darwin" else platform.release(),
        "arch": platform.machine(),
        "chip": chip,
        "cpu_count": os.cpu_count(),
        "mem_bytes": mem,
        "disk_total": du.total,
        "disk_free": du.free,
        "python": sys.version.split()[0],
        "agent_version": VERSION,
        "skills_dir": str(SKILLS_DIR),
    }


# ---------------------------------------------------------------- helpers

def run_cmd(argv, cwd=None, timeout=120):
    """Run argv (list) or a shell string; return dict with stdout/stderr/exit."""
    try:
        p = subprocess.run(argv, shell=isinstance(argv, str), cwd=cwd,
                           capture_output=True, text=True, timeout=timeout)
        return {"stdout": p.stdout[-MAX_OUT:], "stderr": p.stderr[-MAX_OUT:],
                "exit": p.returncode}
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return {"stdout": out[-MAX_OUT:], "stderr": err[-MAX_OUT:],
                "exit": None, "error": "timeout after %ss" % timeout}


def safe_rel(rel):
    """Reject absolute paths / .. escapes for skill file pushes."""
    parts = Path(rel).parts
    if os.path.isabs(rel) or ".." in parts or not parts:
        return None
    return Path(*parts)


# ---------------------------------------------------------------- handler

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep stdout quiet; we log ourselves
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        hdr = self.headers.get("Authorization", "")
        return hdr.startswith("Bearer ") and hmac.compare_digest(hdr[7:], TOKEN)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > MAX_BODY:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(n).decode())

    # ------------------------------------------------------------ GET
    def do_GET(self):
        try:
            if self.path == "/health":
                return self._json(200, {"ok": True, "agent": "forge-agent",
                                        "version": VERSION})
            if not TOKEN or not self._authed():
                return self._json(401, {"error": "unauthorized"})
            if self.path == "/sysinfo":
                return self._json(200, sysinfo())
            if self.path == "/skills":
                names = []
                if SKILLS_DIR.is_dir():
                    names = sorted(d.name for d in SKILLS_DIR.iterdir() if d.is_dir())
                return self._json(200, {"skills": names})
            return self._json(404, {"error": "not found: %s" % self.path})
        except Exception as e:
            log("GET %s error: %r" % (self.path, e))
            return self._json(500, {"error": str(e)})

    # ------------------------------------------------------------ POST
    def do_POST(self):
        try:
            if not TOKEN or not self._authed():
                return self._json(401, {"error": "unauthorized"})
            data = self._body()

            if self.path == "/exec":
                cmd = data.get("cmd", "")
                if not cmd:
                    return self._json(400, {"error": "cmd required"})
                timeout = int(data.get("timeout", 120))
                log("exec: %s" % cmd[:200])
                return self._json(200, run_cmd(cmd, timeout=timeout))

            if self.path == "/file/read":
                p = Path(os.path.expanduser(data.get("path", "")))
                if not p.is_file():
                    return self._json(404, {"error": "no such file: %s" % p})
                raw = p.read_bytes()
                return self._json(200, {"path": str(p), "size": len(raw),
                                        "content_b64": base64.b64encode(raw).decode()})

            if self.path == "/file/write":
                p = Path(os.path.expanduser(data.get("path", "")))
                if not str(p):
                    return self._json(400, {"error": "path required"})
                raw = base64.b64decode(data.get("content_b64", ""))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(raw)
                log("file/write: %s (%d bytes)" % (p, len(raw)))
                return self._json(200, {"path": str(p), "size": len(raw)})

            if self.path == "/skills/push":
                name = data.get("name", "")
                files = data.get("files", {})
                if not name or "/" in name or name in (".", ".."):
                    return self._json(400, {"error": "bad skill name"})
                dest = SKILLS_DIR / name
                dest.mkdir(parents=True, exist_ok=True)
                written = []
                for rel, b64 in files.items():
                    rp = safe_rel(rel)
                    if rp is None:
                        return self._json(400, {"error": "bad relpath: %s" % rel})
                    fp = dest / rp
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_bytes(base64.b64decode(b64))
                    written.append(rel)
                log("skills/push: %s (%d files)" % (name, len(written)))
                return self._json(200, {"skill": name, "written": written})

            if self.path == "/skills/run":
                name = data.get("name", "")
                script = data.get("script", "")
                args = [str(a) for a in data.get("args", [])]
                timeout = int(data.get("timeout", 120))
                sdir = SKILLS_DIR / name
                rp = safe_rel(script) if script else None
                if rp is None or not sdir.is_dir():
                    return self._json(404, {"error": "skill/script not found"})
                spath = sdir / rp
                if not spath.is_file():
                    return self._json(404, {"error": "script not found: %s" % script})
                if spath.suffix == ".py":
                    argv = [sys.executable, str(spath)] + args
                elif spath.suffix in (".sh", ".bash"):
                    argv = ["/bin/bash", str(spath)] + args
                else:
                    argv = [str(spath)] + args
                log("skills/run: %s/%s %s" % (name, script, " ".join(args)))
                env = dict(os.environ)
                env["FORGE_SKILL_DIR"] = str(sdir)
                try:
                    p = subprocess.run(argv, cwd=str(sdir), env=env,
                                       capture_output=True, text=True, timeout=timeout)
                    res = {"stdout": p.stdout[-MAX_OUT:], "stderr": p.stderr[-MAX_OUT:],
                           "exit": p.returncode}
                except subprocess.TimeoutExpired:
                    res = {"stdout": "", "stderr": "", "exit": None,
                           "error": "timeout after %ss" % timeout}
                return self._json(200, res)

            return self._json(404, {"error": "not found: %s" % self.path})
        except Exception as e:
            log("POST %s error: %r" % (self.path, e))
            return self._json(500, {"error": str(e)})


def main():
    if not TOKEN:
        log("FATAL: no token in %s -- refusing to start" % TOKEN_FILE)
        sys.exit(1)
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log("forge-agent %s listening on 0.0.0.0:%d (home=%s)" % (VERSION, PORT, AGENT_HOME))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
