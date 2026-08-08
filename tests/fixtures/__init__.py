"""Shared test fixtures."""

from __future__ import annotations

import os

# tests/unit/ always hardcodes backend="virtual" (deliberately -- pure logic,
# no vcan, ever). tests/integration/ and tests/system/ read this instead,
# so CI's test-vcan job can point them at real kernel SocketCAN interfaces
# (vcan0/vcan1/vcan2, brought up by the CI job itself) by setting
# CANFORGE_TEST_BACKEND=socketcan, while every other run -- including this
# project's macOS dev machine, which cannot bring up real vcan at all --
# defaults to "virtual". See README Development and .github/workflows/ci.yml.
TEST_BACKEND = os.environ.get("CANFORGE_TEST_BACKEND", "virtual")
