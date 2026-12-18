# How Instabox works

sb gives each user their own private Linux computer (a *sandbox*) for coding with AI
agents like Claude Code. Many sandboxes share one physical server, each starts in about
90 ms, and an idle one uses about 20 MB of memory.

## The idea: an apartment building

| Building | sb |
|---|---|
| The building | one server |
| An apartment | a sandbox: a private Linux machine for one user |
| The walls | gVisor, which keeps apartments apart from each other and from the building |
| The furniture | the image (`Dockerfile`): Debian, services, dev tools, Node, Python, Chromium, Claude Code. Stored once, shared by every apartment |
| The storage locker | the user's home folder (`/home/dev`). Kept when the sandbox stops or is removed |
| The front door | a web terminal (ttyd) with its own address and password |

## The files

```
setup.sh           server setup; safe to re-run
Dockerfile         what every sandbox contains
systemctl-wrapper  makes Debian's service scripts work without real systemd
sb                 command-line manager: create, start, stop, remove, secrets, backups
ui.py              web dashboard and HTTP API
gateway.py         stable addresses for terminals and previews; wakes stopped sandboxes
mcp_server.py      the API as MCP tools, so agents like Claude can use sandboxes
```

**`setup.sh`** installs Docker and gVisor, creates a private network where sandboxes can't
reach each other, builds the image, writes `/etc/sb.conf`, and applies the firewall rules at
every boot. Nothing else starts by itself.

**`./ui.py`** is the on/off switch. While it runs it serves the dashboard and API, starts the
gateway, keeps spare sandboxes ready (every minute), stops idle ones (every 5 minutes) and
backs up home folders once a day. When it exits it stops the gateway and every sandbox;
their files are kept.

**`sb`** does the actual work; everything else calls it or Docker. Run `./sb` with no
arguments for the full command list.

The dashboard (port 8080) lists every sandbox with its CPU, memory, disk, network and process
count, plus host totals. Each row has an on/off switch (it flips at once; the server catches
up), Open, Copy password and a More menu (SSH keys, secrets, preview, remove, delete). Stop all
stops every running sandbox after a confirmation. The page is one file inside `ui.py`, with no
external requests. The same server is an HTTP API.

## Inside a sandbox: an OS without its own kernel

An operating system has two parts:

1. **OS files:** programs and libraries (`bash`, `git`, `node`, `python`). The sandbox has
   these: they come from the Debian image.
2. **The kernel:** the core that talks to hardware. Programs ask it for everything (open a
   file, get memory, send network data) through *system calls*.

The sandbox has no real kernel of its own. gVisor stands in for one:

```
Normal container:   program --syscall--> host's real Linux kernel        (shared: risky)

Virtual machine:    program --syscall--> its own full Linux kernel --> hypervisor --> hardware
                                          (heavy: boots a whole kernel)

gVisor (sb):        program --syscall--> gVisor "Sentry" --few safe calls--> host kernel
                                          (a kernel imitation written in Go,
                                           running as a normal program)
```

gVisor's Sentry is a program that behaves like a Linux kernel. When a program inside asks to
open a file, the Sentry handles the request itself and only makes a small, safe set of
requests to the real kernel. Inside a sandbox, `uname -r` reports `4.19.0-gvisor`.

Seen from the host, one sandbox is just a few ordinary processes:

| Process | Job |
|---|---|
| `runsc-sandbox` | the Sentry: answers every system call |
| `runsc-gofer` | file helper: opens files on the host for the sandbox |
| `containerd-shim` | Docker's small supervisor process |

**Why this design**

- **Safety:** programs inside never talk to the host kernel directly. Escaping means
  breaking gVisor first, then the host kernel.
- **Light:** no kernel to boot and no memory reserved up front, so sandboxes start fast and
  idle ones stay small.
- **Cost:** every system call takes a detour, so file-heavy work like `npm install` runs about
  1.4-1.6x slower than in a VM, according to public benchmarks. On bare metal, sb runs gVisor
  in KVM mode, which shortens that detour.

## A full Linux machine without systemd

