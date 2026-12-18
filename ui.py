#!/usr/bin/env python3
"""Dashboard and HTTP API for sb. Stdlib only.

    ./ui.py                                              # localhost only, no login
    SB_UI_BIND=0.0.0.0 SB_UI_PASSWORD=secret ./ui.py     # from the network, login: admin
Plain HTTP: on an untrusted network put a TLS proxy (Caddy) in front.

API (HTTP basic auth admin:<SB_UI_PASSWORD>; POST/PUT need the header X-SB: 1):
  GET  /api/sandboxes                         list, with ports, passwords, tokens, sizes
  GET  /api/stats                             live CPU / memory / network per sandbox
  POST /api/{create,start,stop,rm,purge,upgrade}/NAME
  POST /api/exec/NAME      {"cmd": "...", "timeout": 120}  -> {"code", "stdout", "stderr"}
  GET  /api/file/NAME?path=/home/dev/x        file contents
  PUT  /api/file/NAME?path=/home/dev/x        body = new contents (parent dirs created)
  GET  /api/secrets/NAME                      keys only (NAME "default" = defaults for new sandboxes)
  POST /api/secrets/NAME   {"key": "K", "value": "V"} to set, {"key": "K"} to remove
  GET  /api/sshkeys/NAME                      fingerprints of the keys that can `ssh` into NAME
  POST /api/sshkeys/NAME   {"key": "ssh-ed25519 AAAA..."} to add, {"remove": "SHA256:..."} to remove
Commands and files run as the sandbox user `dev`; a stopped sandbox is started first.
"""
import base64, getpass, hmac, json, os, re, shutil, subprocess, sys
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlsplit, parse_qs

SB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sb")

# Site config written by setup.sh (KEY=value lines). Environment variables override it.
try:
    for line in open("/etc/sb.conf"):
        k, sep, v = line.strip().partition("=")
        if sep and not k.startswith("#"):
            os.environ.setdefault(k, v.strip().strip('"'))
except OSError:
    pass
PORT = int(os.environ.get("SB_UI_PORT", "8080"))
BIND = os.environ.get("SB_UI_BIND", "127.0.0.1")
PASSWORD = os.environ.get("SB_UI_PASSWORD", "")
LOCAL_ONLY = BIND in ("127.0.0.1", "localhost", "::1")
DOMAIN = os.environ.get("SB_DOMAIN", "")
GATEWAY_PORT = os.environ.get("SB_GATEWAY_PORT", "8000")
SSH_PORT = os.environ.get("SB_SSH_PORT", "2222")
SSH_BIND = os.environ.get("SB_SSH_BIND", "0.0.0.0")
STATE = os.environ.get("SB_STATE") or ("/var/lib/sb" if os.access("/var/lib/sb", os.W_OK) else os.path.expanduser("~/.sb"))
SSH = {}   # filled in when the SSH server starts: login user and port
IMAGE = os.environ.get("SB_IMAGE", "sb-image")
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_BODY = 50 << 20


