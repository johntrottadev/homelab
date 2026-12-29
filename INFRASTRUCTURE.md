# Homelab Infrastructure

## Backup Strategy — Layered Redundancy

```mermaid
flowchart TB
    subgraph PVE["PVE Cluster (3 hosts)"]
        direction LR
        __PVE-NODE-1__[__PVE-NODE-1__<br/>__LAN-IP__]
        __PVE-NODE-2__[__PVE-NODE-2__<br/>__LAN-IP__]
        __PVE-NODE-3__[__PVE-NODE-3__<br/>__LAN-IP__]
    end

    subgraph VMs["VMs on PVE"]
        direction LR
        backup-host[PBS VM]
        k3s[k3s VMs<br/>k3s-ctl-1/02/03<br/>k3s-wkr-1/02/03]
        other[Docker hosts<br/>docker-1 / docker-2 / docker-3<br/>+ pihole, tailscale exits, ...]
    end

    subgraph K8s["k3s Applications"]
        pods[App Pods<br/>paperless, n8n, jellyfin,<br/>hoarder, vaultwarden, ...]
    end

    storage[(Synology NAS<br/>storage.<your-domain>)]
    pbsdisk[(PBS datastores<br/>main + archive: 2× 2TB USB SSD<br/>+ S3-backed backup-host)]
    wasabi[(Wasabi S3)]

    PVE --> VMs
    VMs -->|Proxmox VM backup| backup-host
    backup-host --> pbsdisk
    pods -->|PVC → NFS mount| storage
    storage -.->|Hyper Backup nightly<br/>file-level| wasabi
    pods -->|Velero + Kopia<br/>overnight| wasabi
    other -->|per-host Kopia<br/>staggered| wasabi

    classDef planned stroke-dasharray: 5 5,stroke:#999,color:#666;
```

### Layer 1 — VM-level (Proxmox Backup Server)

| What | Covers | Target | Status |
|---|---|---|---|
| PBS VM (106, on __PVE-NODE-1__) | All VMs + LXCs, plus __PVE-NODE-1__/2/3 host configs | `main` → synced to `archive`, plus the S3-backed `backup-host` datastore | ✓ (`archive` was 91.7% full on 2026-12-16; retention cut, see below) |

PVE job `backup-47f9bbe5-c567` backs up **all guests nightly at 20:00 local** (snapshot mode, zstd) to the PVE storage `backup-host` → datastore `main`. The PVE storage is `prune-backups keep-all=1`, so **all retention lives on the PBS side**.

