---
title: "Multi-VM setup"
description: "Spread MT5 terminals across several Windows VMs or NUMA nodes with the vms: list in config.yaml, keep hot storage apart, and add more VMs later."
sidebar_position: 4
---

# Multi-VM setup when one Windows bastard is not enough

One VM eventually runs out of CPU, RAM, disk, or patience. This is how you spread terminals across several Windows VMs, pin the heavy fuckers to NUMA nodes, and keep hot storage away from bulk junk.

## How it works

- **`vms:` in `config/config.yaml`** lists each VM and its resources (cpuset, RAM, CPU cores, disk size, storage path, noVNC port, whether it runs a TA sidecar).
- **`terminals[].vm`** in the same file binds each terminal to one of those VMs.
- **[`scripts/config_helper.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/config_helper.py)** turns that into nginx routes targeting the correct container (`set $vm_upstream http://mt5:<port>` vs `http://mt5-bulk:<port>`, then `proxy_pass $vm_upstream`) and into `docker-compose.yml`, rendered from [`docker-compose.yml.j2`](https://github.com/psyb0t/mt5-httpapi/blob/master/docker-compose.yml.j2) on every `make up`.
- **`run.sh`** loops over all VMs for DNAT/iptables setup and writes one group file per VM.

The separate `vms.yaml` file that used to hold this list still works and is deprecated; see [deprecations.md](deprecations.md) for moving it into `config.yaml`.

## Backward compatibility

- **No `vms:` list**: single-VM mode. The VM list is one VM named `default` (the `mt5` service, 4G RAM, 2 cores, a 32G disk in `data/storage`), so `run.sh` writes one `data/vm-group-default.txt` and sets up DNAT for the `mt5` container only. `vms.yaml.example` is a template to copy and is never read.
- **No `vm` field on a terminal**: the terminal belongs to a VM named `default`. Without a `vms:` list that is the single `mt5` VM. With one, it only works if one of your VMs is literally named `default`: otherwise nginx still routes the terminal to `mt5`, but no VM's group file lists it, so no VM launches it and every call to it fails with a 502. Give every terminal a `vm` once you list VMs.

## Prerequisites

- mt5-httpapi v5.1.0+ for `vms:` in `config.yaml` (older versions read `vms.yaml` only)
- Linux host with KVM (`/dev/kvm`), enough RAM for N VMs, and CPU cores you can pin

## Step-by-step

### 1. List the VMs in `config.yaml`

Define one entry per VM. The `name` is how terminals reference it.

```yaml
vms:
  - name: fast
    service: mt5
    cpuset: "0-3"
    ram: "8G"
    cpu_cores: 4
    disk_size: "64G"
    storage: /data/mt5-vm-a/storage
    novnc_port: 8006
    mem_limit: 10G
    memswap_limit: 12G

  - name: bulk
    cpuset: "4-7"
    ram: "8G"
    cpu_cores: 4
    disk_size: "64G"
    storage: /data/mt5-vm-b/storage
    log_dir: /data/mt5-vm-b/logs
    novnc_port: 8007
    mem_limit: 10G
    memswap_limit: 12G
    ta: false
```

Fields:

| Field | Required | Description |
|---|---|---|
| `name` | yes | VM identifier, referenced by `terminals[].vm` |
| `service` | no | Compose service and container name. Default `mt5` for a VM named `default`, otherwise `mt5-<name>` |
| `container_name` | no | Host name nginx proxies this VM's terminals to. Default: `service`. The generated compose does not set `container_name:`, so keep it equal to `service` |
| `cpuset` | no | CPU pinning (docker compose `cpuset`) |
| `ram` | no | RAM for the Windows VM (e.g. `"112G"`), default `4G` |
| `cpu_cores` | no | vCPU count, default `2` |
| `disk_size` | no | VM disk size (e.g. `"300G"`), default `32G` |
| `storage` | no | Host path for the VM system disk. Default `./data/storage` for `default`, otherwise `./data/storage-<name>` |
| `log_dir` | no | Host path mounted at `/shared/logs`; omit to log to `data/shared/logs` |
| `novnc_port` | no | Host port for noVNC (e.g. `8006`, `8007`); omitted means `${NOVNC_PORT:-8006}` |
| `ta` | no | `false` runs no TA sidecar beside this VM. Otherwise the VM gets one named `<service>-ta` running the engine from `ta.engine` ([market-data.md](market-data.md#rates-with-technical-analysis)) |
| `mem_limit` | no | Docker memory limit, default `512M` |
| `memswap_limit` | no | Docker mem+swap limit, default `5G` |
| `extra_binds` | no | Additional `host:container` bind mounts (hot-tier terminal dirs) |

A VM from the deprecated `vms.yaml` keeps its old rules: `service`, `ram`, `cpu_cores`, `disk_size` and `storage` are required to generate the compose file (`make up` and `make compose-migrate` stop with an error that names the missing fields and leave `docker-compose.yml` as it is), `container_name` defaults to `service`, it runs a sidecar only when it names one in `wickworks_service`, a missing `mem_limit` means `116G` with a `120G` mem+swap limit, and it mounts `/data/mt5-shared` as its shared directory.

### 2. Assign terminals to VMs

Add `vm: <name>` to each terminal in `config/config.yaml`:

```yaml
terminals:
  - broker: darwinex
    account: live
    port: 6551
    vm: fast
    mode: live

  - broker: blackbull
    account: live-prime
    port: 6546
    vm: bulk
    mode: backtest
```

### 3. Run `make up`

`make up` writes `docker-compose.yml` from `config.yaml` on every run: one service block per VM and TA sidecar, plus the shared log rotator, vm-watchdog, MCP unifier, nginx router, and the `signals` / `telegram` profile services. Put anything you add by hand in `docker-compose.override.yml` (start from [`docker-compose.override.yml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/docker-compose.override.yml.example)); `make up` layers it on top and never touches it. To write the compose file without starting anything:

```bash
python3 scripts/config_helper.py generate_compose
```

A `docker-compose.yml` without the `# GENERATED` first line is one you manage yourself. `make up` leaves it alone and warns; `make compose-migrate` backs it up and writes a generated one.

## Known limits

- **The unified MCP endpoint reaches only the first VM's terminals.** The template gives the `mcpunifier` service `MT5_HOST` set to the first VM's service, and the unifier sends every call to `<that host>:<terminal port>`. A terminal port is forwarded only inside the VM container that owns it, so unified MCP calls to a terminal on any other VM fail. Use the per-terminal endpoint (`/<broker>/<account>[/<instance>]/mcp/`) for those terminals; see [MCP and agents](mcp-and-agents.md).
- **Every `make up` sends each VM whose disk is not in `data/storage` through the Windows debloat again.** `run.sh` clears the `*.done` flags in the shared directory when `data/storage/data.img` is missing, to restart a fresh install. When no VM is named `default` with the default storage, that file never exists, `debloat.done` is deleted on every run, and the next boot of each VM runs the debloat script and reboots once more.
- **`make clean` does not wipe other VMs' disks.** It removes `data/storage`, `data/shared`, `data/metatrader5`, `data/oem` and `run.log`. Delete each other VM's `storage` path yourself.
- **VMs from the deprecated `vms.yaml` mount `/data/mt5-shared`.** `run.sh` syncs the code, config and Windows scripts into `<project>/data/shared`. Make `/data/mt5-shared` the same directory (a symlink works), or those VMs boot with whatever it already holds. VMs in `config.yaml` mount `data/shared` directly.

## Generated files

`run.sh` writes these from `config.yaml` on every run:

| File | Contents |
|---|---|
| `data/vm-group-<name>.txt` | Terminal filter for each VM (broker + account + instance lines), mounted into that VM as `/shared/config/vm-group.txt` |
| `.data/nginx/nginx.conf` | nginx routes with a per-terminal upstream on the owning VM's container |
| `.env` | `MT5_PROJECT_DIR`, `API_TOKEN`, the `NOVNC_PORT`, `API_HOST_PORT`, `WATCHDOG_RETRY_INTERVAL` and `WATCHDOG_RETRIES` overrides given on that run or kept from the previous `.env`, Tailscale and signal copier settings |
| `docker-compose.yml` | Rendered from `docker-compose.yml.j2`, unless the existing file is hand-managed |

## Adding a third VM

1. Add an entry to `vms:` in `config.yaml` with a unique `name`.
2. Assign some terminals to it via `vm: <new-name>`.
3. `make up`. It regenerates the compose file, `nginx.conf` and the vm-group files, and sets up the DNAT that forwards the terminal ports into the new VM. A bare `docker compose up -d` does none of that.

## Troubleshooting

- **Nginx 502 for a terminal**: check the generated nginx.conf at `.data/nginx/nginx.conf`. The `set $vm_upstream` line should name the correct container for that terminal's VM.
- **VM not booting**: check that the VMs' `cpuset` pins do not overlap and that the host has enough RAM for all VMs combined.
- **Port conflicts**: each VM needs a unique `novnc_port`. Default single-VM is `8006`; add VMs on `8007`, `8008`, etc.