def sh(*args, input=None, timeout=None):
    r = subprocess.run(args, capture_output=True, input=input, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def text(*args):
    code, out, err = sh(*args)
    return code, (out + err).decode(errors="replace").strip()


def size(s):
    """'1.5GB' / '4.553kB' / '16.4kB (virtual 1.41GB)' -> bytes."""
    m = re.match(r"([\d.]+)\s*([kKMGT]?i?B)", s or "")
    if not m:
        return 0
    mult = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
            "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
    return int(float(m[1]) * mult.get(m[2], 1))


def host():
    mem = dict(l.split(":", 1) for l in open("/proc/meminfo"))
    kb = lambda k: int(mem[k].split()[0]) * 1024
    st = os.statvfs("/var/lib")
    return dict(cpus=os.cpu_count(), load=open("/proc/loadavg").read().split()[0],
                mem_total=kb("MemTotal"), mem_avail=kb("MemAvailable"),
                disk_total=st.f_blocks * st.f_frsize, disk_free=st.f_bavail * st.f_frsize)


def sandboxes():
    """Fast part: everything except live CPU/memory/network."""
    _, out = text("docker", "ps", "-a", "-s", "--filter", "label=sb=1", "--format", "{{json .}}")
    rows = [json.loads(l) for l in out.splitlines() if l.startswith("{")]
    _, vols = text("docker", "system", "df", "-v", "--format", "{{json .Volumes}}")
    vol_size = {v["Name"]: size(v["Size"]) for v in json.loads(vols or "[]") or []}
    _, current = text("docker", "image", "inspect", "-f", "{{.Id}}", IMAGE)
    ids = [r["ID"] for r in rows if not r["Names"].startswith("sb-pool-")]
    insp = {}
    if ids:
        _, j = text("docker", "inspect", *ids)
        insp = {c["Name"].lstrip("/"): c for c in json.loads(j)}
    users, pool = [], 0
    for r in rows:
        if r["Names"].startswith("sb-pool-"):
            pool += r["State"] == "running"
            continue
        c = insp.get(r["Names"], {})
        hc, cfg = c.get("HostConfig", {}), c.get("Config", {})
        labels = cfg.get("Labels") or {}
        env = dict(e.split("=", 1) for e in cfg.get("Env") or [] if "=" in e)
        vol = next((m.get("Name") for m in c.get("Mounts", []) if m.get("Destination") == "/home/dev"), "")
        users.append(dict(name=r["Names"][3:], state=r["State"], status=r["Status"],
                          port=labels.get("sb.port", ""), token=labels.get("sb.token", ""),
                          password=env.get("SB_AUTH", "").partition(":")[2],
                          outdated=cfg.get("Image") == IMAGE and c.get("Image") != current,
                          cpus=(hc.get("NanoCpus") or 0) / 1e9, mem_limit=hc.get("Memory") or 0,
                          started=c.get("State", {}).get("StartedAt", ""),
                          disk_root=size(r["Size"]), disk_home=vol_size.get(vol, 0)))
    return dict(sandboxes=sorted(users, key=lambda x: x["name"]), pool=pool, host=host(),
                domain=DOMAIN, gateway_port=GATEWAY_PORT, ssh=SSH or None)


def stats():
    """Slow part (~2s): docker stats samples running sandboxes twice."""
    _, ids = text("docker", "ps", "-q", "--filter", "label=sb=1")
    if not ids:
        return {}
    _, out = text("docker", "stats", "--no-stream", "--format", "{{json .}}", *ids.split())
    res = {}
    for l in out.splitlines():
        if not l.startswith("{"):
            continue
        d = json.loads(l)
        rx, _, tx = d["NetIO"].partition(" / ")
        rd, _, wr = d["BlockIO"].partition(" / ")
        res[d["Name"]] = dict(cpu=float(d["CPUPerc"].rstrip("%") or 0), mem=size(d["MemUsage"]),
                              pids=int(d["PIDs"] or 0), net_rx=size(rx), net_tx=size(tx),
                              io_read=size(rd), io_write=size(wr))
    return res


def ensure_running(name):
    code, state = text("docker", "inspect", "-f", "{{.State.Running}}", f"sb-{name}")
    if code:
        return False
    if state != "true":
        text("docker", "start", f"sb-{name}")
    return True


class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser left (reload, closed tab) before the answer was ready

    def json(self, code, obj):
        self.send(code, json.dumps(obj))

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n)

    def allowed(self, write=False):
        if PASSWORD:
            got = self.headers.get("Authorization", "")
            want = "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()
            if not hmac.compare_digest(got.encode(), want.encode()):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="sb"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
        # No password means localhost only. The Host check blocks DNS rebinding.
        elif self.headers.get("Host", "").rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
            self.json(403, {})
            return False
        # Custom header: a cross-site form can't set it, so other sites can't drive this.
        if write and self.headers.get("X-SB") != "1":
            self.json(403, {"error": "missing X-SB: 1 header"})
            return False
        return True

    def route(self):
        u = urlsplit(self.path)
        m = re.fullmatch(r"/api/(\w+)/([^/]+)", u.path)
        if m and (NAME.match(m[2])):
            return u.path, m[1], m[2], parse_qs(u.query)
        return u.path, None, None, parse_qs(u.query)

    def do_GET(self):
        if not self.allowed():
            return
        path, op, name, q = self.route()
        if path == "/":
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/sandboxes":
            return self.json(200, sandboxes())
        if path == "/api/stats":
            return self.json(200, stats())
        if op == "sshkeys":
            code, out = text(SB, "ssh-key", name, "ls")
            return self.json(200 if code == 0 else 500, {"keys": out.split()} if code == 0 else {"error": out})
        if op == "secrets":
            code, out = text(SB, "secret", name, "ls")
            return self.json(200 if code == 0 else 500, {"keys": out.split()} if code == 0 else {"error": out})
        if op == "file":
            p = (q.get("path") or [""])[0]
            if not p or not ensure_running(name):
                return self.json(400, {"error": "need ?path= and an existing sandbox"})
            code, out, err = sh("docker", "exec", "-u", "dev", f"sb-{name}", "cat", "--", p)
            if code:
                return self.json(404, {"error": err.decode(errors="replace").strip()})
            return self.send(200, out, "application/octet-stream")
        self.json(404, {})

    def do_PUT(self):
        if not self.allowed(write=True):
            return
        _, op, name, q = self.route()
        p = (q.get("path") or [""])[0]
        if op != "file" or not p or not ensure_running(name):
            return self.json(400, {"error": "PUT /api/file/NAME?path=..."})
        try:
            data = self.body()
        except ValueError as e:
            return self.json(413, {"error": str(e)})
        code, _, err = sh("docker", "exec", "-i", "-u", "dev", f"sb-{name}", "sh", "-c",
                          'mkdir -p "$(dirname "$1")" && cat > "$1"', "_", p, input=data)
        self.json(200 if code == 0 else 500, {"ok": code == 0, "error": err.decode(errors="replace").strip()})

    def do_POST(self):
        if not self.allowed(write=True):
            return
        _, op, name, _ = self.route()
        if not name:
            return self.json(400, {"out": "bad request"})
        try:
            req = json.loads(self.body() or b"{}")
        except ValueError:
            return self.json(400, {"out": "bad JSON"})
        if op in ("create", "start", "stop", "rm", "purge", "upgrade"):
            code, out = text(SB, op, name)
            return self.json(200 if code == 0 else 500, {"out": out})
        if op == "exec":
            if not ensure_running(name):
                return self.json(404, {"error": "no such sandbox"})
            try:
                code, out, err = sh("docker", "exec", "-u", "dev", "-w", "/home/dev", f"sb-{name}",
                                    "bash", "-lc", str(req.get("cmd", "")),
                                    timeout=min(int(req.get("timeout", 120)), 3600))
            except subprocess.TimeoutExpired:
                return self.json(504, {"error": "timed out"})
            cut = lambda b: b[-1_000_000:].decode(errors="replace")
            return self.json(200, {"code": code, "stdout": cut(out), "stderr": cut(err)})
        if op == "sshkeys":
            args = ["rm", str(req["remove"])] if "remove" in req else ["add", str(req.get("key", "")).strip()]
            code, out = text(SB, "ssh-key", name, *args)
            return self.json(200 if code == 0 else 400, {"out": out})
        if op == "secrets":
            key = str(req.get("key", ""))
            if not KEY.match(key):
                return self.json(400, {"out": "bad key"})
            args = ["set", key, str(req["value"])] if "value" in req else ["rm", key]
            code, out = text(SB, "secret", name, *args)
            return self.json(200 if code == 0 else 500, {"out": out or "ok"})
        self.json(404, {})

    def log_message(self, *a):
        pass


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#f5f7fb">
<title>sb · machines</title>
<style>
/* sb console: light, quiet, one blue. Blue means "on" and the primary action. */
:root{--bg:#f5f7fb;--panel:#fff;--line:#e3e8f1;--line2:#d3dae7;--ink:#0f1729;--ink2:#526079;--ink3:#6b778c;
 --blue:#2457e6;--blue-ink:#1a44bd;--off:#c6cedc;--danger:#c42b2b;--warn:#a24a07;
 --mono:ui-monospace,"SF Mono","JetBrains Mono",Menlo,Consolas,monospace;--r:12px;color-scheme:light}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-text-size-adjust:100%}
