#!/bin/bash
set -eo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The vm-watchdog container recovers a crashed VM by running
# scripts/recreate-vm.sh, which shells out to `docker compose`. Compose
# resolves this file's relative bind mounts client-side, so the watchdog needs
# the project at the SAME absolute path the host uses. Exported (not just set)
# because compose interpolates it into docker-compose.yml at up time.
export MT5_PROJECT_DIR="${MT5_PROJECT_DIR:-${DIR}}"
# It must be THIS checkout. A stale export from another clone would be
# persisted to .env below and then acted on by the watchdog, which would
# recreate this project's VMs from the other clone's compose file.
if [ "$(readlink -f "${MT5_PROJECT_DIR}")" != "$(readlink -f "${DIR}")" ]; then
    echo "ERROR: MT5_PROJECT_DIR is '${MT5_PROJECT_DIR}' but this checkout is '${DIR}'."
    echo "  Unset it (run.sh derives it) or point it at this directory."
    exit 1
fi
case "${MT5_PROJECT_DIR}" in
*"'"*)
    echo "ERROR: the project path contains a single quote, which .env cannot carry: ${MT5_PROJECT_DIR}"
    exit 1
    ;;
esac
DEBLOAT=0
for arg in "$@"; do
    if [ "$arg" = "--debloat" ]; then
        DEBLOAT=1
    fi
done

LOG_FILE="${DIR}/run.log"
exec > >(tee "${LOG_FILE}") 2>&1

mkdir -p "${DIR}/data/storage" "${DIR}/data/shared/scripts" "${DIR}/data/shared/config" "${DIR}/data/shared/terminals" "${DIR}/data/oem" "${DIR}/assets/experts" "${DIR}/assets/sets"

# Check for KVM
if [ ! -e /dev/kvm ] && [ -z "$SKIP_KVM_CHECK" ]; then
    echo "ERROR: /dev/kvm not found. Enable virtualization in BIOS."
    exit 1
fi

# Download win.iso if missing
if [ ! -f "${DIR}/data/win.iso" ]; then
    echo "win.iso not found, downloading tiny11..."
    if ! command -v aria2c &>/dev/null; then
        echo "Installing aria2..."
        sudo apt-get install -y aria2
    fi
    aria2c -x 16 -s 16 --summary-interval=5 \
        -d "${DIR}/data" -o win.iso \
        "https://archive.org/download/tiny-11-NTDEV/tiny11%2023H2%20x64.iso"
fi

# Copy scripts to their mount points
echo "Syncing scripts to mount points..."
cp "${DIR}/scripts/oem-install.bat" "${DIR}/data/oem/install.bat"
cp "${DIR}/scripts/install.bat" "${DIR}/data/shared/scripts/install.bat"
cp "${DIR}/scripts/start.bat" "${DIR}/data/shared/scripts/start.bat"
# Single reboot path for the stack — always writes rebooting.flag and releases
# both lock dirs, so a reboot can never strand a lock the way it used to.
cp "${DIR}/scripts/reboot.bat" "${DIR}/data/shared/scripts/reboot.bat"
# Holds a scheduled reboot while an API runs a backtest or a write request.
cp "${DIR}/scripts/reboot_guard.py" "${DIR}/data/shared/scripts/reboot_guard.py"
# Boot-stamped lock acquire used by both start.bat and install.bat.
cp "${DIR}/scripts/acquire_lock.ps1" "${DIR}/data/shared/scripts/acquire_lock.ps1"
# Keeps the MT5Start logon task free of a start boundary and battery limits.
cp "${DIR}/scripts/ensure_start_task.ps1" "${DIR}/data/shared/scripts/ensure_start_task.ps1"
cp "${DIR}/scripts/api_runner.bat" "${DIR}/data/shared/scripts/api_runner.bat"
cp "${DIR}/scripts/compile-warmup-ea.bat" "${DIR}/data/shared/scripts/compile-warmup-ea.bat"

cp "${DIR}/scripts/compile-chartctl-loader.bat" "${DIR}/data/shared/scripts/compile-chartctl-loader.bat"
cp "${DIR}/scripts/check_health.py" "${DIR}/data/shared/scripts/check_health.py"
# Sets the guest clock from the host on every boot and hourly (start.bat).
cp "${DIR}/scripts/sync_clock.py" "${DIR}/data/shared/scripts/sync_clock.py"
cp "${DIR}/scripts/desktop_heap.py" "${DIR}/data/shared/scripts/desktop_heap.py"
cp "${DIR}/scripts/config_helper.py" "${DIR}/data/shared/scripts/config_helper.py"
cp "${DIR}/scripts/webrequest_allowlist_codec.py" "${DIR}/data/shared/scripts/webrequest_allowlist_codec.py"

