---
title: "Deprecations"
description: "Every setting, file and response key that still works but is deprecated, what replaces it, and how to move an install to the current setup."
sidebar_position: 17
---

# Deprecations

Everything on this page still works. Each item logs or prints a warning that names its replacement, and each one goes away only in a future major release, announced in the [CHANGELOG](https://github.com/psyb0t/mt5-httpapi/blob/master/CHANGELOG.md) first. Nothing here needs to change on the day you upgrade.

## The current setup in one place

Since v5.1.0 an install needs one hand-edited file, `config/config.yaml`. The technical analysis sidecar and the VM list live there, and `make up` writes `docker-compose.yml` from it on every run:

```yaml
ta:
  engine: blood-wicks   # or off
  url: "http://20.20.20.1:8000/"
  timeout: "30s"

# Only when terminals are split across several VMs:
vms:
  - name: fast
    service: mt5
  - name: bulk
    service: mt5-b
    ta: false           # no TA sidecar beside this VM
```

Anything you want to add to the generated compose file, such as a Tailscale or Cloudflare Tunnel sidecar, an extra mount or a different port, goes in `docker-compose.override.yml` next to it. `make up` layers that file on top, and so does the vm-watchdog when it recreates a VM. It is never overwritten. Start from the example, which has commented blocks for Tailscale, Cloudflare Tunnel, a loopback-only noVNC bind and the log rotation settings; remove the `# ` in front of `services:` and the lines of each block you want:

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
```

## Deprecated items

| Deprecated | Use instead | What happens until then |
| --- | --- | --- |
| The wickworks TA engine (`ta.engine: wickworks`, or no `ta.engine` at all) | `ta.engine: blood-wicks` | wickworks keeps running. The API logs a warning at start and `make up` prints one. |
| The `wickworks:` block in `config.yaml` (`url`, `timeout`) | The same fields under `ta:` | Read when `ta:` does not set the field, with a warning. |
| `WICKWORKS_URL` and `WICKWORKS_TIMEOUT` | `TA_URL` and `TA_TIMEOUT` | Read when the new variable is unset, with a warning. |
| `vms.yaml` | A `vms:` list in `config.yaml` | Read when `config.yaml` has no `vms:`, with a warning from `make up`. When both exist, `vms.yaml` is ignored. |
| `wickworks_service` on a VM in `vms.yaml` | Nothing. A VM in `config.yaml` gets a sidecar named `<service>-ta` unless it says `ta: false` | A `vms.yaml` VM runs a sidecar only when it names one, under that name. |
| A hand-managed `docker-compose.yml` (one that does not start with the `# GENERATED` line) | The generated file plus `docker-compose.override.yml` | `make up` uses it as it is and prints a warning. Changes to `ta:` or `vms:` do not reach it. |
| `wickworks_status` and `wickworks_body` in a `502` from `POST /symbols/<symbol>/rates/ta` | `ta_status` and `ta_body` | All four keys are sent, with the same values. |
| The camelCase twins of the backtest and TA response keys (`jobId`, `startedAt`, `wickworksStatus`, ...) and camelCase request fields | The snake_case names (`job_id`, `started_at`, ...) | Sent and accepted next to the snake_case names. See [backtesting.md](backtesting.md). |

## Moving an install to the current setup

1. In `config/config.yaml`, rename the `wickworks:` block to `ta:` and add `engine: blood-wicks`. blood-wicks takes the same requests and returns the same answers on the same port, so nothing that calls the API changes. Use `engine: off` if you never call the TA route; it then answers `503` with code `TA_DISABLED`.
2. If you have a `vms.yaml`, copy its `vms:` list into `config.yaml` and delete `vms.yaml`. Drop `wickworks_service` from each VM; add `ta: false` to a VM that should run no sidecar. The generated file mounts `./data/shared` as each VM's shared directory directly, so the `/data/mt5-shared` link that [multi-vm-setup.md](multi-vm-setup.md) used to ask for is no longer needed (it does no harm if it stays).
3. If your `docker-compose.yml` was copied from the example or written by hand, run `make compose-migrate`. It renames the old file to `docker-compose.yml.bak-<UTC time>` and writes a generated one. Compare the two and move anything you added by hand into `docker-compose.override.yml`.
4. Run `make up`. It removes containers that are no longer in the compose file, such as the old `wickworks` sidecar that `mt5-ta` replaces.
5. If a client reads `wickworks_status` or `wickworks_body`, or any camelCase key, move it to the snake_case name.

After that, `make up` prints no deprecation warnings.
