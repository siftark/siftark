"""网络目标闸门（铁律 5）：全离线——resolver 一律注入 mock 或断言不应被调用。"""

from __future__ import annotations

import dataclasses
import socket

import pytest

from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy
from siftark.policy.network import NetworkForbidden, NetworkGuard, _inet_aton_value

PUBLIC_IP = "93.184.216.34"


def _resolver_returning(*addrs: str):
    def _resolve(host: str) -> list[str]:
        return list(addrs)

    return _resolve


def _forbid_resolution(host: str) -> list[str]:
    raise AssertionError(f"resolver must not be called for {host!r}")


def _guard(
    privacy_mode: str = "cloud_assisted",
    allowlist: tuple[str, ...] = ("http://127.0.0.1:8000",),
    resolver=None,
) -> NetworkGuard:
    policy = Policy.from_dict(DEFAULT_POLICY_DICT)
    policy = dataclasses.replace(
        policy,
        privacy_mode=privacy_mode,
        network=dataclasses.replace(
            policy.network, local_service_allowlist=list(allowlist)
        ),
    )
    return NetworkGuard(policy, resolver=resolver)


class TestFetchExternal:
    def test_public_https_allowed(self):
        guard = _guard(resolver=_resolver_returning(PUBLIC_IP))
        assert guard.check_url("https://example.com/article?utm=x", "fetch_external") is None

    def test_public_ipv4_literal_allowed_without_resolution(self):
        guard = _guard(resolver=_forbid_resolution)
        guard.check_url("https://93.184.216.34/media.mp4", "fetch_external")

    def test_public_ipv6_literal_allowed(self):
        guard = _guard(resolver=_forbid_resolution)
        guard.check_url("http://[2606:2800:220:1:248:1893:25c8:1946]/file", "fetch_external")

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/x",
            "http://127.8.9.10/x",
            "http://127.0.0.1./x",
            "http://0.0.0.0/x",
            "http://10.0.0.1/x",
            "http://100.64.0.1/x",
            "http://100.127.255.254/x",
            "http://172.16.0.5/x",
            "http://172.31.255.254/x",
            "http://192.0.2.1/x",
            "http://192.168.1.1/x",
            "http://198.18.0.1/x",
            "http://224.0.0.1/x",
            "http://240.0.0.1/x",
            "http://255.255.255.255/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]:8000/x",
            "http://[::]/x",
            "http://[fc00::12]/x",
            "http://[fe80::1]/x",
            "http://[ff02::1]/x",
            "http://[2001:db8::1]/x",
            "http://[2001::1]/x",
            "http://[2002:7f00:0001::]/x",
            "http://[64:ff9b::127.0.0.1]/x",
            "http://[64:ff9b::169.254.169.254]/x",
            "http://[64:ff9b:1::1]/x",
            "http://[::ffff:10.0.0.1]/x",
            "http://[::ffff:100.64.0.1]/x",
            "http://[::ffff:127.0.0.1]/x",
            "http://localhost:8000/x",
            "http://localhost./x",
            "http://api.localhost/x",
            "http://api.localhost./x",
        ],
    )
    def test_internal_targets_denied_without_resolution(self, url):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url(url, "fetch_external")
        assert excinfo.value.category == "internal_target"

    def test_domain_resolving_to_internal_ip_denied(self):
        guard = _guard(resolver=_resolver_returning("10.1.2.3"))
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("https://cdn.evil.example/video.mp4", "fetch_external")
        assert excinfo.value.category == "internal_target"

    def test_domain_with_any_internal_answer_denied(self):
        guard = _guard(resolver=_resolver_returning(PUBLIC_IP, "192.168.0.9"))
        with pytest.raises(NetworkForbidden):
            guard.check_url("https://mixed.example/a", "fetch_external")

    def test_domain_resolving_to_public_ip_allowed(self):
        guard = _guard(resolver=_resolver_returning(PUBLIC_IP))
        guard.check_url("https://ok.example/a", "fetch_external")

    def test_unparseable_resolution_result_denied_fail_closed(self):
        guard = _guard(resolver=_resolver_returning("not-an-ip"))
        with pytest.raises(NetworkForbidden):
            guard.check_url("https://weird.example/a", "fetch_external")

    def test_allowlisted_loopback_endpoint_still_denied_for_external_fetch(self):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden):
            guard.check_url("http://127.0.0.1:8000/v1/audio/transcriptions", "fetch_external")

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "ftp://example.com/f",
            "gopher://example.com/",
            "data:text/html,hello",
            "javascript:alert(1)",
        ],
    )
    def test_non_http_schemes_denied(self, url):
        guard = _guard()
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url(url, "fetch_external")
        assert excinfo.value.category == "scheme_forbidden"

    def test_url_without_host_denied(self):
        guard = _guard()
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("http:///nohost", "fetch_external")
        assert excinfo.value.category == "invalid_target"

    def test_unknown_purpose_rejected(self):
        guard = _guard()
        with pytest.raises(ValueError):
            guard.check_url("https://example.com/a", "download")