cp "${DIR}/scripts/event-log-tailer.ps1" "${DIR}/data/shared/scripts/event-log-tailer.ps1"
cp "${DIR}/scripts/healthcheck.sh" "${DIR}/data/shared/scripts/healthcheck.sh"
chmod +x "${DIR}/data/shared/scripts/healthcheck.sh"
cp "${DIR}/scripts/debloat.bat" "${DIR}/data/shared/scripts/debloat.bat"
rm -rf "${DIR}/data/shared/scripts/defender-remover"
cp -r "${DIR}/scripts/defender-remover" "${DIR}/data/shared/scripts/defender-remover"

# config.yaml is the single config file — fail fast if missing.
if [ ! -f "${DIR}/config/config.yaml" ]; then
    echo "ERROR: config/config.yaml not found."
    echo "  Copy config/config.yaml.example to config/config.yaml and edit."
    exit 1
fi

# docker-compose.yml is generated from config.yaml on every run. A file without
# the generated header is a hand-managed one from before v5.1.0: it is used
# as it is, with a warning, until `make compose-migrate` replaces it.
if python3 "${DIR}/scripts/config_helper.py" compose_is_generated; then
    python3 "${DIR}/scripts/config_helper.py" generate_compose
else
    echo "WARNING: docker-compose.yml is hand-managed, which is deprecated. It is used as it is,"
    echo "  so ta:, vms: and other config.yaml changes do not reach it. Run 'make compose-migrate'"
    echo "  to back it up and generate it from config.yaml (see docs/deprecations.md)."
fi
COMPOSE_FILES=(-f "${DIR}/docker-compose.yml")
if [ -f "${DIR}/docker-compose.override.yml" ]; then
    COMPOSE_FILES+=(-f "${DIR}/docker-compose.override.yml")
fi

# Copy config
cp "${DIR}/runtime_durations.py" "${DIR}/data/shared/runtime_durations.py"
cp -a "${DIR}/config/config.yaml" "${DIR}/data/shared/config/config.yaml"
echo "  copied config: config.yaml"
# Copy optional extras (hosts, setup.bat) if present
for f in "${DIR}/config/hosts" "${DIR}/config/setup.bat"; do
    [ -f "$f" ] || continue
    cp -a "$f" "${DIR}/data/shared/config/"
    echo "  copied config: $(basename "$f")"
done

# Copy broker MT5 installers (mt5setup-*.exe)
for f in "${DIR}"/mt5installers/mt5setup-*.exe; do
    [ -f "$f" ] || continue
    echo "Found broker installer: $(basename "$f")"
    cp "$f" "${DIR}/data/shared/terminals/$(basename "$f")"
done

# Copy the mt5api package directory
rm -rf "${DIR}/data/shared/mt5api"
cp -r "${DIR}/mt5api" "${DIR}/data/shared/mt5api"

# Drop debloat flag if requested
if [ "${DEBLOAT}" = "1" ]; then
    echo "Debloat requested — will force re-debloat on next VM boot."
    touch "${DIR}/data/shared/debloat.flag"
fi

# Always clear stale lock dirs (VM may have crashed mid-run)
rm -rf "${DIR}/data/shared/install.running"
rm -rf "${DIR}/data/shared/start.running"

# If VM disk is gone (fresh install), clear done flags so install.bat re-runs everything
if [ ! -f "${DIR}/data/storage/data.img" ]; then
    echo "No VM disk found — clearing done flags for fresh install."
    rm -f "${DIR}/data/shared/"*.done
fi

CFG="${DIR}/scripts/config_helper.py"
python3 -c "import yaml" 2>/dev/null || pip3 install --quiet pyyaml

# Load VM names from vms.yaml (single VM "default" if file absent)
VM_NAMES=$(python3 "$CFG" vms)
echo "VM topology: ${VM_NAMES}"

API_PORTS=$(python3 "$CFG" port_list)
echo "Configured terminal ports (container-internal): ${API_PORTS}"

# Generate per-VM group files from config.yaml
for VM_NAME in ${VM_NAMES}; do
    python3 "$CFG" vm_group "${VM_NAME}" >"${DIR}/data/vm-group-${VM_NAME}.txt"
    echo "  generated vm-group-${VM_NAME}.txt ($(wc -l <"${DIR}/data/vm-group-${VM_NAME}.txt") terminals)"