| Datastore | Media | Fed by | Prune job (local time, America/New_York) | GC | Verify |
|---|---|---|---|---|---|
| `main` (1.77 TB) | 2 TB USB SSD (CT2000MX500, `scsi3`) | PVE job, 20:00 | `p-main` 23:00: 6 hourly / 14 daily / 8 weekly / 6 monthly | 12:00 | `v-main` 05:00, re-verify after 7d |
| `archive` (1.77 TB) | 2 TB USB SSD (CT2000MX500, `scsi4`) | `s-main-to-archive` 06:00 (no remove-vanished) | `p-archive` 07:00: **7 daily / 8 weekly / 12 monthly** (was 30/12/12 until 2026-12-16) | every 12h | `v-archive` 09:30, re-verify after 30d |
| `backup-host` (Wasabi bucket, 128 GB cache disk `scsi5`) | S3 | `s-main-to-s3` 00:00, newest snapshot per guest only | `p-s3` Mon 08:00: 13 weekly / 12 monthly / 3 yearly (nothing pruned before Wasabi's 90-day minimum) | Sun 05:00 | `v-s3` Sat 10:00, re-verify after 90d (added 2026-12-16) |

**2026-12-16 retention change.** `archive` was at 91.7% and growing about 12 GB/day, because its 12 monthlies are still accumulating since the September rebuild. The daily/weekly cut pruned about 533 of 919 snapshots. Freed chunks only go once they're 24 h older than the last GC mark, so the space comes back from roughly 2026-12-17 midday. Watch the monthly build-up: if usage passes 85% again, cut `archive` to 6 monthly. `backup-host` on S3 already keeps the long history.

**Protected anchors (prune never removes these).** On `archive`: every guest's 2026-12-05 01:00 UTC snapshot, the last before the 12-05 power loss, all verified OK. On `backup-host` (S3): each guest's newest snapshot before that power loss (2026-12-05 or 2026-11-30). Unprotect them in the UI only when a newer known-good anchor is protected.

**Who can delete.** `pve@backup-host` and the `admin@backup-host!hostbackup` token have `DatastoreBackup` on `/datastore/main` only, so a compromised PVE host can write backups but not prune or delete them. `admin@backup-host` (Admin on `/`) is the only deleting identity. Keep its password off the PVE hosts. Object lock on the Wasabi bucket has **not** been checked.

Both USB SSDs sit in **one enclosure on __PVE-NODE-1__**. They protect against a single disk failing, not against losing __PVE-NODE-1__ or the enclosure. Only the S3-backed `backup-host` datastore survives that. `backup-host-vm-prep` moves VM 106 to whichever node the enclosure is plugged into (runbook: `wiki/topics/homelab/proxmox-ha-zfs-replication.md`). Since 2026-12-16 it waits up to 240 s for corosync quorum before starting the VM.

### Layer 2 — Filesystem-level (Synology Hyper Backup)

| What | Covers | Target | Status |
|---|---|---|---|
| Synology Hyper Backup | All NFS shares on NAS — `/volume1/kub/homelab/*`, `/volume1/kubdbs/*`, `/volume1/storage/media/*` | Wasabi S3 | ✓ Nightly |
| TrueNAS config exports | /volume1/storage/backups/truenas-config/ (weekly tarball: config db + secret seed) | Wasabi S3 (via same Hyper Backup task) | ✓ Weekly |

Every k3s PVC is backed by an NFS path on the NAS, so this layer catches all application data at rest.

### Layer 3 — Pod-level (Velero + Kopia)

| What | Covers | Target | Status |
|---|---|---|---|
| Velero with Kopia node-agent | App manifests + PVC data per namespace, app-consistent via hooks | Wasabi S3 | ✓ Active |

Enables per-app point-in-time restore through `velero restore create`. Replaces Kasten K10 (removed due to GSB license gate in v7.x). **This is now the sole offsite copy of in-cluster (Longhorn) volume data** — the redundant Longhorn→Wasabi block-level backup was dropped 2026-07-04 (consolidated here). Schedules run in the overnight window (see "Backup scheduling" below): `daily-apps` 09:00 UTC every day (TTL 2136h ≈ 89d) and `monthly-apps` 10:00 UTC on the 1st (TTL 365d). `weekly-apps` was removed in 2026-11 because the 89-day daily retention covers it. Both schedules list their namespaces explicitly (`includedNamespaces`), so **a new app is not backed up until it's added to both schedule files**.

### Layer 4 — In-cluster snapshots (Longhorn, local only)

| What | Covers | Target | Status |
|---|---|---|---|
| Longhorn `snapshot-6h` recurring job | All Longhorn volumes | In-cluster (no offsite) | ✓ Every 6h |

Fast in-cluster restore points. Longhorn's own Wasabi backup (`backup-daily`) was **removed** — offsite for this data is Layer 3 (Velero+Kopia).

> **Removed 2026-07-04 — `nextcloud-rclone-wasabi` object mirror.** Ran every 15 min, 24/7, with no bandwidth cap and saturated the home uplink during the day. Nextcloud itself was removed on 2026-09-05. Its last copies are the Velero `monthly-apps` backups of 2026-08-01 and 2026-09-01 (they expire 2027-08/09) and the NAS directory `/volume1/kub/homelab/nextcloud` (2.5 GB).

### Layer 5 — Docker-host & single-purpose VM Kopia repos

| What | Covers | Target | Status |
|---|---|---|---|
| docker-1 / docker-2 / docker-3 Kopia | Each host's docker volumes + Komodo stacks + local bind-mount data (dynamic discovery) | `s3://<your-s3-bucket>/dock/dock{1,2,3}/` (per-host prefix) | ✓ Daily, staggered 06:30 / 07:00 / 07:30 UTC |
| app-vm Kopia | `/opt/app-vm/configs`, `/opt/app-vm/PASTES`, `/opt/app-vm/DATA_KVROCKS` | `s3://<your-s3-bucket>/vm/app-vm/` | ✓ Daily |

The three **Komodo-managed** docker hosts (docker-1, docker-2, docker-3 — docker-3 also runs the Komodo Core) each run a systemd `kopia-backup.timer`. As of 2026-07-04 the source list is **dynamic**: `/usr/local/bin/kopia-sources.sh` enumerates every running container's local volumes + bind mounts, excludes NAS-CIFS (covered by Layer 2) and ephemeral paths, so **new containers are backed up automatically** with no config edits. Read-only browse UIs at `https://kopia-<host>.<your-domain>`.

Layer 2/3 require Postgres + cluster to make sense of restored bytes. Layer 5 repos are **standalone-restorable**. (The former nextcloud object mirror added 2026-05-04 with the filesystem-primary cutover is retired — see the removal note above.)

### Backup scheduling (home uplink)

All offsite (Wasabi) jobs are **sequenced one-at-a-time in a 00:00–06:00 EDT window** so nothing overlaps the upload:

| Local (EDT) | UTC | Job |
|---|---|---|
| 12:00 AM | 04:00 | Synology Hyper Backup → Wasabi (Layer 2, external anchor) |
| 5:00 AM | 09:00 | Velero `daily-apps` |
| 6:00 AM 1st | 10:00 | Velero `monthly-apps` |
| 2:30 / 3:00 / 3:30 AM | 06:30 / 07:00 / 07:30 | docker-1 / docker-2 / docker-3 Kopia |

Local times are EDT; subtract an hour in winter (EST), because the cron schedules are in UTC. Not in this table because it stays on the LAN: the PVE → PBS `main` job at 20:00 local and the `main` → `archive` sync at 06:00.

## Component Inventory

### Hypervisors
- **PVE cluster**: __PVE-NODE-1__/__PVE-NODE-2__/__PVE-NODE-3__ @ <your-hv-subnet>.10-12 (example: __LAN-IP__) (Proxmox VE 8.4)

### VMs
- **PBS**: Proxmox Backup Server — sink for all VM backups
- **k3s control plane** (v1.35.3+k3s1, embedded etcd, 3/3 quorum — one server per PVE host): k3s-ctl-1 @ <your-svc-subnet>.140, k3s-ctl-2 @ <your-svc-subnet>.141, k3s-ctl-3 @ <your-svc-subnet>.142. Control-plane API VIP <your-svc-subnet>.146 (kube-vip).
- **k3s workers**: k3s-wkr-1 @ <your-svc-subnet>.143, k3s-wkr-2 @ <your-svc-subnet>.144, k3s-wkr-3 @ <your-svc-subnet>.145. Traefik LoadBalancer VIP <your-svc-subnet>.147 (kube-vip). Storage: Longhorn (replica-3 on the workers) + Synology NFS.
- **Docker hosts (Komodo-managed)**: docker-1 (<your-svc-subnet>.40, on __PVE-NODE-1__, periphery), docker-2 (<your-svc-subnet>.39, on __PVE-NODE-3__, periphery), docker-3 (<your-svc-subnet>.37, on __PVE-NODE-2__, **Komodo Core** — core/ferretdb/postgres)
- **Other services**: pihole1/2 (<your-svc-subnet>.20/.21), Tailscale subnet routers + exit nodes (<your-svc-subnet>.48/.49/.51 — one LXC per PVE host; hostnames `netbird-exit-1/2/3` are legacy from the pre-2026-07 NetBird setup)
- **Single-purpose app VMs**: app-vm (<your-svc-subnet>.70, AIL Framework — bare-metal upstream installer, no docker; managed via `terraform/app-vm-node/`)

> **Blue/green note:** the old 5-node cluster (k3s-1/k3s-2/… on VIP <your-svc-subnet>.50) is decommissioned. No kubN guests exist on any node (`pvesh get /cluster/resources`, 2026-12-16). The 6-node cluster above is the only cluster.

### Storage
- **Synology NAS** — `storage.<your-domain>` / <your-storage-ip>
  - `/volume1/kub/homelab/*` — app config and small data (NFS)
  - `/volume1/kubdbs/*` — database volumes (NFS)
  - `/volume1/storage/media/*` — media libraries (jellyfin, paperless docs)
- **TrueNAS SCALE NAS** — `truenas` @ <your-svc-subnet>.101 (bare metal, SCALE 25.10.4)
  - Pool `movies`: 2× 8TB HDD ZFS mirror (~7.3 TiB usable)
  - `/mnt/movies/data` — movies library (NFS v3+v4.1; export restricted to the six k3s nodes + docker-1)
  - Consumers: jellyfin (static PV, mounted read-only, `mountOptions: [nfsvers=4.1, noatime, ro]`) and qbittorrent on docker-1 (host fstab mount `/mnt/movies`, rw as uid 1000)
  - DR: weekly config export (cron Sun 03:00, `/mnt/movies/scripts/backup-truenas-config.sh`) → Synology `/volume1/storage/backups/truenas-config/` → rides Hyper Backup to Wasabi. Restore = fresh SCALE install → upload config → import pool.
  - Media has NO offsite backup by design; the Synology copy of the library is the rollback until its maintenance-week reformat.
- **PBS datastores**: `main` and `archive` (2× 2 TB USB SSD, one enclosure on __PVE-NODE-1__) plus the S3-backed `backup-host`. Details in Layer 1 above.
- **Wasabi S3** — off-site backup target (Layers 2 and 3)

### k3s Storage Classes (in-cluster)
| Class | Provisioner | Reclaim | Used for |
|---|---|---|---|
| `longhorn-ssd` | driver.longhorn.io | Retain | **Primary hot tier (default)** — app state + databases, replica-3 on worker SSDs (RWO) |
| `longhorn` / `longhorn-static` | driver.longhorn.io | Delete | Generic / static Longhorn (unused by apps) |
| `storage-apps` | nfs.csi.k8s.io (dynamic) | Retain | RWX bulk app data on Synology NFS |
| `storage-dbs` | nfs.csi.k8s.io (dynamic) | Retain | Legacy DB volumes on NFS (DBs now prefer `longhorn-ssd`) |
| `monitoring` | nfs.csi.k8s.io | Retain | Legacy NFS (prometheus/loki moved to `longhorn-ssd`) |
| `local-path` | rancher.io/local-path | Delete | Ephemeral node-local; explicit use only (not default) |

`longhorn-ssd` is the sole default StorageClass; k3s re-asserts `local-path` as default on restart, so the Kyverno policy `local-path-not-default` forces its default annotation to `"false"` at admission.

The blue/green rebuild moved the primary tier to **Longhorn** (replica-3 across the three workers, RWO); bulk RWX data stays on Synology NFS. The movies library now lives on TrueNAS static NFS (mounted read-only by jellyfin), while paperless archival remains on Synology static NFS deliberately. Velero's Kopia uploader works on any PVC type (Longhorn or NFS), so it snapshots everything regardless of provisioner — unlike Kasten, which couldn't handle the old static NFS PVs.

### Flux Helm machinery

As of 2026-04-29, flux-source has its first `HelmRepository` and `HelmRelease`
resources (Loki + Promtail). Future Helm-shipped apps can reuse the existing
HelmRepository in `flux-system` ns instead of declaring their own:

| Repository | URL | Used by |
|---|---|---|
| `grafana` | https://grafana.github.io/helm-charts | `loki`, `promtail` (and future Grafana-stack apps: Alloy, Tempo, Mimir, ...) |

### Flux-managed app workloads (per-app subdirs under `clusters/default/`)

| App                  | Hostname                | NAS path                            | Notes |
|----------------------|-------------------------|-------------------------------------|-------|
| uptime-kuma          | uptime.<your-domain>       | `/volume1/kub/homelab/uptime-kuma`  | RWO 2Gi, runs as 1000:1000 |
| netalert (NetAlertX) | netalert.<your-domain>     | `/volume1/kub/homelab/netalert`     | RWO 5Gi, runs as 20211:20211, **hostNetwork: true** (LAN ARP/mDNS discovery); no node pin since the old k3s-1 node was retired |
| loki                 | (internal-only)         | `/volume1/kub/homelab/loki`         | RWO 50Gi, runs as 10001:10001, monolithic mode (chart `loki` 7.0.0 / app 3.6.7), 14d retention. **NO IngressRoute / NO LoadBalancer** — Grafana queries via in-cluster ClusterIP `loki.loki.svc.cluster.local:3100`. First flux HelmRelease in this repo. No `nodeSelector` (the old k3s-1 pin went with the old cluster). |
| promtail             | (DaemonSet, no host)    | (no PVC)                            | Chart `promtail` 6.17.1 / app 3.5.1. Runs on every k3s node incl. control-plane via standard CP tolerations. Ships pod logs + journald → Loki at `loki.loki.svc.cluster.local:3100`. ServiceMonitor labelled `release=prometheus`. |

Other apps (`grafana`, `n8n`, `paperless`, ...) are
IngressRoute-only under flux today; their workloads are still
`kubectl apply`-managed and are tracked in the broader homelab GitOps
migration scope. See bastion backlog `999.2 — homelab GitOps migration`.

### External-IP-backend bundles (Service + EndpointSlice + IngressRoute)

These routes expose hosts that run **outside** the k3s cluster. Each
bundle is one YAML file at `clusters/default/<host>.yaml` containing a
headless Service, a static EndpointSlice pointing to the external IP(s),
and an IngressRoute on the `websecure` entrypoint. Traefik terminates
TLS with the `*.<your-domain>` Let's Encrypt wildcard so every backend gets
a valid cert without per-host ACME. For HTTPS backends,
`serversTransport: lan-self-signed` skips upstream cert verification on
internal self-signed certs.

**Why this section exists:** internal scans / `dig` / nmap on these
hostnames return `<k3s-vip>` (the Traefik VIP), not the real backend.
That's by design — the alternative is per-host cert distribution to
preserve TLS, which isn't worth the maintenance surface. When you need
to know what's actually behind a hostname (recon, troubleshooting,
emergency direct access if Traefik is down), this table is the source
of truth.

