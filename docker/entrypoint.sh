#!/usr/bin/env bash
# Attempts real SocketCAN vcan interfaces; falls back to CANFORGE_BACKEND=virtual
# with a printed explanation if that fails -- expected on macOS Docker Desktop
# (LinuxKit's VM kernel has no CAN support at all), and normal on a real Linux
# host without the vcan module loaded/permitted. Not `set -e`: a failed vcan
# attempt is an expected, handled outcome here, not a fatal error.
set -uo pipefail

echo "canforge entrypoint: attempting real SocketCAN vcan0/vcan1/vcan2..."

if modprobe vcan 2>/dev/null \
    && ip link add vcan0 type vcan 2>/dev/null \
    && ip link add vcan1 type vcan 2>/dev/null \
    && ip link add vcan2 type vcan 2>/dev/null \
    && ip link set up vcan0 \
    && ip link set up vcan1 \
    && ip link set up vcan2; then
    echo "canforge entrypoint: real vcan0/vcan1/vcan2 are up -- CANFORGE_BACKEND=socketcan"
    export CANFORGE_BACKEND=socketcan
else
    echo "canforge entrypoint: real vcan setup failed -- most likely this container is"
    echo "running under Docker Desktop on macOS, whose LinuxKit VM kernel has no CAN"
    echo "support at all (no vcan module to load, full stop). On a real Linux host"
    echo "(e.g. GitHub Actions' ubuntu-latest runners) this path only fails if the"
    echo "vcan module genuinely isn't available. Either way:"
    echo "canforge entrypoint: falling back to CANFORGE_BACKEND=virtual"
    export CANFORGE_BACKEND=virtual
fi

exec "$@"