done

# Generate fresh .env each run.
#
# Overrides from the previous run are read first, before .env is truncated, so a
# later run without them keeps them (see the override loop below).
WATCHDOG_VARS="WATCHDOG_RETRY_INTERVAL WATCHDOG_RETRIES"
OVERRIDE_VARS="NOVNC_PORT API_HOST_PORT ${WATCHDOG_VARS}"
for OVERRIDE_VAR in ${OVERRIDE_VARS}; do
    if [ -z "${!OVERRIDE_VAR:-}" ] && [ -f "${DIR}/.env" ]; then
        PREVIOUS_VALUE="$(sed -n "s/^${OVERRIDE_VAR}='\{0,1\}\([0-9]*\)'\{0,1\}$/\1/p" "${DIR}/.env" | tail -n 1)"
        if [ -n "${PREVIOUS_VALUE}" ]; then
            printf -v "${OVERRIDE_VAR}" '%s' "${PREVIOUS_VALUE}"
        fi
    fi
done

# Checked before .env is truncated: Docker reads a 0 as "use the default", which
# would disagree with the watchdog's own count.
for WATCHDOG_VAR in ${WATCHDOG_VARS}; do
    WATCHDOG_VALUE="${!WATCHDOG_VAR:-}"
    if [ -n "${WATCHDOG_VALUE}" ] && ! [[ "${WATCHDOG_VALUE}" =~ ^[1-9][0-9]*$ ]]; then
        echo "ERROR: ${WATCHDOG_VAR} must be a whole number of 1 or more."
        exit 1
    fi
done

: >"${DIR}/.env"

# Compose interpolates ${MT5_PROJECT_DIR:?} in docker-compose.yml on EVERY
# compose command, not only the `up` below - so the value has to outlive this
# shell. The export above covers this script; this line covers `make down`,
# `make logs`, a manual `docker compose`, and the vm-watchdog's own recreate,
# all of which run after it has exited. Written first, so a later failure in
# this script cannot leave .env without it. Single-quoted: unquoted, a path
# with `$` or ` #` in it is mangled by compose's dotenv parser.
echo "MT5_PROJECT_DIR='${MT5_PROJECT_DIR}'" >>"${DIR}/.env"

# Host port and watchdog overrides given on this run (`NOVNC_PORT=9006 make up`).
# Compose interpolates ${NOVNC_PORT:-8006} and the others on every command, so a
# value that lives only in this shell is gone for `make down`, a manual
# `docker compose` and the vm-watchdog's recreate, and the stack comes back on
# the defaults. A value set on an earlier run is carried over from the old .env
# when this run does not set it, so a plain `make up` keeps a second stack on
# its own ports; pass the default (`NOVNC_PORT=8006`) to go back.
# Single-quoted like MT5_PROJECT_DIR.
for OVERRIDE_VAR in ${OVERRIDE_VARS}; do
    OVERRIDE_VALUE="${!OVERRIDE_VAR:-}"
    if [ -z "${OVERRIDE_VALUE}" ]; then
        continue
    fi
    case "${OVERRIDE_VALUE}" in
    *"'"* | *$'\n'*)
        echo "ERROR: ${OVERRIDE_VAR} contains a quote or a newline, which .env cannot carry."
        exit 1
        ;;
    esac
    echo "${OVERRIDE_VAR}='${OVERRIDE_VALUE}'" >>"${DIR}/.env"
    echo "${OVERRIDE_VAR}=${OVERRIDE_VALUE} written to .env"
done

API_TOKEN=$(python3 "$CFG" api_token)
if [ -n "${API_TOKEN}" ]; then
    echo "API_TOKEN=${API_TOKEN}" >>"${DIR}/.env"
    echo "API token loaded from config.yaml"
else
    echo "WARNING: api_token is empty in config.yaml — API will run without auth"
fi

TS_AUTHKEY=$(python3 "$CFG" ts_auth_key)
TS_AUTHKEY="${TS_AUTHKEY//[$'\t\r\n ']/}"
if [ -n "${TS_AUTHKEY}" ]; then
    echo "TS_AUTHKEY=${TS_AUTHKEY}" >>"${DIR}/.env"
    echo "Tailscale auth key loaded from config.yaml"