> **Note:** All hostnames follow the pattern `<app>.<your-domain>`. IP addresses shown
> are example values from the operator's LAN topology — replace with your own.

#### Single dedicated backend

Each host has one IP and runs only that service — no Traefik
hostname-routing required. If Traefik is down, you can hit the host
directly at the listed `<ip>:<port>` (with whatever cert that host
serves itself, which is usually self-signed).

| Hostname | Real backend | Upstream |
|---|---|---|
| __PVE-NODE-1__.<your-domain> | __PVE-NODE-1__ — <your-hv-subnet>.10 (example) | 8006 https |
| __PVE-NODE-2__.<your-domain> | __PVE-NODE-2__ — <your-hv-subnet>.11 (example) | 8006 https |
| __PVE-NODE-3__.<your-domain> | __PVE-NODE-3__ — <your-hv-subnet>.12 (example) | 8006 https |
| __PVE-MGMT-1__.<your-domain> | __PVE-NODE-1__ BMC — <your-mgmt-subnet>.14 (example) | 443 https |
| backup-host.<your-domain> | PBS — <your-svc-subnet>.19 (example) | 8007 https |
| storage.<your-domain> + synology.<your-domain> | Synology DSM — <your-storage-ip> | 5001 https |
| nas2.<your-domain> | TrueNAS SCALE UI — <your-svc-subnet>.101 (example) (`clusters/default/truenas.yaml`) | 443 https (lan-self-signed) |
| dns.<your-domain> | pihole1 — <your-svc-subnet>.20 (example) | 80 http |
| dns2.<your-domain> | pihole2 — <your-svc-subnet>.21 (example) | 80 http |
| sw.<your-domain> | network switch — <your-mgmt-subnet>.3 (example) | 80 http |
| pa.<your-domain> | pa device — <your-mgmt-subnet>.4 (example) | 443 https |
| app-vm.<your-domain> | app-vm — <your-svc-subnet>.70 (example) | 7000 https (lan-self-signed) |
| kopia-app-vm.<your-domain> | app-vm systemd `kopia-server.service` — <your-svc-subnet>.70 (example) | 51515 http (basic auth) |