class TestLocalModel:
    def test_allowlisted_endpoint_allowed(self):
        guard = _guard(resolver=_forbid_resolution)
        assert (
            guard.check_url("http://127.0.0.1:8000/v1/audio/transcriptions", "local_model")
            is None
        )

    def test_other_loopback_port_denied(self):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("http://127.0.0.1:9999/x", "local_model")
        assert excinfo.value.category == "internal_target"

    def test_loopback_name_not_in_allowlist_denied(self):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden):
            guard.check_url("http://localhost:8000/v1/audio/transcriptions", "local_model")

    def test_default_port_mismatch_denied(self):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden):
            guard.check_url("http://127.0.0.1/x", "local_model")

    def test_public_endpoint_denied(self):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("https://api.openai.example/v1", "local_model")
        assert excinfo.value.category == "not_allowlisted"

    def test_scheme_checked_before_allowlist(self):
        guard = _guard()
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("file://127.0.0.1:8000/x", "local_model")
        assert excinfo.value.category == "scheme_forbidden"

    def test_out_of_range_port_denied(self):
        guard = _guard()
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("http://127.0.0.1:99999999/x", "local_model")
        assert excinfo.value.category == "invalid_target"


class TestStrictLocal:
    """privacy_mode == strict_local：local_model 依旧只认白名单（独立断言）。"""

    def test_allowlisted_endpoint_still_allowed(self):
        guard = _guard(privacy_mode="strict_local", resolver=_forbid_resolution)
        guard.check_url("http://127.0.0.1:8000/v1/audio/transcriptions", "local_model")

    def test_non_allowlisted_loopback_denied(self):
        guard = _guard(privacy_mode="strict_local", resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden):
            guard.check_url("http://127.0.0.1:9999/x", "local_model")

    def test_public_endpoint_denied(self):
        guard = _guard(privacy_mode="strict_local", resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("https://api.openai.example/v1", "local_model")
        assert excinfo.value.category == "not_allowlisted"

    def test_public_fetch_external_still_allowed(self):
        guard = _guard(privacy_mode="strict_local", resolver=_resolver_returning(PUBLIC_IP))
        guard.check_url("https://example.com/a", "fetch_external")


def test_forbidden_message_contains_only_category_and_url():
    guard = _guard()
    url = "http://169.254.169.254/latest/meta-data/iam/?token=SECRETTOKEN"
    with pytest.raises(NetworkForbidden) as excinfo:
        guard.check_url(url, "fetch_external")
    err = excinfo.value
    msg = str(err)
    assert err.category == "internal_target"
    assert url in msg  # URL 本身可以出现，便于排查
    assert msg.endswith(url)  # 除 category 与 URL 外不携带其他内容


class TestIpv4AlternateForms:
    """IPv4 变体形态（inet_aton 语义）必须按 IP 字面量判定（T12 网络闸门补齐）。

    ipaddress 只认规范点分十进制，但 OS 解析器还接受十进制整数/十六进制/
    八进制/短式变体。防护属性：这些形态不走 DNS 通道（注入式 resolver
    与真实客户端解析不能产生分歧——resolver 根本不被调用），内网变体
    直接 internal_target，公共变体字面量直判放行。
    全离线：resolver 一律 _forbid_resolution 或固定返回公共 IP 的 mock。
    """

    @pytest.mark.parametrize(
        "url",
        [
            "http://2130706433/x",       # 127.0.0.1 十进制整数
            "http://0x7f000001/x",       # 127.0.0.1 十六进制整数
            "http://0x7f.0.0.1/x",       # 逐段十六进制
            "http://0177.0.0.1/x",       # 逐段八进制
            "http://127.1/x",            # 短式（a.b → a.0.0.b）
            "http://127.0.0.1/x".replace("127.0.0.1", "0177.0000.0000.0001"),
            "http://3232235521/x",       # 192.168.1.1 十进制整数
            "http://0xc0a80101/x",       # 192.168.1.1 十六进制整数
            "http://2886729729/x",       # 172.16.0.1（0xAC100001）十进制
            "http://0xA9FEA9FE/x",       # 169.254.169.254 十六进制
            "http://0.0.0.1/x".replace("0.0.0.1", "0x00000001"),  # 0.0.0.1
        ],
    )
    def test_internal_variants_denied_as_literals(self, url):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url(url, "fetch_external")
        assert excinfo.value.category == "internal_target"

    def test_internal_variant_denied_for_local_model_without_resolution(self):
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("http://0x7f000001:8000/x", "local_model")
        assert excinfo.value.category == "internal_target"

    @pytest.mark.parametrize(
        "url",
        [
            "http://134744072/x",   # 8.8.8.8 十进制整数
            "http://0x08080808/x",  # 8.8.8.8 十六进制整数
            "http://8.8/x",         # 8.0.0.8 公共短式
        ],
    )
    def test_public_variants_allowed_as_literals(self, url):
        guard = _guard(resolver=_forbid_resolution)
        assert guard.check_url(url, "fetch_external") is None

    def test_permissive_injected_resolver_cannot_greenlight_loopback_variant(self):
        """关键防护属性：即便注入只回公共 IP 的 resolver，回环变体仍被拒——
        变体是字面量，guard 直判，resolver 不参与。"""
        guard = _guard(resolver=_resolver_returning(PUBLIC_IP))
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url("http://2130706433/x", "fetch_external")
        assert excinfo.value.category == "internal_target"

    def test_malformed_variants_fall_back_to_resolution(self):
        """不是合法变体的串仍走 DNS 通道（既有语义不变）。"""
        guard = _guard(resolver=_resolver_returning(PUBLIC_IP))
        guard.check_url("https://0x.example.com/a", "fetch_external")
        guard = _guard(resolver=_resolver_returning("127.0.0.1"))
        with pytest.raises(NetworkForbidden):
            guard.check_url("https://256.1.1.1.example/a", "fetch_external")

    def test_short_form_last_part_width_semantics(self):
        """少于 4 段时末段按剩余位宽（a.b → 24 位）——0x7f.1 即 127.0.0.1。"""
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden):
            guard.check_url("http://0x7f.1/x", "fetch_external")

    @pytest.mark.parametrize(
        "url",
        [
            "http://[::ffff:0x7f000001]/x",   # 坏括号 IPv6（urlsplit 自抛 ValueError）
            "http://[fe80::1%25en0]/x",        # zone-id 编码形态
            "http://[unbalanced/x",            # 未闭合括号
        ],
    )
    def test_malformed_url_raises_network_forbidden_not_valueerror(self, url):
        """T12 审查 LOW：畸形 URL 必须落 NetworkForbidden(invalid_target)
        脱敏类别，不得让裸 ValueError 逃逸闸门（web 管道只捕
        FetchError/NetworkForbidden，逃逸会让 job 卡 probing）。"""
        guard = _guard(resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden) as excinfo:
            guard.check_url(url, "fetch_external")
        assert excinfo.value.category in ("invalid_target", "internal_target")

    def test_parser_matches_os_inet_aton_on_documented_forms(self):
        """纯 Python 实现与 OS inet_aton 在文档化变体形态上逐一等价
        （平台无 inet_aton 时跳过；本项目主平台 darwin 恒可对照）。"""
        inet_aton = getattr(socket, "inet_aton", None)
        if inet_aton is None:
            pytest.skip("platform without socket.inet_aton")
        forms = [
            "2130706433", "0x7f000001", "0x7f.0.0.1", "0177.0.0.1", "127.1",
            "8.8", "1.2.3", "10.1", "0xA9FEA9FE", "0177.0000.0000.0001",
        ]
        for form in forms:
            value = _inet_aton_value(form)
            assert value is not None, form
            ours = socket.inet_ntoa(value.to_bytes(4, "big"))
            assert ours == socket.inet_ntoa(inet_aton(form)), form

    @pytest.mark.parametrize("bad", ["+127.0.0.1", "1_27.0.0.1", "0x+7f.0.0.1", "0x7_f.0.0.1"])
    def test_inet_aton_rejects_signs_and_underscores(self, bad):
        assert _inet_aton_value(bad) is None