fi
TS_LOGIN_SERVER=$(python3 "$CFG" ts_login_server)
TS_LOGIN_SERVER="${TS_LOGIN_SERVER//[$'\t\r\n ']/}"
if [ -n "${TS_LOGIN_SERVER}" ]; then
    echo "TS_EXTRA_ARGS=--accept-dns=false --login-server=${TS_LOGIN_SERVER}" >>"${DIR}/.env"
    echo "Headscale login server: ${TS_LOGIN_SERVER}"
fi

# Optional signal copier (docs/signals.md). Compose reads COMPOSE_PROFILES
# from .env, so the signals and telethon-plus services run only when
# config.yaml turns them on, for this `up` and every later compose command.
COMPOSE_PROFILES=$(python3 "$CFG" compose_profiles)
if [ -n "${COMPOSE_PROFILES}" ]; then
    if [ ! -f "${DIR}/config/signals.yml" ]; then
        echo "ERROR: signals.enabled is true in config.yaml but config/signals.yml does not exist."
        echo "  Copy config/signals.yml.example to config/signals.yml and edit."
        exit 1
    fi
    echo "COMPOSE_PROFILES=${COMPOSE_PROFILES}" >>"${DIR}/.env"
    echo "Compose profiles: ${COMPOSE_PROFILES}"
fi
case ",${COMPOSE_PROFILES}," in
*,telegram,*)
    for KEY in api_id api_hash session auth_key; do
        VALUE=$(python3 "$CFG" telegram_setting "${KEY}")
        case "${VALUE}" in
        *"'"*)
            echo "ERROR: telegram.${KEY} in config.yaml contains a single quote, which .env cannot carry."
            exit 1
            ;;
        esac
        echo "TELEGRAM_$(printf '%s' "${KEY}" | tr '[:lower:]' '[:upper:]')='${VALUE}'" >>"${DIR}/.env"
    done
    if [ -z "$(python3 "$CFG" telegram_setting session)" ]; then
        echo "WARNING: telegram.session is empty in config.yaml; run 'make telegram-login' first."
    fi
    ;;
esac

# Generate nginx.conf from config.yaml terminals.
mkdir -p "${DIR}/.data/nginx"
python3 "$CFG" nginx_conf "${DIR}/.data/nginx/nginx.conf"
echo "nginx config generated from config.yaml"

# Tailscale Serve config used to be generated as a static serve.json
# loaded via TS_SERVE_CONFIG. That doesn't work reliably across both
# stock Tailscale and Headscale because the Web handler key has to be
# the node's actual FQDN — which we don't know until tailscaled has
# authenticated. ${TS_CERT_DOMAIN} substitution doesn't happen on
# Headscale (it resolves to literal "no-https"), and a port-only ":80"
# key gets ignored on tailscaled's HTTP dispatch path.
#
# Fix: don't write serve.json at all. After `docker compose up -d`,
# wait for the tailscale sidecar to be authenticated, then run
# `tailscale serve --bg --http=80 http://nginx:80` inside it. The CLI
# fills in the FQDN from local tailscaled state and persists the
# config to /var/lib/tailscale (mounted at .data/tailscale/state),
# so it survives container restarts without us touching it again.
mkdir -p "${DIR}/.data/tailscale/state"

# Stop existing container if running
if docker compose "${COMPOSE_FILES[@]}" ps -q 2>/dev/null | grep -q .; then
    echo "Container is already running."
    read -p "Stop and restart? [y/N] " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        echo "Aborted."
        exit 0
    fi
    docker compose "${COMPOSE_FILES[@]}" down
fi

echo "Starting MT5 Windows VM..."
# --build: services built from this checkout (the MCP unifier) otherwise keep
# whatever image was built first, so a `git pull` never reaches them.
# --remove-orphans: a sidecar that left the generated file (ta.engine: off, a
# VM with ta: false, or the old `wickworks` service replaced by `<vm>-ta`)
# would otherwise keep running in the VM's network namespace.
docker compose "${COMPOSE_FILES[@]}" up -d --build --remove-orphans

API_HOST_PORT="${API_HOST_PORT:-8888}"
echo ""
echo "Container starting. Windows will install on first run (~10-15 min)."
echo ""
echo "  noVNC: http://localhost:${NOVNC_PORT:-8006}"
echo "  API entry: http://localhost:${API_HOST_PORT} (nginx, loopback-only)"
python3 "$CFG" show_terminals | sed "s|  - /|    http://localhost:${API_HOST_PORT}/|"
if [ -n "${TS_AUTHKEY}" ]; then
    echo "  Tailnet: http://mt5-httpapi/<broker>/<account>/"