#### docker-1 multi-tenant

All seven hostnames terminate at Traefik, which routes to the right
docker container on docker-1 by host header. Direct access bypassing
Traefik would require either a reverse proxy on docker-1 itself or
per-service host ports. The upstream port column is the docker-published
host port — usable for emergency access via `https://<your-svc-subnet>.40:<port>`
(self-signed where applicable).

| Hostname | Container | Upstream |
|---|---|---|
| checkmk.<your-domain> | docker-1 (<your-svc-subnet>.40) `checkmk` | 5000 http |
| cryptpad.<your-domain> | docker-1 (<your-svc-subnet>.40) `cryptpad` | 3000 http |
| komodo.<your-domain> | docker-1 (<your-svc-subnet>.40) `komodo-core-1` | 9120 http |
| kopia-docker-1.<your-domain> | docker-1 (<your-svc-subnet>.40) systemd `kopia-server.service` | 51515 http (basic auth) |
| kopia-docker-2.<your-domain> | docker-2 (<your-svc-subnet>.39) systemd `kopia-server.service` | 51515 http (basic auth) |
| lacus.<your-domain> | docker-2 (<your-svc-subnet>.39) `lacus` | 7100 http (capture API) |
| maltrail.<your-domain> | docker-1 (<your-svc-subnet>.40) `maltrail-server` | 8338 http |
| openvas.<your-domain> | docker-1 (<your-svc-subnet>.40) `greenbone-...-nginx-1` | 9443 https (lan-self-signed) |
| torrents.<your-domain> | docker-1 (<your-svc-subnet>.40) `qbittorrent` via `gluetun` | 8085 http |
| wazuh.<your-domain> | docker-1 (<your-svc-subnet>.40) `single-node-wazuh.dashboard-1` | 5601 https (lan-self-signed) |

