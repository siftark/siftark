"""tests/backfill 公共夹具：全部离线，tmp_path 假库根 + 自制 fixture 文本。

纪律：测试绝不读写真实库根 ``~/Documents/Siftark Library/``。下列文本只
复刻真实格式的**形状**（H1 + ``- **键**: 值`` 元数据 + 结构 H2 + 全文
归档 ``---`` 分隔线 + 正文内嵌标题/code fence），内容全部自制。
"""

from dataclasses import dataclass
from pathlib import Path

import pytest

from siftark.catalog import init_db

#: 自制快照字节（不要求真是 webp，离线测试只关心字节级不变与哈希现算）
SNAPSHOT_BYTES = b"fake-webp-bytes-for-offline-tests-0123456789"


@dataclass(frozen=True)
class ArticleTexts:
    """自制 fixture 文本集（覆盖任务简报要求的全部变体）。"""

    #: 标准件：全字段 + 快照 + 归档时状态节 + 说明段内嵌代码块 +
    #: 正文内嵌 H1/H2 与 code fence
    standard: str
    #: 变体：缺快照/缺作者
    minimal: str
    #: 缺 URL（无法定身份）
    no_url: str
    #: URL 带 utm（identity 集成：submitted_url 原串 vs native_id 清洗后）
    utm: str
    #: 短链（identity 未注入展开器 → 登记失败，不猜）
    short_link: str
    #: 只有元数据、无任何结构节（宽容：full_text 为空）
    bare: str
    #: 首行非 H1
    not_h1: str
    #: 空文件 / 纯空白
    empty: str
    whitespace: str


STANDARD_ARTICLE = """\
# 自制测试文章标题

- **URL**: https://example.com/posts/alpha
- **类型**: #post #教程
- **作者**: 测试作者
- **发布日期**: 2026-05-21（最后回复 2026-09-19）
- **归档日期**: 2026-10-04
- **快照**: ![快照](../assets/alpha-slug/2026-10-04-顶部.webp)

## 归档时状态

- 登录墙后抓取，全文含代码块。

## 要点摘录

1. **第一要点**：要点一正文。
2. 第二要点正文。

## 关键段落原文

> 引用段落一。

## 全文归档

以下为归档时全文（自制 fixture），来源 https://example.com/posts/alpha ，截取时间 2026-10-04。
说明段内嵌代码块：

```text
---
## 要点摘录
```

真实分隔线前的说明尾行。

---

# 原文大标题

正文第一段。

## 原文小节标题

正文第二段，含[链接](https://example.com/x)。

```bash
# 代码块里的 # 与 ## 不当结构节
echo hello
```

正文尾段。
"""

MINIMAL_ARTICLE = """\
# 无快照无作者文章

- **URL**: https://example.com/posts/beta
- **类型**: #post
- **发布日期**: 2026-07-01
- **归档日期**: 2026-10-01

## 要点摘录

- 唯一要点。

## 全文归档

说明段。

---

只有一段正文。
"""

NO_URL_ARTICLE = """\
# 缺 URL 文章

- **类型**: #post
- **作者**: 某作者

## 全文归档

说明段。

---

正文一段。
"""

UTM_ARTICLE = """\
# 带 utm 文章

- **URL**: https://example.com/page?utm_source=feed&utm_medium=rss
- **类型**: #post
- **归档日期**: 2026-10-02

## 全文归档

说明段。

---

utm 正文段。
"""

SHORT_LINK_ARTICLE = """\
# 短链文章

- **URL**: https://bit.ly/abc123
- **类型**: #video

## 全文归档

说明段。

---

正文一段。
"""

BARE_ARTICLE = """\
# 只有元数据

- **URL**: https://example.com/only-meta
- **作者**: 裸作者
"""

NOT_H1_ARTICLE = """\
这不是标题开头

- **URL**: https://example.com/bad
"""


@pytest.fixture
def texts() -> ArticleTexts:
    return ArticleTexts(
        standard=STANDARD_ARTICLE,
        minimal=MINIMAL_ARTICLE,
        no_url=NO_URL_ARTICLE,
        utm=UTM_ARTICLE,
        short_link=SHORT_LINK_ARTICLE,
        bare=BARE_ARTICLE,
        not_h1=NOT_H1_ARTICLE,
        empty="",
        whitespace="   \n\n\t\n",
    )


@pytest.fixture
def db(tmp_path):
    """已建到最新版本的 catalog 连接（用后关闭）。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    yield conn
    conn.close()


@pytest.fixture
def make_library(tmp_path):
    """造一个含空 articles/ 目录的假库根。"""

    def _make() -> Path:
        root = tmp_path / "library"
        (root / "articles").mkdir(parents=True)
        return root

    return _make


@pytest.fixture
def write_article():
    """往假库根 articles/ 写一篇文章文本，返回文件路径。"""

    def _write(root: Path, filename: str, text: str) -> Path:
        target = root / "articles" / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    return _write


@pytest.fixture
def write_snapshot():
    """往假库根写一个快照 webp 字节文件（库根相对路径），返回文件路径。"""

    def _write(root: Path, rel: str, data: bytes = SNAPSHOT_BYTES) -> Path:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    return _write
