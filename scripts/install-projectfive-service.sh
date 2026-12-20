#!/usr/bin/env bash
# Install and enable the projectFive s6 service. Run with root privileges or
# sudo in an environment where /etc/s6-overlay is writable.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT_PATH="$PROJECT_DIR/scripts/install-projectfive-service.sh"
S6_DIR="/etc/s6-overlay/s6-rc.d"
SERVICE_DIR="$S6_DIR/svc-projectfive"
INIT_SCRIPT="/custom-cont-init.d/install-projectfive.sh"

run_root() {
    if [[ $EUID -eq 0 ]]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo "$@"
    else
        echo "Root privileges are required to write to $S6_DIR" >&2
        exit 1
    fi
}

run_root mkdir -p "$SERVICE_DIR/dependencies.d"
run_root install -m 755 "$PROJECT_DIR/service/run" "$SERVICE_DIR/run"
run_root install -m 644 "$PROJECT_DIR/service/type" "$SERVICE_DIR/type"
run_root touch "$SERVICE_DIR/dependencies.d/init-services"
run_root touch "$S6_DIR/user/contents.d/svc-projectfive"

# Re-register the service after a container rebuild when custom init scripts
# are supported and writable. Skip the copy when already running from there.
if [[ "$SCRIPT_PATH" != "$INIT_SCRIPT" ]]; then
    run_root mkdir -p "$(dirname "$INIT_SCRIPT")"
    run_root install -m 755 "$SCRIPT_PATH" "$INIT_SCRIPT"
fi

echo "Installed svc-projectfive. Start it with: s6-rc -u svc-projectfive"