#### Multi-IP load-balanced

Traefik fans out across multiple backends. There's no single "real IP"
to broadcast in DNS — load balancing is the point.

| Hostname | Real backends | Upstream |
|---|---|---|
| netdata.<your-domain> | every node — <your-svc-subnet>.40/.41/.42/.45/.46/.47 (example) | 19999 http |
| legacy-vm.<your-domain> | docker-1 (<your-svc-subnet>.40) + docker-2 (<your-svc-subnet>.39) | 6901 https (lan-self-signed) |

#### Adding a new external-IP route

When you add a new `clusters/default/<host>.yaml` with the
Service+EndpointSlice+IngressRoute pattern, add a row to the appropriate
table above. Without it, future-you (or the next person scanning the
LAN) can't tell what's behind the hostname — DNS only ever points at
the Traefik VIP.

#### Retired apps

- **Fing** (260429-k88) — replaced by NetAlertX 2026-04-29 after
  CrashLoopBackOff on the agent's account-linking flow. NAS path
  `/volume1/kub/homelab/fing` retains data; operator wipes via DSM
  if/when desired.
- **homarr, freshrss** (removed 2026-07-12), **libreoffice** (2026-08-27),
  **firefly, it-tools, velero-ui, vscode/code-server** (2026-09-02),
  **nextcloud** (2026-09-05), **fitjat** (2026-11-12). Cleanup on 2026-12-16
  removed their Uptime Kuma monitors and their entries in bastion's
  `uptime_kuma_bootstrap.py`, the Velero BackupRepository objects, and
  nextcloud's three Released PVs. Still holding data: the NAS directories
  under `/volume1/kub/homelab/` (nextcloud 2.5 GB, vscode 318 MB, firefly
  66 MB, rss 14 MB, libre 8 MB, homarr 6 MB), the Velero Kopia prefixes in
  Wasabi (old backups expire on their own), and the Cloudflare records for
  fitjat. DNS needs nothing: `*.<your-domain>` is a wildcard to the Traefik VIP.