class TestAllowlistAndPinnedHelpers:
    @pytest.mark.parametrize(
        "entry,target",
        [
            ("http://169.254.169.254:80", "http://169.254.169.254/latest/meta-data"),
            ("http://192.168.1.1:8000", "http://192.168.1.1:8000/v1"),
            ("http://93.184.216.34:8000", "http://93.184.216.34:8000/v1"),
            ("http://100.64.0.1:8000", "http://100.64.0.1:8000/v1"),
        ],
    )
    def test_non_loopback_allowlist_entries_ignored(self, entry, target):
        guard = _guard(allowlist=(entry,), resolver=_forbid_resolution)
        with pytest.raises(NetworkForbidden):
            guard.check_url(target, "local_model")

    def test_resolve_public_ips_rejects_nat64_and_trailing_dot_localhost(self):
        guard = _guard(resolver=_forbid_resolution)
        for host in ("64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::1", "localhost."):
            with pytest.raises(NetworkForbidden) as excinfo:
                guard.resolve_public_ips(host, f"http://{host}/")
            assert excinfo.value.category == "internal_target"

    def test_make_pinned_client_disables_env_and_blocks_internal_redirect(self):
        import httpx

        from siftark.policy.network import (
            PinnedHttpTransport,
            ResponseTooLarge,
            make_pinned_client,
            read_bounded_bytes,
        )

        guard = _guard(resolver=_resolver_returning(PUBLIC_IP))
        with make_pinned_client(guard, timeout=5.0, headers={"X-Test": "1"}) as client:
            assert client._trust_env is False
            assert isinstance(client._transport, PinnedHttpTransport)
            with pytest.raises(NetworkForbidden) as excinfo:
                client.get("http://100.64.0.1/secret")
            assert excinfo.value.category == "internal_target"

        ok = httpx.Response(200, content=b"hello", headers={"Content-Length": "5"})
        assert read_bounded_bytes(ok, 10, label="body") == b"hello"

        big_cl = httpx.Response(200, content=b"abcdef", headers={"Content-Length": "6"})
        with pytest.raises(ResponseTooLarge):
            read_bounded_bytes(big_cl, 5, label="body")

        class _Chunked(httpx.SyncByteStream):
            def __iter__(self):
                yield b"abc"
                yield b"def"

        big_stream = httpx.Response(200, stream=_Chunked())
        with pytest.raises(ResponseTooLarge):
            read_bounded_bytes(big_stream, 5, label="stream")

    def test_pinned_backend_dns_cache_ttl_and_keepalive_default(self, monkeypatch):
        import httpcore

        from siftark.policy import network as net_mod
        from siftark.policy.network import (
            DNS_PIN_CACHE_TTL_S,
            PinnedHttpTransport,
            _PinnedHttpBackend,
        )

        assert DNS_PIN_CACHE_TTL_S == 15.0
        clock = [50.0]
        monkeypatch.setattr(net_mod.time, "monotonic", lambda: clock[0])
        calls: list[str] = []
        mode = ["public"]

        def resolver(host: str) -> list[str]:
            calls.append(host)
            if mode[0] == "private":
                return ["127.0.0.1"]
            if mode[0] == "fail":
                raise socket.gaierror("boom")
            return [PUBLIC_IP]

        connected: list[str] = []

        def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
            connected.append(host)
            if mode[0] == "conn_fail":
                raise httpcore.ConnectError("down")
            return object()

        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect)
        guard = _guard(resolver=resolver)
        transport = PinnedHttpTransport(guard)
        assert transport._pool._max_keepalive_connections == 8
        transport.close()

        backend = _PinnedHttpBackend(guard, dns_cache_ttl=999.0)  # clamped to <= 15s
        assert backend._dns_cache_ttl == 15.0
        backend.connect_tcp("cache.example.com", 443)
        clock[0] += 14.0
        backend.connect_tcp("cache.example.com", 443)
        assert len(calls) == 1  # cached hit within TTL
        assert connected == [PUBLIC_IP, PUBLIC_IP]

        clock[0] += 2.0  # past 15s TTL
        mode[0] = "private"
        with pytest.raises(NetworkForbidden):
            backend.connect_tcp("cache.example.com", 443)
        assert len(calls) == 2

        # Private lookup must never be cached.
        mode[0] = "public"
        backend.connect_tcp("cache.example.com", 443)
        assert len(calls) == 3

        # Failed lookup must never be cached.
        mode[0] = "fail"
        with pytest.raises(socket.gaierror):
            backend.connect_tcp("fail.example.com", 443)
        mode[0] = "public"
        backend.connect_tcp("fail.example.com", 443)
        assert calls.count("fail.example.com") == 2

        # Connect failure invalidates cached entry.
        mode[0] = "conn_fail"
        with pytest.raises(httpcore.ConnectError):
            backend.connect_tcp("cache.example.com", 443)
        mode[0] = "public"
        backend.connect_tcp("cache.example.com", 443)
        assert calls.count("cache.example.com") == 4
