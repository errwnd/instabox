#!/usr/bin/env python3
"""sb gateway: stable addresses for every sandbox, and wake-on-request. Stdlib only.

    http://NAME.<SB_DOMAIN>:8000/          the sandbox's web terminal (ttyd login)
    http://NAME--3000.<SB_DOMAIN>:8000/    whatever listens on port 3000 inside it

A stopped sandbox is started when its address is opened. Preview addresses need the
sandbox's token once (?sb_token=..., the dashboard's links include it); it is then kept
in a cookie. Works at the TCP level, so WebSockets (terminal, live reload) pass through.

SB_DOMAIN: a wildcard DNS name pointing at this machine, e.g. 192-168-1-97.sslip.io,
or "localhost" (*.localhost resolves to this machine in browsers, nowhere else).
"""
import asyncio, hmac, json, os, re, subprocess, time
from urllib.parse import parse_qsl, urlencode

try:
    for line in open("/etc/sb.conf"):
        k, sep, v = line.strip().partition("=")
        if sep and not k.startswith("#"):
            os.environ.setdefault(k, v.strip().strip('"'))
except OSError:
    pass

DOMAIN = os.environ.get("SB_DOMAIN", "localhost").lower()
BIND = os.environ.get("SB_GATEWAY_BIND", "0.0.0.0")
PORT = int(os.environ.get("SB_GATEWAY_PORT", "8000"))
HOST_RE = re.compile(r"^([a-z0-9](?:[a-z0-9]|-(?!-))*?)(?:--(\d{1,5}))?\." + re.escape(DOMAIN) + r"(?::\d+)?$")
TERMINAL = 7681


def inspect(name):
    r = subprocess.run(["docker", "inspect", f"sb-{name}"], capture_output=True, text=True)
    if r.returncode:
        return None
    c = json.loads(r.stdout)[0]
    nets = c["NetworkSettings"]["Networks"]
    return dict(running=c["State"]["Running"], token=(c["Config"]["Labels"] or {}).get("sb.token", ""),
                ip=next((n["IPAddress"] for n in nets.values() if n.get("IPAddress")), ""))


async def wake(name, port):
    """Start a stopped sandbox and wait until the port accepts connections."""
    info = await asyncio.to_thread(inspect, name)
    if not info:
        return None, "no such sandbox"
    if not info["running"]:
        await asyncio.to_thread(subprocess.run, ["docker", "start", f"sb-{name}"], capture_output=True)
    deadline = time.monotonic() + (20 if not info["running"] else 2)
    while True:
        info = await asyncio.to_thread(inspect, name) if not info["ip"] else info
        if info["ip"]:
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(info["ip"], port), 1)
                w.close()
                return info, None
            except (OSError, asyncio.TimeoutError):
                pass
        if time.monotonic() > deadline:
            return info, f"nothing is listening on port {port} in {name}"
        await asyncio.sleep(0.2)
        info = await asyncio.to_thread(inspect, name)


def reply(w, code, text, headers=()):
    body = text.encode()
    w.write(f"HTTP/1.1 {code}\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n".encode()
            + "".join(f"{h}\r\n" for h in headers).encode() + b"\r\n" + body)


async def pipe(r, w):
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except (OSError, asyncio.IncompleteReadError):
        pass
    finally:
        w.close()


async def handle(cr, cw):
    try:
        head = await asyncio.wait_for(cr.readuntil(b"\r\n\r\n"), 15)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, OSError):
        cw.close()
        return
    lines = head.decode("latin-1").split("\r\n")
    method, target, *_ = lines[0].split(" ") + ["", ""]
    hdrs = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:] if l)}
    m = HOST_RE.match(hdrs.get("host", "").lower())
    if not m:
        reply(cw, "404 Not Found", f"Use NAME.{DOMAIN} or NAME--PORT.{DOMAIN}\n")
        return await cw.drain()
    name, port = m[1], int(m[2] or TERMINAL)

    if m[2]:  # preview: token once in the URL, then a cookie
        path, _, query = target.partition("?")
        params = parse_qsl(query, keep_blank_values=True)
        given = dict(params).get("sb_token")
        cookie = re.search(r"(?:^|;\s*)sb_token=([^;]+)", hdrs.get("cookie", ""))
        info = await asyncio.to_thread(inspect, name)
        token = info["token"] if info else ""
        if given is not None:
            if not token or not hmac.compare_digest(given, token):
                reply(cw, "403 Forbidden", "Wrong preview token.\n")
                return await cw.drain()
            rest = urlencode([(k, v) for k, v in params if k != "sb_token"])
            reply(cw, "302 Found", "", [f"Location: {path}{'?' + rest if rest else ''}",
                                        f"Set-Cookie: sb_token={token}; Path=/; HttpOnly; SameSite=Lax"])
            return await cw.drain()
        if not token or not cookie or not hmac.compare_digest(cookie[1], token):
            reply(cw, "401 Unauthorized", "Open this preview from the sb dashboard (its link carries the token).\n")
            return await cw.drain()

    info, err = await wake(name, port)
    if err:
        reply(cw, "502 Bad Gateway", err + "\n")
        return await cw.drain()
    try:
        br, bw = await asyncio.open_connection(info["ip"], port)
    except OSError as e:
        reply(cw, "502 Bad Gateway", f"{e}\n")
        return await cw.drain()
    # ponytail: the first request's Host picks the backend for the whole connection;
    # browsers don't reuse one connection across hostnames, so that's fine in practice.
    bw.write(head)
    await asyncio.gather(pipe(cr, bw), pipe(br, cw))


async def main():
    server = await asyncio.start_server(handle, BIND, PORT, limit=1 << 16)
    print(f"sb gateway on {BIND}:{PORT}, addresses NAME.{DOMAIN} and NAME--PORT.{DOMAIN}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
