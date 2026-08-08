# canforge container image.
#
# Exists because this project's dev machine is macOS, where Docker Desktop's
# LinuxKit VM has no CAN kernel support at all (no vcan module, no way to add
# one) -- so this image can never bring up real SocketCAN vcan interfaces on
# that machine, only --backend virtual. On a real Linux host (including
# GitHub Actions' ubuntu-latest runners) the container's own entrypoint
# attempts real vcan first and only falls back if that genuinely fails --
# see docker/entrypoint.sh and README Development.
FROM python:3.12-slim

# iproute2: `ip link` for real vcan interface management, when available.
# kmod: `modprobe`, to attempt loading the vcan kernel module.
RUN apt-get update && apt-get install -y --no-install-recommends \
    iproute2 \
    kmod \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

WORKDIR /app

# Dependencies first, layered separately from source, so editing source
# doesn't invalidate the (slow) dependency-install layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

COPY . .
RUN uv sync --frozen

COPY docker/entrypoint.sh /usr/local/bin/canforge-entrypoint.sh
RUN chmod +x /usr/local/bin/canforge-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/canforge-entrypoint.sh"]

# The real HCRL dataset (data/raw/) and its processed drive-cycle files
# (data/processed/) are both registration-gated / gitignored and never
# baked into this image (see .dockerignore) -- so the default command runs
# the full test suite (unit + integration + system, all --backend virtual
# internally, real vcan or not) rather than a real-data simulation run,
# which needs data/raw fetched and prepared first. See README Quickstart
# for running a real simulation outside Docker.
CMD ["uv", "run", "pytest", "tests/unit", "tests/integration", "tests/system", "-q"]
