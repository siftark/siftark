"""Verify PinnedMediaTransport enables bounded keepalive while preserving SSRF guards."""

from __future__ import annotations

from pathlib import Path

import pytest

from siftark.media.safe_media import MediaPolicy, PinnedMediaTransport
from siftark.policy import NetworkForbidden, NetworkGuard, load_policy
from siftark.policy.default import write_default_policy


def test_pinned_media_transport_keepalive_and_ssrf_invariants(tmp_path: Path) -> None:
    policy_path = write_default_policy(tmp_path / "policy.json")
    policy = load_policy(policy_path)
    guard = NetworkGuard(policy, resolver=lambda _host: ["93.184.216.34"])
    media_policy = MediaPolicy(allowed_hosts=frozenset({"cdn.example.com"}), https_only=True)

    transport = PinnedMediaTransport(guard, media_policy)
    try:
        assert transport._pool._max_connections == 4
        assert transport._pool._max_keepalive_connections == 4
        # Host check still enforces allowlist and HTTPS-only port invariant
        with pytest.raises(NetworkForbidden):
            transport._pool._network_backend._host_check("evil.example.com", 443)
        with pytest.raises(NetworkForbidden):
            transport._pool._network_backend._host_check("cdn.example.com", 80)
    finally:
        transport.close()