## Known Constraints

- **__PVE-NODE-1__ hardware**: earlier instability was **thermal**: dead chassis fans plus a hot room drove the i7-5930K node to crash-loop `kube-vip`, causing two cluster-wide VIP outages. On 2026-12-16 IPMI showed FAN1/FAN2 with no reading and FAN3 at 700 RPM (below lower non-critical), with the CPU at 64 °C. The permanent fix is still fan replacement plus ventilation. __PVE-NODE-1__ also runs non-ECC RAM, and it hosts PBS, both USB datastore SSDs, docker-1, k3s-ctl-1 and k3s-wkr-1.
- **Power**: on 2026-12-05 at about 02:56 EST all three nodes lost power within 12 s of each other (each journal just stops), and a UPS fault is suspected. __PVE-NODE-1__/__PVE-NODE-2__ came back at 03:00. **__PVE-NODE-3__ stayed off until 2026-12-07 17:28**, so check its BIOS "restore on AC power loss" setting. The same crash left crowdsec agents unable to re-register (fixed 2026-12-16), stale `backup` locks on templates 9000/9002, and a damaged index in the crowdsec LAPI SQLite DB. There is no NUT/apcupsd on the nodes yet.
- **Postgres majors**: guacamole, ciso-assistant and paperless are on **pg18** (logical dump/restore, subdir PGDATA for instant rollback). firefly and nextcloud, the remaining pg16 apps, have been removed.
- **DNS gotcha**: every external-IP-backend hostname resolves to the Traefik VIP (`<k3s-vip>`) on internal DNS, not the real backend. Intentional — Traefik serves the LE wildcard cert. For the actual backend behind a hostname, see *External-IP-backend bundles* above.
- **Terraform coverage**: the new k3s nodes are provisioned by `terraform/k3s_nodes/` on the bastion bastion. The Komodo docker hosts (docker-1/2/3) are managed by Komodo, not this repo's Terraform.
