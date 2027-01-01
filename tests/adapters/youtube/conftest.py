"""tests/adapters/youtube 公共夹具：全部离线，零网络，零真实 yt-dlp，零 ~/.secrets。

- runner 一律用 FakeRunner（记录调用，可注入错误；YouTube 零凭证——runner
  根本没有 cookie 参数，凭证纪律测试断言「无凭证面」而非「凭证不泄漏」）；
- subprocess 层测试 monkeypatch runner 模块里的 subprocess.run；
- 库根用 tmp_path，绝不触碰真实库根 ~/Documents/Siftark Library/。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from siftark.adapters.youtube import capture_youtube_video
from siftark.adapters.youtube.runner import YtDlpCallError
from siftark.catalog import init_db
from siftark.identity import parse
from siftark.jobs import JobQueue, SubmitResult
from siftark.policy import Policy, PolicyEngine, load_policy
from siftark.policy.default import DEFAULT_POLICY_DICT

FIXTURES_DIR = Path(__file__).parent / "fixtures"

#: 11 字符视频号（合法形态；探测/下载 URL 由它重建）
VIDEO_ID = "dQw4w9WgXcQ"
WATCH_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
#: 提交原串形态（youtu.be 短链 + 播放定位参数 t；canonical 重建只保留视频号）
YT_SUBMITTED_URL = f"https://youtu.be/{VIDEO_ID}?t=42"
#: 播放列表页（identity 层解析为平台 native_id=list token）
PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLxyz1234567890abcde"


@pytest.fixture
def load_fixture_json() -> Callable[[str], dict]:
    """按文件名读 fixture JSON 为 dict（深拷贝语义：每次重新加载）。"""

    def _load(name: str) -> dict:
        return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))

    return _load


@pytest.fixture
def load_fixture_text() -> Callable[[str], str]:
    """按文件名读 fixture 文本。"""

    def _load(name: str) -> str:
        return (FIXTURES_DIR / name).read_text(encoding="utf-8")

    return _load


@pytest.fixture
def policy_obj(tmp_path: Path) -> Policy:
    """默认 policy.json（§3.4）加载出的 Policy（与 tests/adapters/bilibili 同构）。"""
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps(DEFAULT_POLICY_DICT, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return load_policy(policy_path)


@pytest.fixture
def db(tmp_path: Path, policy_obj: Policy):
    """（conn, queue）一套：tmp_path 临时 catalog + 同连接的 JobQueue。"""
    conn: sqlite3.Connection = init_db(tmp_path / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy_obj))
    yield conn, queue
    conn.close()


@pytest.fixture
def submit_yt(db):
    """把 YouTube URL 提交进队列 → SubmitResult 工厂（默认规范 watch 直链）。"""
    _, queue = db

    def _submit(url: str = WATCH_URL) -> SubmitResult:
        result = queue.submit(parse(url))
        assert not result.duplicate
        return result

    return _submit


@pytest.fixture
def run_capture(db, tmp_path):
    """capture_youtube_video 的快捷入口（tmp 假库根；零 policy 参数——适配器零凭证）。"""
    conn, queue = db

    def _run(result: SubmitResult, *, runner=None, **kwargs):
        return capture_youtube_video(
            conn,
            queue,
            result.job_id,
            library_root=tmp_path,
            runner=runner,
            **kwargs,
        )

    return _run


class FakeRunner:
    """离线假 runner：duck-type YtDlpRunner，记录调用（零凭证面）。"""

    def __init__(
        self,
        meta: dict | None = None,
        *,
        probe_error: YtDlpCallError | None = None,
        download_error: YtDlpCallError | None = None,
        subtitle_text: str | None = None,
        subtitle_name: str = "subtitle_sample.vtt",
        version: str = "2026.07.04",
    ) -> None:
        self.dump_calls: list[dict] = []
        self.download_calls: list[dict] = []
        self._meta = meta
        self._probe_error = probe_error
        self._download_error = download_error
        self._subtitle_text = (
            subtitle_text
            if subtitle_text is not None
            else (FIXTURES_DIR / subtitle_name).read_text(encoding="utf-8")
        )
        self._version = version

    def dump_single_json(self, url: str) -> dict:
        self.dump_calls.append({"url": url})
        if self._probe_error is not None:
            raise self._probe_error
        assert self._meta is not None
        return json.loads(json.dumps(self._meta))  # 深拷贝防可变共享

    def download_subtitle(self, url: str, lang_key: str, *, auto: bool, dest):
        self.download_calls.append({"url": url, "lang": lang_key, "auto": auto})
        if self._download_error is not None:
            raise self._download_error
        suffix = ".json3" if self._subtitle_text.lstrip().startswith("{") else ".vtt"
        path = Path(dest).parent / f"{dest.name}.{lang_key}{suffix}"
        path.write_text(self._subtitle_text, encoding="utf-8")
        return path

    def version(self) -> str:
        return self._version


@pytest.fixture
def fake_runner(load_fixture_json):
    """默认 FakeRunner 工厂（默认带人工 zh-Hans 字幕的样本）。"""

    def _make(
        meta: dict | None = None,
        meta_fixture: str | None = "dump_manual.json",
        **kwargs,
    ) -> FakeRunner:
        if meta is None and meta_fixture is not None:
            meta = load_fixture_json(meta_fixture)
        return FakeRunner(meta, **kwargs)

    return _make