button,input,textarea{font:inherit;color:inherit}
.wrap{max-width:1240px;margin:0 auto;padding:28px 32px 64px}
/* top bar */
header{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:28px}
.mark{width:30px;height:30px;border-radius:9px;background:var(--blue);color:#fff;display:grid;place-items:center;font:700 14px var(--mono);letter-spacing:-.04em}
header h1{font-size:17px;font-weight:650;margin:0;letter-spacing:-.01em}
.host{margin-left:auto;display:flex;gap:6px 20px;flex-wrap:wrap;font-size:13px;color:var(--ink2)}
.host b{color:var(--ink);font-weight:600;font-variant-numeric:tabular-nums}
.host .hot b{color:var(--danger)}
/* summary + create */
.lead{display:flex;align-items:flex-end;gap:20px;flex-wrap:wrap;margin-bottom:16px}
.count h2{font-size:34px;line-height:1.05;font-weight:700;letter-spacing:-.03em;margin:0;font-variant-numeric:tabular-nums}
.count p{margin:4px 0 0;color:var(--ink2)}
form.new{margin-left:auto;display:flex;gap:8px;flex:0 1 420px}
form.new input{flex:1;min-width:0;padding:9px 12px;border:1px solid var(--line2);border-radius:10px;background:#fff;font-family:var(--mono);font-size:13.5px}
form.new input::placeholder{color:var(--ink3)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:36px;padding:0 14px;border-radius:10px;border:1px solid var(--line2);background:#fff;color:var(--ink);font-weight:600;font-size:13.5px;cursor:pointer;white-space:nowrap;text-decoration:none}
.btn:hover{border-color:var(--ink3)}
.btn.go{background:var(--blue);border-color:var(--blue);color:#fff}
.btn.go:hover{background:var(--blue-ink)}
.btn.sm{min-height:32px;padding:0 11px;font-size:12.5px;border-radius:8px}
.link{background:none;border:0;padding:4px 0;color:var(--blue);cursor:pointer;font-size:13px;font-weight:500}
:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.tools{display:flex;gap:16px;align-items:center;justify-content:space-between;margin:0 2px 10px;min-height:22px}
#msg{font-size:13px;color:var(--ink2)}
.tl{display:flex;gap:16px;align-items:center}
/* the list */
.list{background:var(--panel);border:1px solid var(--line);border-radius:var(--r)}
.cols,.row{display:grid;grid-template-columns:52px minmax(150px,1.3fr) minmax(0,.9fr) minmax(0,.9fr) minmax(0,1.3fr) minmax(0,.8fr) 236px;gap:0 20px;align-items:center;padding:0 16px}
.cols{height:38px;border-bottom:1px solid var(--line);font-size:12px;color:var(--ink3);font-weight:500}
.row{min-height:66px;padding-top:10px;padding-bottom:10px;border-bottom:1px solid var(--line)}
.row:last-child{border-bottom:0}
.row:hover{background:#fafbfd}
.name{min-width:0}
.name b{font:600 14px var(--mono);letter-spacing:-.01em;overflow-wrap:anywhere}
.name small{display:block;font-size:12.5px;color:var(--ink2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tag{display:inline-block;font:600 11px system-ui,sans-serif;color:var(--warn);background:#fdf1e3;border:0;border-radius:6px;padding:2px 7px;margin-left:8px;vertical-align:1px;cursor:pointer}
.tag:hover{background:#fbe3c6}
.figs{display:contents}
.f{font-variant-numeric:tabular-nums;font-size:13.5px;min-width:0}
.f b{font-weight:600}.f small{display:block;font-size:12px;color:var(--ink3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.f .lbl{display:none}
.dim{color:var(--ink3)}
.bar{height:4px;border-radius:2px;background:#edf0f6;margin-top:5px;overflow:hidden;max-width:140px}
.bar s{display:block;height:100%;background:var(--blue);text-decoration:none;border-radius:2px}
.bar s.hot{background:var(--danger)}
.acts{display:flex;gap:6px;align-items:center;justify-content:flex-end}
/* on/off switch */
.sw{position:relative;width:40px;height:24px;border-radius:12px;border:0;background:var(--off);cursor:pointer;padding:0;transition:background-color .18s}
.sw i{position:absolute;top:3px;left:3px;width:18px;height:18px;border-radius:50%;background:#fff;box-shadow:0 1px 2px rgba(15,23,41,.25);transition:transform .22s cubic-bezier(.3,1.4,.5,1)}
.sw[aria-checked=true]{background:var(--blue)}
.sw[aria-checked=true] i{transform:translateX(16px)}
.sw.busy{cursor:progress;background-image:repeating-linear-gradient(135deg,rgba(255,255,255,.4) 0 4px,transparent 4px 8px);background-size:11px 11px;animation:busy .6s linear infinite}
@keyframes busy{to{background-position:11px 0}}
.empty{padding:36px 16px;text-align:center;color:var(--ink2);margin:0}
.foot{margin-top:12px;font-size:12.5px;color:var(--ink3)}
.foot code{font-family:var(--mono);color:var(--ink2)}
/* more menu */
details.more{position:relative}
details.more summary{list-style:none}
details.more summary::-webkit-details-marker{display:none}
.menu{position:absolute;right:0;top:calc(100% + 6px);z-index:5;width:264px;background:#fff;border:1px solid var(--line2);border-radius:12px;padding:6px;box-shadow:0 12px 32px rgba(15,23,41,.12);display:flex;flex-direction:column}
.menu button:not(.btn){background:none;border:0;text-align:left;padding:9px 10px;border-radius:8px;font-weight:500;cursor:pointer;min-height:40px;color:var(--ink)}
.menu button:not(.btn):hover{background:var(--bg)}
.menu button.danger{color:var(--danger)}
.menu button.cancel{display:none}
.menu .pw{padding:8px 10px 10px;border-bottom:1px solid var(--line);margin-bottom:4px;font-size:12px;color:var(--ink2)}
.menu .pw code{display:block;color:var(--ink);font:600 13px var(--mono);user-select:all;margin:2px 0 8px;word-break:break-all}
.menu .mh{display:none;font:600 15px var(--mono);color:var(--ink);margin-bottom:6px}
.menu .pv{display:flex;gap:6px;padding:6px 4px 10px;border-bottom:1px solid var(--line);margin-bottom:4px}
.menu .pv input{width:0;flex:1;border:1px solid var(--line2);border-radius:8px;padding:6px 10px;font-family:var(--mono);font-size:13px}
/* dialogs */
dialog{border:1px solid var(--line2);border-radius:16px;padding:22px;width:min(480px,calc(100vw - 32px));background:#fff;color:var(--ink);box-shadow:0 24px 64px rgba(15,23,41,.18)}
dialog::backdrop{background:rgba(15,23,41,.35)}
dialog h3{margin:0 0 4px;font-size:17px}
dialog p{margin:0 0 14px;color:var(--ink2);font-size:13px}
dialog ul{list-style:none;padding:0;margin:0 0 14px}
dialog li{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:7px 0;border-bottom:1px solid var(--line)}
dialog li code{font:12.5px var(--mono);overflow-wrap:anywhere}
dialog form{display:flex;gap:8px;flex-wrap:wrap}
dialog input,dialog textarea{flex:1 1 140px;min-width:0;border:1px solid var(--line2);border-radius:10px;padding:8px 12px;background:#fff}
dialog input#k,dialog textarea{font-family:var(--mono);font-size:12.5px}
dialog textarea{flex-basis:100%;resize:vertical}
.cmd{display:flex;gap:8px;align-items:center;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:6px 6px 6px 12px;margin-bottom:14px}
.cmd code{flex:1;font:600 12.5px var(--mono);overflow-wrap:anywhere}
#sshMsg{margin:8px 0 0;min-height:1em}
.dlgfoot{display:flex;justify-content:flex-end;margin-top:14px}
@media (max-width:980px){
 .cols{display:none}
 .row{grid-template-columns:52px minmax(0,1fr) auto;grid-template-areas:"sw name acts" ". figs figs";row-gap:10px;padding:14px 16px}
 .row>.sw{grid-area:sw}.row>.name{grid-area:name}.row>.acts{grid-area:acts}
 .figs{grid-area:figs;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px 16px}
 .f .lbl{display:block;font-size:11.5px;color:var(--ink3)}
}
@media (max-width:640px){
 .wrap{padding:18px 16px 48px}
 header{margin-bottom:20px}.host{margin-left:0;width:100%}
 .count h2{font-size:28px}
 form.new{flex:1 1 100%;margin-left:0}
 .row{grid-template-columns:48px minmax(0,1fr);grid-template-areas:"sw name" ". figs" ". acts"}
 .acts{justify-content:flex-start}
 .acts>a.btn{flex:1}
 .figs{grid-template-columns:repeat(2,minmax(0,1fr))}
 .acts .cp{display:none}
 .menu{position:fixed;left:0;right:0;bottom:0;top:auto;width:auto;border-radius:16px 16px 0 0;padding:10px 12px calc(14px + env(safe-area-inset-bottom));z-index:20}
 .menu button:not(.btn){min-height:50px;font-size:15.5px}
 .menu .mh{display:block}
 .menu button.cancel{display:block;text-align:center;border-top:1px solid var(--line);border-radius:0;margin-top:4px}
 details.more[open]>summary:before{content:"";position:fixed;inset:0;background:rgba(15,23,41,.35);z-index:19;cursor:default}
}
@media (prefers-reduced-motion:reduce){.sw,.sw i{transition:none}.sw.busy{animation:none}}
</style></head><body>
<div class="wrap">
 <header><span class="mark" aria-hidden="true">sb</span><h1>Machines</h1><div class="host" id="host"></div></header>
 <section class="lead">
  <div class="count"><h2 id="headline">&nbsp;</h2><p id="sub">&nbsp;</p></div>
  <form class="new" id="new"><input id="name" placeholder="new-machine-name" pattern="[a-z0-9]+(-[a-z0-9]+)*" maxlength="31" required
   autocapitalize="off" autocorrect="off" spellcheck="false" aria-label="New machine name"><button class="btn go">Create</button></form>
 </section>
 <div class="tools"><div id="msg" role="status"></div><div class="tl"><button class="btn sm" id="stopAll" hidden>Stop all</button><button class="link" data-secrets="default">Default secrets</button></div></div>
 <div class="list">
  <div class="cols" aria-hidden="true"><span>On</span><span>Name</span><span>CPU</span><span>Memory</span><span>Disk</span><span>Network</span><span></span></div>
  <div id="rows"></div>
 </div>
 <p class="foot" id="foot"></p>
</div>
<dialog id="dlg"><h3 id="dlgTitle"></h3><p id="dlgHint"></p><ul id="keys"></ul>
<form id="addKey"><input id="k" placeholder="NAME" pattern="[A-Za-z_][A-Za-z0-9_]*" required aria-label="Secret name" autocapitalize="characters" spellcheck="false">
<input id="v" placeholder="value" type="password" aria-label="Secret value"><button class="btn go">Save</button></form>
<div class="dlgfoot"><button class="btn" id="close">Close</button></div></dialog>
<dialog id="sshdlg"><h3 id="sshTitle"></h3><p id="sshHint"></p>
<div class="cmd" id="sshCmd"></div>
<ul id="sshKeys"></ul>
<form id="addSsh"><textarea id="pub" rows="3" placeholder="Paste a public key: ssh-ed25519 AAAA… you@laptop" aria-label="Public key" spellcheck="false" required></textarea>
<button class="btn go">Add key</button></form><p id="sshMsg" role="status"></p>
<div class="dlgfoot"><button class="btn" id="sshClose">Close</button></div></dialog>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=b=>{if(!b)return '0 B';const u=['B','KB','MB','GB','TB'];let i=0;while(b>=1024&&i<4){b/=1024;i++}return (b<10&&i?b.toFixed(1):Math.round(b))+' '+u[i]};
const ago=t=>{const s=(Date.now()-Date.parse(t))/1000;if(!(s>=0))return '';const m=Math.round(s/60);return s<60?Math.round(s)+'s':s<3600?m+'m':s<86400?Math.floor(s/3600)+'h '+(m%60)+'m':Math.round(s/86400)+' days'};
const bar=f=>{f=Math.max(0,Math.min(1,f||0));return `<div class="bar"><s class="${f>.9?'hot':''}" style="width:${(f*100).toFixed(1)}%"></s></div>`};
let inv={sandboxes:[],pool:0,host:null}, live={};
const pending=new Map();   // name -> state we asked for, until the server agrees
const gw=(s,p)=>inv.domain?`http://${s.name}${p?'--'+p:''}.${inv.domain}:${inv.gateway_port}/${p?'?sb_token='+encodeURIComponent(s.token):''}`:null;
const termUrl=s=>gw(s)||`http://${location.hostname}:${s.port}/`;
// "stopped 26 minutes ago" from docker's "Exited (0) 26 minutes ago"
const stoppedFor=st=>{const m=/(\d+|an?|About an?) (second|minute|hour|day|week|month)s? ago/.exec(st||'');return m?'stopped '+m[0].replace(/^About /,'').replace(/^an? /,'1 '):'stopped'};
const isOn=s=>pending.has(s.name)?pending.get(s.name):s.state=='running';

function renderHead(){
  const h=inv.host, all=inv.sandboxes, run=all.filter(isOn).length;
  $('#headline').textContent=all.length?`${run} of ${all.length} running`:'No machines yet';
  $('#stopAll').hidden=!run;
  $('#sub').textContent=`${inv.pool} spare${inv.pool==1?'':'s'} ready · a new machine starts in about 0.1 s`;
  if(!h)return;
  const lv=Object.values(live), mem=lv.reduce((a,x)=>a+x.mem,0), memF=1-h.mem_avail/h.mem_total, diskF=1-h.disk_free/h.disk_total;
  $('#host').innerHTML=
    `<span class="${memF>.9?'hot':''}">Memory <b>${fmt(h.mem_total-h.mem_avail)}</b> / ${fmt(h.mem_total)}</span>`+
    `<span class="${h.load/h.cpus>.9?'hot':''}">Load <b>${h.load}</b> / ${h.cpus} cores</span>`+
    `<span class="${diskF>.9?'hot':''}">Disk <b>${fmt(h.disk_free)}</b> free</span>`+
    (lv.length?`<span>Machines <b>${fmt(mem)}</b></span>`:'');
  $('#foot').innerHTML=inv.ssh?`SSH: <code>ssh -p ${esc(inv.ssh.port)} -o SetEnv=SB=&lt;name&gt; ${esc(inv.ssh.user)}@${esc(location.hostname)}</code> · add keys under More → SSH`:'';
}
let keyDown=false; addEventListener('keydown',()=>keyDown=true); addEventListener('keyup',()=>{keyDown=false});
function renderRows(){
  const rows=$('#rows'), act=document.activeElement;
  // Don't rebuild under the user's hands: an open menu, a focused field, or a key mid-press
  // (a switch replaced between keydown and keyup never gets its click).
  if(keyDown||rows.querySelector('details[open]')||(rows.contains(act)&&!act.classList.contains('sw')))return;
  if(!inv.sandboxes.length){rows.innerHTML='<p class="empty">Type a name above and press Create. It takes about a tenth of a second.</p>';return}
  const focused=rows.contains(act)&&act.dataset.tg;
  rows.innerHTML=inv.sandboxes.map(s=>{const L=live['sb-'+s.name], up=s.state=='running', on=isOn(s), busy=pending.has(s.name), n=esc(s.name), na=up?'…':'—';
   const status=busy?(on?'starting…':'stopping…'):up?'up '+ago(s.started)+(L?' · '+L.pids+' processes':''):stoppedFor(s.status);
   return `<div class="row ${on?'on':'off'}" id="sb-${n}">
    <button class="sw ${busy?'busy':''}" role="switch" aria-checked="${on}" data-tg="${n}" aria-label="${n}" title="${on?'Turn off':'Turn on'}"><i></i></button>
    <div class="name"><b>${n}</b>${s.outdated?`<button class="tag" data-a="upgrade" data-n="${n}" title="Made from an older image. Recreate it from the current one (home folder kept)">old image · Upgrade</button>`:''}<small>${esc(status)}</small></div>
    <div class="figs">
     <div class="f"><span class="lbl">CPU</span>${L?`<b>${(L.cpu/s.cpus).toFixed(1)}%</b>`:`<span class="dim">${na}</span>`}<small>of ${s.cpus} vCPU</small>${L?bar(L.cpu/s.cpus/100):''}</div>
     <div class="f"><span class="lbl">Memory</span>${L?`<b>${fmt(L.mem)}</b>`:`<span class="dim">${na}</span>`}<small>of ${fmt(s.mem_limit)}</small>${L?bar(L.mem/s.mem_limit):''}</div>
     <div class="f"><span class="lbl">Disk</span><b>${fmt(s.disk_root+s.disk_home)}</b><small>${fmt(s.disk_home)} home · ${fmt(s.disk_root)} sys</small></div>
     <div class="f"><span class="lbl">Network</span>${L?`<b>${fmt(L.net_rx)} ↓</b><small>${fmt(L.net_tx)} ↑</small>`:`<span class="dim">${na}</span><small>&nbsp;</small>`}</div>
    </div>
    <div class="acts">
     ${up||inv.domain?`<a class="btn sm ${up?'go':''}" href="${esc(termUrl(s))}" target="_blank" rel="noopener" title="${up?'Open the web terminal':'Starts it, then opens the web terminal'}">Open</a>`:''}
     <button class="btn sm cp" data-copy="${esc(s.password)}" aria-label="Copy password for ${n}">Copy password</button>
     <details class="more"><summary class="btn sm" aria-label="More for ${n}">More</summary><div class="menu">
      <div class="pw"><div class="mh">${n}</div>Log in as <b>dev</b>, password<code>${esc(s.password)}</code><button class="btn sm" data-copy="${esc(s.password)}">Copy</button></div>
      ${inv.domain?`<div class="pv"><input inputmode="numeric" placeholder="port, e.g. 3000" aria-label="Preview port for ${n}"><button class="btn sm" data-pv="${n}">Preview</button></div>`:''}
      <button data-ssh="${n}">SSH</button>
      <button data-secrets="${n}">Secrets</button>
      <button data-a="rm" data-n="${n}">Remove, keep home folder</button>
      <button class="danger" data-a="purge" data-n="${n}">Delete with home folder</button>
      <button class="cancel" data-close>Cancel</button>
     </div></details>
    </div></div>`}).join('');
  if(focused){const el=rows.querySelector(`.sw[data-tg="${CSS.escape(focused)}"]`);if(el)el.focus()}
}
function render(){renderHead();renderRows()}
// The switch flips at once; the server catches up.
async function toggle(n){
  if(pending.has(n))return;
  const s=inv.sandboxes.find(x=>x.name==n); if(!s)return;
  const on=!isOn(s);   // what the switch shows, not a possibly stale server state
  pending.set(n,on); render();
  $('#msg').textContent=(on?'Starting ':'Stopping ')+n+'…';
  let t='Could not switch '+n;
  try{const r=await fetch('/api/'+(on?'start':'stop')+'/'+n,{method:'POST',headers:{'X-SB':'1'}});if(r.ok)t=n+(on?' is on':' is off')}catch(e){}
  try{await loadInv()}finally{pending.delete(n);render();$('#msg').textContent=t}
}
// navigator.clipboard only exists on HTTPS or localhost; over plain HTTP use the old way.
async function copy(t){
  try{await navigator.clipboard.writeText(t);return true}catch(e){}
  const x=document.createElement('textarea');x.value=t;x.style.position='fixed';x.style.opacity='0';
  document.body.appendChild(x);x.select();let ok=false;try{ok=document.execCommand('copy')}catch(e){}
  x.remove();return ok;
}
const post=(p,body)=>fetch(p,{method:'POST',headers:{'X-SB':'1','Content-Type':'application/json'},body:JSON.stringify(body||{})}).then(r=>r.json());
async function loadInv(){inv=await (await fetch('/api/sandboxes')).json();render()}
async function loadLive(){try{live=await (await fetch('/api/stats')).json();render()}finally{setTimeout(loadLive,3000)}}
async function act(a,n){
  document.querySelectorAll('details[open]').forEach(d=>d.open=false);
  $('#msg').textContent={create:'Creating',start:'Starting',stop:'Stopping',rm:'Removing',purge:'Deleting',upgrade:'Upgrading'}[a]+' '+n+'…';
  const j=await post('/api/'+a+'/'+n);
  $('#msg').textContent=(j.out||'').split('\n')[0]; loadInv();
}
let sshWho='';
async function openSsh(n){
  sshWho=n; $('#sshTitle').textContent='SSH into '+n; $('#sshMsg').textContent='';
  const c=inv.ssh?`ssh -p ${inv.ssh.port} -o SetEnv=SB=${n} ${inv.ssh.user}@${location.hostname}`:'';
  $('#sshHint').textContent=inv.ssh?'Logs in to '+n+' as dev, in the same tmux session as the web terminal. scp and sftp take the same -o option (scp uses -P for the port).':'SSH is off on this server: install openssh-server and restart ui.py.';
  $('#sshCmd').innerHTML=c?`<code>${esc(c)}</code><button class="btn sm" data-copy="${esc(c)}">Copy</button>`:'';
  $('#sshCmd').hidden=!c; $('#addSsh').hidden=!inv.ssh;
  const j=await (await fetch('/api/sshkeys/'+n)).json();
  $('#sshKeys').innerHTML=(j.keys||[]).map(k=>`<li><code>${esc(k)}</code><button class="btn sm" data-rmkey="${esc(k)}">Remove</button></li>`).join('')||(inv.ssh?'<li>No keys yet.</li>':'');
  if(!$('#sshdlg').open)$('#sshdlg').showModal();
}
$('#addSsh').onsubmit=async e=>{e.preventDefault();const j=await post('/api/sshkeys/'+sshWho,{key:$('#pub').value});
  await openSsh(sshWho);$('#sshMsg').textContent=(j.out||'').replace(/^sb: /,'');if(/^added/.test(j.out||''))$('#pub').value=''};
$('#sshKeys').onclick=async e=>{const k=e.target.dataset.rmkey;if(k){await post('/api/sshkeys/'+sshWho,{remove:k});openSsh(sshWho)}};
$('#sshClose').onclick=()=>$('#sshdlg').close();
let who='';
async function openSecrets(n){
  who=n; $('#dlgTitle').textContent=n=='default'?'Default secrets':'Secrets for '+n;
  $('#dlgHint').textContent=n=='default'?'Copied into every new machine as environment variables.':'Environment variables in this machine. New shells pick up changes.';
  const j=await (await fetch('/api/secrets/'+n)).json();
  $('#keys').innerHTML=(j.keys||[]).map(k=>`<li><code>${esc(k)}</code><button class="btn sm" data-del="${esc(k)}">Remove</button></li>`).join('')||'<li>None yet.</li>';
  if(!$('#dlg').open)$('#dlg').showModal();
}
$('#addKey').onsubmit=async e=>{e.preventDefault();await post('/api/secrets/'+who,{key:$('#k').value,value:$('#v').value});$('#k').value=$('#v').value='';openSecrets(who)};
$('#keys').onclick=async e=>{const k=e.target.dataset.del;if(k){await post('/api/secrets/'+who,{key:k});openSecrets(who)}};
$('#close').onclick=()=>$('#dlg').close();
$('#stopAll').onclick=async()=>{
  const on=inv.sandboxes.filter(isOn).map(s=>s.name);
  if(!on.length||!confirm('Stop all '+on.length+' running machine'+(on.length==1?'':'s')+'? Files are kept; anything running in them stops.'))return;
  on.forEach(n=>pending.set(n,false)); render(); $('#msg').textContent='Stopping '+on.length+'…';
  await Promise.all(on.map(n=>fetch('/api/stop/'+n,{method:'POST',headers:{'X-SB':'1'}}).catch(()=>{})));
  try{await loadInv()}finally{on.forEach(n=>pending.delete(n));render();$('#msg').textContent='Stopped '+on.length}
};
$('#new').onsubmit=e=>{e.preventDefault();act('create',$('#name').value);$('#name').value='';$('#name').blur()};
document.addEventListener('click',e=>{
  // close menus when clicking elsewhere
  document.querySelectorAll('details.more[open]').forEach(d=>{if(!d.contains(e.target))d.open=false});
  const b=e.target.closest('button');if(!b)return;
  if(b.dataset.tg){toggle(b.dataset.tg);return}
  if(b.hasAttribute('data-close')){b.closest('details').open=false;return}
  if(b.dataset.secrets){openSecrets(b.dataset.secrets);return}
  if(b.dataset.ssh){document.querySelectorAll('details[open]').forEach(d=>d.open=false);openSsh(b.dataset.ssh);return}
  if(b.dataset.pv){const p=b.previousElementSibling.value.trim(), s=inv.sandboxes.find(x=>x.name==b.dataset.pv);
    if(/^\d{1,5}$/.test(p))window.open(gw(s,p),'_blank','noopener');return}
  if(b.dataset.copy){copy(b.dataset.copy).then(ok=>{const t=b.textContent;if(ok){b.textContent='Copied';setTimeout(()=>b.textContent=t,1600)}else{const r=b.closest('.row'),d=r&&r.querySelector('details');if(d)d.open=true}});return}
  if(b.dataset.a=='rm'&&!confirm('Remove '+b.dataset.n+'? Its home folder is kept and comes back if you create '+b.dataset.n+' again.'))return;
  if(b.dataset.a=='purge'&&!confirm('Delete '+b.dataset.n+' and its home folder? This cannot be undone.'))return;
  if(b.dataset.a=='upgrade'&&!confirm('Recreate '+b.dataset.n+' from the current image? The home folder is kept; installed packages and the password are not.'))return;
  if(b.dataset.a)act(b.dataset.a,b.dataset.n)});
loadInv(); setInterval(loadInv,5000); loadLive();
</script></body></html>"""


def housekeeping(stop):
    """While ui.py runs: keep spares ready, stop idle sandboxes, back up home folders daily."""
    backups = os.environ.get("SB_BACKUP_DIR", "/var/lib/sb/backups")
    tick = 0
    while not stop.wait(0 if tick == 0 else 60):
        text(SB, "pool")
        if tick % 5 == 0:
            text(SB, "reap")
        try:
            newest = max((os.path.getmtime(os.path.join(backups, f)) for f in os.listdir(backups)), default=0)
        except OSError:
            newest = 0
        if time.time() - newest > 86400:
            text(SB, "backup", "--all")
        tick += 1


def die_with_parent():
    # Linux: the gateway gets SIGTERM if ui.py dies, even from kill -9.
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def start_sshd():
    """One unprivileged SSH server for all sandboxes. Each key in authorized_keys carries a
    forced command (`sb ssh-login NAME`) that decides which sandbox the login lands in."""
    sshd = shutil.which("sshd") or "/usr/sbin/sshd"
    if not os.path.exists(sshd) or SSH_PORT in ("", "0"):
        return None
    d = os.path.join(STATE, "ssh")
    os.makedirs(d, exist_ok=True)
    key = os.path.join(d, "host_ed25519." + getpass.getuser())   # sshd wants its host key private to it
    if not os.path.exists(key):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
    os.chmod(key, 0o600)
    keys = os.path.join(d, "authorized_keys")
    open(keys, "a").close()
    cfg = os.path.join(d, "sshd_config." + getpass.getuser())
    with open(cfg, "w") as f:
        f.write(f"""Port {SSH_PORT}
ListenAddress {SSH_BIND}
HostKey {key}
PidFile none
AuthorizedKeysFile {keys}
# The keys file is shared with the docker group (already root-equivalent on this host).
StrictModes no
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
AllowTcpForwarding no
AllowStreamLocalForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitUserEnvironment no
# Which sandbox: sb ssh-login reads the key that logged in, and the SB variable the client may send.
ExposeAuthInfo yes
AcceptEnv SB
Subsystem sftp internal-sftp
""")
    SSH.update(user=getpass.getuser(), port=SSH_PORT)
    return subprocess.Popen([sshd, "-D", "-e", "-f", cfg], preexec_fn=die_with_parent)


def shutdown():
    """Stop every sandbox (spares included). Their files are kept."""
    _, ids = text("docker", "ps", "-q", "--filter", "label=sb=1")
    if ids:
        print(f"stopping {len(ids.split())} sandboxes…", flush=True)
        text("docker", "stop", "-t", "5", *ids.split())


if __name__ == "__main__":
    import ctypes, signal, threading, time
    if not LOCAL_ONLY and not PASSWORD:
        sys.exit(f"refusing to listen on {BIND} without SB_UI_PASSWORD")
    server = ThreadingHTTPServer((BIND, PORT), H)
    gateway = subprocess.Popen([os.path.join(os.path.dirname(SB), "gateway.py")], preexec_fn=die_with_parent)
    sshd = start_sshd()
    stop = threading.Event()
    threading.Thread(target=housekeeping, args=(stop,), daemon=True).start()
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):   # Ctrl+C, kill, closing the terminal
        signal.signal(s, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    print(f"sb ui on http://{BIND}:{PORT}" + (" (login: admin)" if PASSWORD else "")
          + "  · Ctrl+C stops the gateway and all sandboxes", flush=True)
    print(f"sb ssh on port {SSH_PORT}: ssh -p {SSH_PORT} {SSH['user']}@<this machine>  (the key decides the sandbox)"
          if sshd else "sb ssh: off (install openssh-server to enable)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        gateway.terminate()
        if sshd:
            sshd.terminate()
        shutdown()
        print("stopped.", flush=True)