fi
echo ""
echo "Logs: docker compose ${COMPOSE_FILES[*]} logs -f"

# Set up DNAT inside each VM's container so traffic arriving on per-terminal
# ports gets forwarded to the VM. Source is now nginx (or any container on
# the default network) hitting <container>:<port> — PREROUTING fires regardless
# of source since it hooks per-packet on the container's eth0.
echo ""
for VM_NAME in ${VM_NAMES}; do
    VM_SERVICE=$(python3 "$CFG" vm_info "${VM_NAME}" service)
    VM_PORTS=$(python3 "$CFG" port_list --vm "${VM_NAME}")
    if [ -z "${VM_PORTS}" ] || [ "${VM_PORTS}" = "6542" ]; then
        echo "VM '${VM_NAME}' (${VM_SERVICE}): no terminals assigned, skipping DNAT"
        continue
    fi
    echo "Waiting for VM '${VM_NAME}' (${VM_SERVICE}) to get an IP..."
    VM_IP=""
    for _ in $(seq 1 60); do
        VM_IP=$(docker compose "${COMPOSE_FILES[@]}" exec -T "${VM_SERVICE}" bash -c 'cat /var/lib/misc/dnsmasq.leases 2>/dev/null | awk "{print \$3}"' 2>/dev/null || true)
        if [ -n "${VM_IP}" ]; then
            break
        fi
        sleep 5
    done
    if [ -z "${VM_IP}" ]; then
        echo "WARNING: VM '${VM_NAME}' (${VM_SERVICE}) did not get an IP. Port forwarding not set up."
        continue
    fi
    echo "  VM IP: ${VM_IP}"
    for PORT in ${VM_PORTS}; do
        docker compose "${COMPOSE_FILES[@]}" exec -T "${VM_SERVICE}" bash -c "
            iptables -t nat -C PREROUTING -p tcp --dport ${PORT} -j DNAT --to-destination ${VM_IP}:${PORT} 2>/dev/null || \
            iptables -t nat -A PREROUTING -p tcp --dport ${PORT} -j DNAT --to-destination ${VM_IP}:${PORT}
            iptables -t nat -C POSTROUTING -p tcp -d ${VM_IP} --dport ${PORT} -j MASQUERADE 2>/dev/null || \
            iptables -t nat -A POSTROUTING -p tcp -d ${VM_IP} --dport ${PORT} -j MASQUERADE
            iptables -C FORWARD -p tcp -d ${VM_IP} --dport ${PORT} -j ACCEPT 2>/dev/null || \
            iptables -A FORWARD -p tcp -d ${VM_IP} --dport ${PORT} -j ACCEPT
        "
        echo "  Port forwarding: nginx -> ${VM_SERVICE}:${PORT} -> VM:${PORT}"
    done
done

# Wire Tailscale Serve via the CLI inside the sidecar. We do this here
# (not via TS_SERVE_CONFIG) because the Web handler needs the node's
# actual FQDN as a key, and the CLI is the only thing that knows it
# both on stock Tailscale and Headscale. The result persists in
# /var/lib/tailscale state, so it stays wired across restarts.
if [ -n "${TS_AUTHKEY}" ] && docker compose "${COMPOSE_FILES[@]}" ps --services --filter status=running 2>/dev/null | grep -qx tailscale; then
    echo ""
    echo "Waiting for Tailscale to authenticate..."
    TS_READY=0
    for _ in $(seq 1 30); do
        if docker compose "${COMPOSE_FILES[@]}" exec -T tailscale tailscale status >/dev/null 2>&1; then
            TS_READY=1
            break
        fi
        sleep 2
    done
    if [ "${TS_READY}" = "1" ]; then
        # Idempotent: reset to clear any stale config from a previous
        # serve.json era, then install the single Web handler.
        docker compose "${COMPOSE_FILES[@]}" exec -T tailscale sh -c '
            tailscale serve reset >/dev/null 2>&1 || true
            tailscale serve --bg --http=80 http://nginx:80
        ' >/dev/null && echo "Tailscale Serve wired: tailnet :80 → nginx:80" ||
            echo "WARNING: tailscale serve setup failed; check 'docker compose logs tailscale'"
    else
        echo "WARNING: Tailscale didn't authenticate in time; serve not wired."
        echo "  After it comes up, run:"
        echo "    docker compose exec tailscale tailscale serve --bg --http=80 http://nginx:80"
    fi
fi
