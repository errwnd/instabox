# Instabox

Gives each AI agent its own safe Linux computer: instant gVisor sandboxes, managed with the `sb` command.

One isolated Linux machine per user, packed densely on one server. Each one is a Docker
container running under gVisor (`runsc`): Debian with services (`systemctl`), cron, sudo,
Node 24, Python + uv, build tools, headless Chromium, Claude Code, and a web terminal that
keeps running when the tab closes. Home directories persist and idle machines stop
automatically.

How it works, in plain terms: [HOW_IT_WORKS.md](HOW_IT_WORKS.md).

## Quick start (on the server)

    ./setup.sh             # once: docker, gVisor, network, firewall, image
    ./ui.py                # runs everything; Ctrl+C stops the gateway and all sandboxes
    ./sb create alice      # prints the terminal address + password

Nothing runs in the background except while `./ui.py` is running: it serves the
dashboard, starts the gateway, keeps spares ready, stops idle sandboxes and makes
backups. When it exits (Ctrl+C, `kill`, closing the terminal) it stops the gateway and
every sandbox; files are kept. Only the firewall rules are applied at boot.
`setup.sh` is safe to re-run; it applies image and config changes. It prints the
dashboard address; the password is in `/etc/sb.conf` (`grep PASSWORD /etc/sb.conf`).

On a laptop without gVisor: `docker network create sb-net && docker build -t sb-image . && SB_RUNTIME=runc ./sb create me`.

## Commands

    sb create NAME [IMAGE]        new sandbox (~0.1 s from the warm pool)
    sb start | stop NAME
    sb rm NAME                    remove, keep the home folder (reattached on next create)
    sb purge NAME                 remove including the home folder
    sb upgrade NAME               recreate with the current image/config, same home folder
    sb url NAME | sb ls
    sb secret NAME set KEY VALUE | rm KEY | ls       env vars in the sandbox's shells
    sb secret default set KEY VALUE | rm KEY | ls    copied into every new sandbox
    sb backup NAME | --all        home folder archive (daily --all while ui.py runs)
    sb ssh-key NAME add 'PUBKEY' | rm FINGERPRINT | ls    who can ssh into NAME
    sb restore NAME FILE
    sb pool | repool | reap | firewall               maintenance

## Addresses