Real systemd can't run under gVisor, so sb uses
[docker-systemctl-replacement](https://github.com/gdraheim/docker-systemctl-replacement): a
script installed as `systemctl` that reads normal service files and starts the programs
itself. To the user it behaves like a normal server:

```
sudo apt install redis-server      # installed and started
sudo systemctl enable redis-server # starts again after a restart
systemctl status redis-server
```

When a sandbox starts, `sb-init` runs `systemctl default` (start every enabled service, such
as cron), then runs the web terminal. The terminal runs inside `tmux`, so closing the tab
doesn't stop the shell or any agent running in it; reopening reattaches to the same session.

Installed software and enabled services live in the sandbox's own system layer. They survive
stop and start, but not `sb rm`. Only the home folder survives that.

## Reaching it over the network

`/etc/sb.conf` (written by `setup.sh`) decides who can connect:

- `SB_BIND=0.0.0.0` publishes each sandbox's terminal on every network interface, so
  `http://<server-ip>:<port>` works from other machines. `127.0.0.1` keeps it local.
- The dashboard listens on `SB_UI_BIND` and asks for user `admin` and `SB_UI_PASSWORD`.
  Without a password it refuses to listen anywhere but localhost. Its "Open" links use
  whatever address you opened the dashboard on.
- Everything is plain HTTP. That's fine on a home or office network; on the internet, put
  Caddy in front for HTTPS.

**DNS.** Docker normally gives containers a built-in DNS server at `127.0.0.11`, which
works through firewall rules inside the container's network. gVisor has its own network
stack and skips those rules, so lookups fail. sb mounts its own `/etc/resolv.conf` with the
servers in `SB_DNS` instead.

## The gateway: preview links and wake-on-request

`gateway.py` listens on port 8000 and routes by the address the browser asked for:

```
http://alice.<domain>:8000         -> alice's web terminal
http://alice--3000.<domain>:8000   -> whatever listens on port 3000 inside alice
```

If alice is stopped (for example by the idle check), the gateway starts her sandbox first,
which takes about 0.2 s, then connects. It passes raw TCP after reading the first request, so
WebSockets work too: the live terminal, and dev servers that reload the page on save.

The gateway reaches each sandbox by its address on the private sandbox network, so a dev
server needs no published port. Preview addresses need the sandbox's access token once
(the dashboard's Preview button adds it); the gateway then keeps it in a browser cookie.

For `alice.<domain>` to reach this machine, the name must resolve here. The default
domain is `<ip-with-dashes>.sslip.io`: a public DNS service that answers any such name with
that IP.

## Secrets, API and agents

**Secrets** such as an Anthropic key or a GitHub token are stored in the sandbox's home
folder (`~/.config/sb/env`, readable only by the user) and exported in every new shell.
Default secrets are copied into each new sandbox.

**The API** (`ui.py`) lets programs do everything the dashboard does, plus run commands and
read or write files inside a sandbox. **`mcp_server.py`** offers the same as MCP tools, so an
agent can create a sandbox, write code into it, run it, and hand you a preview link.

**Backups:** every night, each home folder is archived to `/var/lib/sb/backups` (7 kept per
sandbox), optionally uploaded with `SB_BACKUP_CMD`. `sb restore NAME FILE` puts one back.

## SSH: the key decides the flat

`ui.py` also runs one SSH server on port 2222. There is one login name for everyone (the
user running `ui.py`); what differs is the key. Each public key is saved with a note saying
"this key may only run `sb ssh-login alice`". So whoever holds Alice's key lands in Alice's
sandbox (started first if it was asleep), in the same `tmux` session as her web terminal,
and can't run anything on the host itself. `scp`, `sftp` and `rsync` go through the same
door. Port forwarding is switched off, because a forwarded port would open on the host,
not in the sandbox.

## What makes it fast and cheap

**Warm pool: instant create.** Starting a new sandbox takes about 350 ms. sb keeps a few spare
sandboxes already running (5 by default). `sb create alice` renames a spare to `sb-alice`,
which takes about 90 ms, then starts a replacement spare in the background. A returning user
whose home folder already exists gets a fresh start with their old folder attached (about
350 ms).

**Low memory.** gVisor only uses the memory that programs inside actually touch, so an idle
sandbox costs about 20 MB.

**Idle shutdown.** Every 5 minutes, `sb reap` checks each sandbox. If there has been no CPU
use and no network traffic for 30 minutes, it stops the sandbox. Files stay in the home
folder. It watches activity, not open browser tabs, so an agent working on its own isn't
stopped. Spare sandboxes are skipped.

**Limits.** Each sandbox gets at most 2 CPUs, 4 GB of RAM and 512 processes by default, so
one user can't take over the server.

## Lifecycle of a sandbox

```
sb create alice
  -> rename a spare to sb-alice                     (~90 ms)
  -> print http://127.0.0.1:<port>  user: dev  pass: <random>
  -> start a replacement spare in the background

Alice opens the address -> a terminal inside her sandbox -> runs `claude`

30 minutes with no activity -> sb reap stops it; her files stay
sb start alice              -> running again, same files
sb rm alice                 -> sandbox removed; home folder kept and reattached on next create
```

## Where things are stored

| What | Where |
|---|---|
| Shared image | Docker image `sb-image`, stored once |
| Each sandbox's system changes | Docker's copy-on-write layer for that container (gVisor runs with `--overlay2=none`; its default would keep these in a layer that is lost on restart) |
| Each user's home folder | Docker volume mounted at `/home/dev` |
| sb's own bookkeeping | `/var/lib/sb` (idle timers, locks, which home folder belongs to whom, DNS file) |
| Site config | `/etc/sb.conf` |
| Secrets | `~/.config/sb/env` in each home folder; defaults in `/var/lib/sb/secrets.env` |
| Backups | `/var/lib/sb/backups` |
| Background job log | `/var/log/sb.log` |

## Current limits

- Plain HTTP. Before going on the internet it needs HTTPS (Caddy in front, with a real
  domain) and real user accounts instead of one admin password.
- Home folders and system layers have no size limit (needs an XFS disk with quotas).
- No Docker inside a sandbox and no SSH access; a microVM tier would add both.
- One server only.

## Swapping the isolation

`SB_RUNTIME` chooses the Docker runtime: `runsc` (gVisor, default), `runc` (plain container,
for laptops without gVisor), or a Kata Containers runtime for a full microVM per sandbox.
