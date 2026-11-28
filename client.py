#!/usr/bin/env python3
"""forge-agent client: the brain's side of the protocol.

Usage (via the ~/bin/forge-agent wrapper):
  forge-agent <host> health
  forge-agent <host> sysinfo
  forge-agent <host> exec '<shell command>' [timeout]
  forge-agent <host> skills
  forge-agent <host> run <skill> <script> [args...]
  forge-agent <host> read <remote-path>
  forge-agent <host> write <local-file> <remote-path>
  forge-agent <host> push <skill-name> <local-dir>

Host config: ~/.config/forge-agent/hosts.json (chmod 600):
  {"mac": {"base_url": "http://<host>:8799", "token": "..."}}

Tailnet hosts (100.x) are reached through the runtime's Tailscale CONNECT
proxy (HTTPS_PROXY with the port swapped to 3130), same as SSH access.
"""

import base64
import json
import os
import sys
import urllib.request
from pathlib import Path

CONFIG = Path.home() / ".config" / "forge-agent" / "hosts.json"


def load_host(alias):
    hosts = json.loads(CONFIG.read_text())
    if alias not in hosts:
        sys.exit("unknown host alias: %s (have: %s)" % (alias, ", ".join(hosts)))
    return hosts[alias]


def opener_for(base_url):
    proxies = {}
    if "://100." in base_url:  # tailnet address -> go via the 3130 CONNECT proxy
        hp = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
        if hp:
            proxy = hp.rsplit(":", 1)[0] + ":3130"
            proxies = {"http": proxy, "https": proxy}
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))


def call(host, method, path, payload=None):
    url = host["base_url"].rstrip("/") + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + host["token"])
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with opener_for(url).open(req, timeout=600) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        sys.exit("HTTP %s: %s" % (e.code, e.read().decode(errors="replace")))


def main(argv):
    if len(argv) < 3:
        sys.exit(__doc__)
    host = load_host(argv[1])
    cmd, rest = argv[2], argv[3:]

    if cmd == "health":
        print(json.dumps(call(host, "GET", "/health"), ensure_ascii=False, indent=2))
    elif cmd == "sysinfo":
        print(json.dumps(call(host, "GET", "/sysinfo"), ensure_ascii=False, indent=2))
    elif cmd == "exec":
        timeout = int(rest[1]) if len(rest) > 1 else 120
        res = call(host, "POST", "/exec", {"cmd": rest[0], "timeout": timeout})
        sys.stdout.write(res.get("stdout", ""))
        sys.stderr.write(res.get("stderr", ""))
        if res.get("error"):
            print("[agent error] %s" % res["error"], file=sys.stderr)
        sys.exit(res.get("exit") or 0)
    elif cmd == "skills":
        print(json.dumps(call(host, "GET", "/skills"), ensure_ascii=False, indent=2))
    elif cmd == "run":
        res = call(host, "POST", "/skills/run",
                   {"name": rest[0], "script": rest[1], "args": rest[2:]})
        sys.stdout.write(res.get("stdout", ""))
        sys.stderr.write(res.get("stderr", ""))
        if res.get("error"):
            print("[agent error] %s" % res["error"], file=sys.stderr)
        sys.exit(res.get("exit") or 0)
    elif cmd == "read":
        res = call(host, "POST", "/file/read", {"path": rest[0]})
        sys.stdout.write(base64.b64decode(res["content_b64"]).decode(errors="replace"))
    elif cmd == "write":
        raw = Path(rest[0]).read_bytes()
        res = call(host, "POST", "/file/write",
                   {"path": rest[1], "content_b64": base64.b64encode(raw).decode()})
        print(json.dumps(res, ensure_ascii=False))
    elif cmd == "push":
        name, local = rest[0], Path(rest[1])
        files = {}
        for f in sorted(local.rglob("*")):
            if f.is_file():
                files[str(f.relative_to(local))] = base64.b64encode(f.read_bytes()).decode()
        res = call(host, "POST", "/skills/push", {"name": name, "files": files})
        print(json.dumps(res, ensure_ascii=False))
    else:
        sys.exit("unknown command: %s\n%s" % (cmd, __doc__))


if __name__ == "__main__":
    main(sys.argv)
