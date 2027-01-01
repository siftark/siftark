"""CLI 冒烟：clipctl vision-sample（mock transport + mock ffmpeg，零真实网络）。

负例（主验收）：快照未批 vision → 退出码 1 + approve 提示 + 零 HTTP；
正例：默认快照已授权（policy permissions_default）→ 真 provider（MockTransport）
全链 → completed 输出；policy.llm 缺块 → provider 不可用如实退出 1。

T00 纪律：key 一律落**显式临时 secrets 根**（tmp_path/secrets），不经
``~`` 展开也不改 HOME；服务内构造的 provider 经 orchestrator 构造点注入
同一临时根的 secrets_dir（read_secret 根内校验通过）。
"""

from __future__ import annotations

import copy
from pathlib import Path

import httpx
import pytest
from test_sample import CountingTransport, install_vision_ffmpeg_fakes, seed_vision_library

from siftark.policy.default import DEFAULT_POLICY_DICT

TEST_KEY = "test-vision-key"


def _policy_doc(
    *,
    vision_default: bool,
    cloud_default: bool,
    llm: bool,
    key_ref: str | None = None,
) -> dict:
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["permissions_default"] = {
        "asr": False,
        "vision": vision_default,
        "cloud_processing": cloud_default,
    }
    if llm:
        if not key_ref:
            # T00：禁止缺省 ~ 展开落真实 secrets——llm 用例必须显式给临时 key_ref
            raise ValueError("llm=True 必须显式传临时 key_ref（tmp 下的绝对路径）")
        doc["llm"] = {
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "key_ref": key_ref,
        }
    return doc


def _inject_tmp_secrets(monkeypatch: pytest.MonkeyPatch, secrets_root: Path) -> None:
    """显式临时 secrets 根注入：服务内默认构造的 DeepSeekVisionProvider
    从该根读 key（read_secret 根内校验），全程 HOME 无关。"""
    import siftark.service.orchestrator as orch

    real_cls = orch.DeepSeekVisionProvider
    monkeypatch.setattr(
        orch,
        "DeepSeekVisionProvider",
        lambda policy, transport=None: real_cls(
            policy, transport=transport, secrets_dir=str(secrets_root)
        ),
    )


@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """假 DNS：NetworkGuard 默认解析器不触发真实查询（离线纪律）。"""
    monkeypatch.setattr(
        "siftark.policy.network._default_resolver", lambda host: ["93.184.216.34"]
    )


def _ocr_transport() -> CountingTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "画面文字导航栏"}}]}
        )

    return CountingTransport(handler)


def test_cli_vision_sample_unauthorized_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_dns: None,
    capsys,
) -> None:
    from siftark.cli.app import main

    install_vision_ffmpeg_fakes(monkeypatch)
    transport = _ocr_transport()
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", transport)
    key_root = tmp_path / "secrets"
    _inject_tmp_secrets(monkeypatch, key_root)
    # 采集 job 快照未批 vision（seed 的授权参数），policy 配好 llm（provider 可构造）
    seed = seed_vision_library(
        tmp_path,
        vision=False,
        policy_doc=_policy_doc(
            vision_default=False,
            cloud_default=True,
            llm=True,
            key_ref=str(key_root / "deepseek_api_key"),
        ),
    )

    code = main(["vision-sample", "--root", str(seed.library_root), seed.resource_id])

    assert code == 1
    err = capsys.readouterr().err
    assert "视觉抽帧未授权" in err
    assert f"approve --resource {seed.resource_id} --scopes vision" in err
    assert transport.sent == []  # 未授权 = 零 HTTP（铁律 1）
    assert TEST_KEY not in err


def test_cli_vision_sample_full_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_dns: None,
    capsys,
) -> None:
    from siftark.cli.app import main

    install_vision_ffmpeg_fakes(monkeypatch)
    transport = _ocr_transport()
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", transport)
    key_root = tmp_path / "secrets"
    _inject_tmp_secrets(monkeypatch, key_root)
    # 默认快照已授权（policy permissions_default vision+cloud 双开）：
    # 继承进视觉 job，无需 approve
    seed = seed_vision_library(
        tmp_path,
        policy_doc=_policy_doc(
            vision_default=True,
            cloud_default=True,
            llm=True,
            key_ref=str(key_root / "deepseek_api_key"),
        ),
    )

    code = main(
        ["vision-sample", "--root", str(seed.library_root), "--frames", "3", seed.resource_id]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "状态: completed" in out
    assert "抽样口径: 均匀抽样 3 帧" in out and "非逐帧" in out
    assert "帧数: 3" in out
    assert "OCR documents 行数: 3" in out
    assert out.count("帧资产: captures/") == 3
    assert TEST_KEY not in out
    # 每帧恰好一次云端 OCR 调用；key 只进请求头
    assert len(transport.sent) == 3
    auth = {r.headers.get("Authorization") for r in transport.sent}
    assert auth == {f"Bearer {TEST_KEY}"}
    # documents 真实入库（可检索）
    rows = seed.conn.execute(
        "SELECT COUNT(*) FROM documents WHERE capture_id=? AND ord >= 1000000",
        (seed.capture_id,),
    ).fetchone()[0]
    assert rows == 3


def test_cli_vision_sample_without_llm_policy_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_dns: None,
    capsys,
) -> None:
    """policy.llm 缺块：无云端 provider，如实退出 1（绝不本地兜底，P09）。"""
    from siftark.cli.app import main

    install_vision_ffmpeg_fakes(monkeypatch)
    seed = seed_vision_library(tmp_path, policy_doc=_policy_doc(
        vision_default=True, cloud_default=True, llm=False))

    code = main(["vision-sample", "--root", str(seed.library_root), seed.resource_id])

    assert code == 1
    err = capsys.readouterr().err
    assert "视觉 provider 不可用" in err


def test_cli_vision_sample_unknown_resource(monkeypatch, tmp_path, fake_dns, capsys) -> None:
    from siftark.cli.app import main

    seed = seed_vision_library(tmp_path)
    code = main(["vision-sample", "--root", str(seed.library_root), "0" * 26])

    assert code == 1
    assert "资源不存在" in capsys.readouterr().err