| | |
|---|---|
| Dashboard | `http://<server>:8080` (user `admin`) |
| Terminal | `http://NAME.<SB_DOMAIN>:8000`, or the direct port `sb url` prints |
| Preview of a dev server | `http://NAME--3000.<SB_DOMAIN>:8000` (the dashboard's Preview button adds the access token) |

The gateway (port 8000) **starts a stopped sandbox** when its address is opened. The
default `SB_DOMAIN` is `<ip-with-dashes>.sslip.io`, a public DNS service that resolves
any such name to that IP. Use your own wildcard DNS name instead if you have one.

## SSH

    ssh -p 2222 <user running ui.py>@<server>          # lands in your sandbox's tmux session
    ssh -p 2222 <user>@<server> -- npm test            # run one command
    scp -P 2222 file <user>@<server>:                  # scp, sftp and rsync work too

`ui.py` runs one SSH server (as the user running it, port `SB_SSH_PORT`) for every
sandbox. Each public key is stored with a forced command, so **the key decides where you
land**; the login name is always the same. If one key was added to several sandboxes,
pick one per connection:

    ssh -t -p 2222 <user>@<server> alice                # by name (as the first word)
    ssh -p 2222 -o SetEnv=SB=alice <user>@<server>      # or with SB (works for scp/sftp/rsync too)
 Add keys from the
dashboard (More > SSH) or with `sb ssh-key`. Port forwarding is off, so VS Code Remote-SSH
doesn't work yet; that needs an SSH server inside each sandbox (sshpiper in front).

## API and MCP

The dashboard is also an HTTP API (basic auth `admin:<password>`; write requests need the
header `X-SB: 1`): list, create/start/stop/rm/purge/upgrade, run a command, read and write
files, manage secrets. See the top of `ui.py`.

`mcp_server.py` exposes it as MCP tools (`create_sandbox`, `run_command`, `read_file`,
`write_file`, `preview_url`, ...), so Claude can create and use sandboxes:

    claude mcp add sb -- /path/to/mcp_server.py      # SB_URL=http://<server>:8080 if remote

## Config

`setup.sh` creates `/etc/sb.conf` and adds missing keys on each run. Edit it and re-run
`setup.sh`. Values there win over environment variables.

| var | default | |
|---|---|---|
| `SB_RUNTIME` | `runsc` | any Docker runtime: `runc`, `runsc`, a Kata runtime |
| `SB_CPUS` / `SB_MEM` / `SB_PIDS` | `2` / `4g` / `512` | per-sandbox caps |
| `SB_DISK` | unset | system-layer cap; needs overlay2 on XFS with `pquota` |
| `SB_BIND` | `0.0.0.0` | where direct terminal ports listen; `127.0.0.1` = this machine only |
| `SB_HOST` | first IP | address printed in direct URLs |
| `SB_DNS` | `1.1.1.1 8.8.8.8` | DNS servers for sandboxes (gVisor can't use Docker's built-in DNS) |
| `SB_UI_BIND` / `SB_UI_PORT` / `SB_UI_PASSWORD` | `0.0.0.0` / `8080` / random | dashboard and API |
| `SB_DOMAIN` | `<ip>.sslip.io` | gateway addresses |
| `SB_GATEWAY_BIND` / `SB_GATEWAY_PORT` | `0.0.0.0` / `8000` | gateway |
| `SB_SSH_PORT` / `SB_SSH_BIND` | `2222` / `0.0.0.0` | SSH into sandboxes; empty port = off |
| `SB_POOL` | `5` | warm sandboxes kept running |
| `SB_IDLE_MIN` | `30` | stop after this many minutes with no CPU/network activity |
| `SB_BACKUP_DIR` / `SB_BACKUP_KEEP` | `/var/lib/sb/backups` / `7` | backups kept per sandbox |
| `SB_BACKUP_CMD` | unset | upload after each backup, `{}` = archive, e.g. `rclone copy {} s3:bucket/sb` |

## What you get

- **Isolation:** gVisor user-space kernel; sandboxes can't reach each other (`icc=false`).
- **Egress:** SMTP (port 25) and the cloud metadata IP are blocked, re-applied at boot by `sb-firewall.service`.
- **Storage:** the image is shared by every sandbox. Each sandbox stores only its own changes, plus its own home volume.
- **Instant create:** a warm pool of running sandboxes. `create` renames one (milliseconds), then refills the pool in the background.
- **A real Linux machine:** `sudo apt install postgresql` starts it and it comes back after a restart, through [docker-systemctl-replacement](https://github.com/gdraheim/docker-systemctl-replacement) (EUPL-1.2) and `systemctl-wrapper`, since real systemd can't run under gVisor. Cron runs too.
- **Agents survive a closed tab:** the terminal runs inside `tmux`; reopening reattaches.
- **Preview links and wake-on-request** through the gateway.
- **Secrets:** per sandbox or as defaults for new ones, exported in login shells.
- **Backups:** daily archives of every home folder while `ui.py` runs, optional upload.
- **Dashboard:** one list of machines with live CPU, memory, disk and network; an on/off
  switch per machine and a Stop all button; Upgrade for old images, secrets, SSH keys,
  previews. Works on phones too (the More menu becomes a bottom sheet).
- **gVisor tuning:** the KVM platform on bare metal (needs `/dev/kvm`), systrap otherwise.
- **Idle shutdown:** based on activity, not open browser tabs, so a long agent run isn't killed.

## Not here yet

HTTPS (needs a domain; put Caddy in front of the dashboard and gateway), user accounts,
billing, disk quotas (needs XFS), Docker inside a sandbox, a microVM tier, and more than
one server.

Pending: **SSH option 2**, a real `sshd` inside each sandbox (port 22022)
so VS Code Remote-SSH and port forwarding work. Today's SSH is one host server with a
forced command per key, which covers shells, commands, scp, sftp and rsync only.

## Firecracker

`SB_RUNTIME` is the swap point. Kata Containers registers as a Docker runtime, so that
gives you a microVM per sandbox and Docker can run inside it. Firecracker under Kata
needs the devmapper snapshotter, which takes more setup than one flag. If microVMs become
the main path, build on one of the projects below instead of extending this script.

## Prior art (checked Dec 2026)

| project | isolation | license | notes |
|---|---|---|---|
| [kubernetes-sigs/agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox) | gVisor/Kata via RuntimeClass | Apache-2.0 | the natural "path to scale" |
| [microsandbox](https://github.com/superradcompany/microsandbox) | microVM (libkrun) | Apache-2.0 | local-first library, very active |
| [E2B infra](https://github.com/e2b-dev/infra) | Firecracker | Apache-2.0 | heavy to self-host |
| [sandboxd](https://github.com/tastyeffectco/sandboxd) | per-user env | MIT | closest product overlap: app builder with agents |
| [arrakis](https://github.com/abshkbh/arrakis) | microVM (cloud-hypervisor) | AGPL-3.0 | quiet since mid-2025 |
| [pyro](https://github.com/danievanzyl/pyro) | Firecracker | MIT | tiny, new |
| [isobox](https://github.com/siinghd/isobox) | gVisor | unclear | tiny, new |
| Coder, Daytona | Docker/VM | AGPL-3.0 | full workspaces; AGPL matters if you host it |
