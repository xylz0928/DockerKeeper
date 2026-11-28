<div align="center">

# DockerKeeper

**Self-hosted multi-node Docker backup panel** — incremental pull · local packing · ship changed only · integrity self-healing

[![version](https://img.shields.io/badge/version-1.9.4-blue?style=flat-square)](https://github.com/xylz0928/DockerKeeper)
[![license](https://img.shields.io/badge/license--Apache%202.0-green?style=flat-square)](LICENSE)

[中文](README.md) | **English**

</div>

---

## 🎯 Who is this for

**DockerKeeper targets individuals and small teams self-hosting Docker** — if any line below sounds like you, this is built for you:

- You run **1–N Docker hosts at home or in the lab** (an All-in-One box, a NUC beside the router, a couple of small cloud VMs) and stacks keep piling up;
- Backups are still **ad-hoc shell scripts** or "tar it when I remember" — no single place to see what is protected;
- Your destination is a **NAS over SMB / NFS / rsync / SSH**, and you want *changed-only* transfers instead of burning link and disk on unchanged data;
- You want a **plain answer to "did last night's backup actually run?"**, with mail/DingTalk the moment something fails.

> Not for: enterprise continuous data protection (CDP / second-level snapshots / DR orchestration) — that is storage-vendor territory. This tool does **auditable container-data backup for individuals and small teams**.

## 🤔 What problem does it solve

Four complaints from exactly that audience:

1. **Scattered scripts, one change breaks three** — volumes, host folders, compose files and databases each get their own script, and there is no single backup surface;
2. **Silent failures** — a half-written file sits on the destination and is counted as "backed up" until restore day;
3. **No answer to "did it succeed?"** — which source failed, which run never finished: you find out only when you need the data;
4. **Destinations only grow** — expired archives never expire, and the disk fills up quietly.

DockerKeeper collapses all four into **one pipeline and one panel**: every host in one place, ship only what changed, integrity reconciled against recorded fingerprints, three-color run status, start/finish log pairing that exposes killed runs, and notifications straight to your phone.

## ✨ Main features

**Transfers that stay boring** — `source → incremental pull into a local mirror → pack → ship only changed tasks`. Every successful ship records `{signature, filename, byte-size}` and the remote is reconciled by byte-size before skipping, so truncated or corrupted files are re-shipped next run; retention really deletes by age while **the newest file per directory is never touched**.

**Every shape, one tool** — sources: SSH (true incremental) / Docker Socket / Portainer; tasks: volumes (incl. anonymous) · host folders · compose (raw yml) · DB dumps (raw sql, auto-detected across mysql/mariadb/postgres); destinations: local · CIFS/NFS mount · pure-SSH pipe · both rsync channels.

**Schedule & status you can trust** — cron presets (15 min → monthly); status lights roll up per stack, container and **source chip**.

**Execution you can watch** — overall bar plus sub-stages (pull/dump/pack/ship: bytes · percent · speed) visible from any browser; **structured logs** (code + args stored, rendered in your UI language, bilingual module filter) with multi-dimension filters and auto-refresh; **start/finish line pairing** that makes a killed run obvious; manual cancel keeps finished progress and reports how many tasks never ran; per-task archive history with sizes.

**Notifications that reach you** — email or DingTalk (single channel), environment-first with locked fields; **notification language is independent of the UI language** (`NOTIFY_LANG`, defaults to English when unset, locking the capsule); pushes stay brief (overview + failure reasons only, conveyed by ✅/♻️/🟡/❌ — details live on the web), the full report lists every task result and truncates gracefully; manual cancel notifies too.

## 🖼 Screenshots

**Sources**

<img src="https://raw.githubusercontent.com/xylz0928/ReadmeContents/main/DockerKeeper/DockerKeeper_Sources_EN.png" width="100%" alt="Sources">

**Containers**

<img src="https://raw.githubusercontent.com/xylz0928/ReadmeContents/main/DockerKeeper/DockerKeeper_Containers_EN.png" width="100%" alt="Containers">

**Plans**

<img src="https://raw.githubusercontent.com/xylz0928/ReadmeContents/main/DockerKeeper/DockerKeeper_Plans_EN.png" width="100%" alt="Plans">

---
## 🚀 Quick start

```bash
# 1) Pull the published image (built automatically by this repo's GitHub Actions — no local build needed)
docker pull ghcr.io/xylz0928/dockerkeeper:1.9.4

# 2) Start it with the minimal example below
docker compose up -d
```

> **Optional: manage it under Portainer** — `./scripts/portainer-deploy.sh` (needs `PORTAINER_URL` / `PORTAINER_TOKEN`). On upgrade it reads your CURRENT stack file from Portainer verbatim and only updates the image tag — your edits are never overwritten.

### 📄 Minimal runnable example

Copy, adjust the tag:

```yaml
services:
  dockerkeeper:
    image: ghcr.io/xylz0928/dockerkeeper:1.9.4   # pick the version you want
    container_name: dockerkeeper
    restart: unless-stopped
    expose:
      - "8080"                                   # no published ports; front it with a reverse proxy
    environment:
      TZ: Asia/Shanghai
    volumes:
      - dockerkeeper-config:/data                # config, encrypted secrets, logs, master key
      - dockerkeeper-mirror:/opt/mirror          # unpacked mirror used for incremental compare
      - /root/.ssh:/root/.ssh:ro                 # required for SSH sources/destinations
    networks:
      - webs

volumes:
  dockerkeeper-config:
  dockerkeeper-mirror:

networks:
  webs:
    external: true    # first: docker network create webs (for your proxy; drop both networks blocks to use the default network)
```

### ⚙️ Advanced options (enable as needed)

| Option | Description |
|--------|-------------|
| `image: ...:${DK_IMAGE_TAG}` | Deploy-script mode: the tag comes from `VERSION`, so a version bump recreates the container (a pinned tag means editing it by hand) |
| `ports:` (commented out) | Nothing is published by default; uncomment for temporary direct debugging on `host:8099` |
| `- /var/run/docker.sock:...` | Only needed for the "local Docker Socket" source node; remove otherwise for a smaller attack surface |
| `cap_add: SYS_ADMIN / DAC_READ_SEARCH` | Required only for `local_mount` (CIFS/NFS) destinations; delete both lines for pure-rsync/local-path setups |
| `security_opt: apparmor=unconfined` | Needed for in-container mounts; same as above — remove when not using local_mount |
| `SECRET_KEY` | Auto-generates `/data/.master.key` when omitted; keep that file separately if you back up the config volume |
| Fixed `ipv4_address` | Useful when a proxy caches DNS until reload (a recreated container changes its IP → 502); add it under `networks.webs` yourself |
| Mirror volume on a bigger disk | Expand `volumes.dockerkeeper-mirror` with `driver: local + driver_opts` (bind to an already-mounted host path; `device` must exist beforehand) |
| Notification env vars | See the table below; env values win over in-system settings and grey out the corresponding fields |

## 🔔 Notification environment variables (optional; in-system settings are the fallback)

| Variable | Description |
|----------|-------------|
| `NOTIFY_CHANNEL` | `email` / `dingtalk`; omitted = auto (email params win when both set) |
| `NOTIFY_MODE` | `fail_only` (default) / `always` |
| `NOTIFY_LANG` | Notification language `zh-CN` / `en-US` (defaults to English); locks the capsule in the notify page when set |
| `NOTIFY_EMAIL_HOST/PORT/USER/PASSWORD/FROM/TO/SSL` | SMTP settings; the password never leaves the server |
| `NOTIFY_DINGTALK_WEBHOOK/SECRET` | Group bot webhook + sign secret (standard Base64 + full URL-encoding) |

> Environment values take priority and are shown locked/greyed in the UI. DingTalk limits bots to 20 msg/min (10-min rate-limit beyond); this tool sends one message per run.

## 📐 Architecture notes (FAQ)

- **Restore is manual** (the tool focuses on backup): untar / rsync back to the original path, replay compose with `docker compose up -d`, import dumps directly.
- **Missed schedule windows are not back-filled**; the service waits for the next tick (start/finish log lines let you audit interruptions).
- **SSH host key changed** (e.g., NAS reinstalled): remove the stale entry from `/data/known_hosts`.
- **Pure-SSH channel shows packing and shipping merged** (one pipe, no intermediate artifact); rsync channels show both stages with exact percentages.
- **Do not back up DockerKeeper's own config volume**: it holds encrypted credentials whose master key lives in the same volume — restore elsewhere cannot decrypt (the UI warns on save).
- **Secret management**: all passwords/keys are encrypted under `/data`; the API only reports whether one is configured.

## 🤝 Contributions welcome

DockerKeeper is evolving fast — **you are very welcome to join in**:

- 🐛 **Bug reports**: open an [Issue](https://github.com/xylz0928/DockerKeeper/issues) with your setup (source/destination types, version) and the relevant log screenshots — it halves the back-and-forth;
- 💡 **Ideas**: new source or destination types, notification channels, UI improvements — open an Issue and let's discuss;
- 🔀 **Pull requests**: please open an Issue first to align on the approach; code, docs, translations and compose examples are all welcome;
- 🌟 **A star**: if it saved you backup headaches, a star is the biggest encouragement.

---

## 🍡赏我一把 Token
**制作不易，感谢支持**
![赞赠](https://raw.githubusercontent.com/zzsj0928/ReadmeContents/master/general/donate-zed.jpg)
