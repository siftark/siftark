<p align="center">
  <img src="./docs/assets/readme-banner.png" alt="纸燕 · Siftark — 本地优先的 macOS 原生 AI 知识库与 MCP 记忆库" width="100%" />
</p>

<p align="center">
  <a href="./README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <a href="./LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" /></a>
  <img alt="Desktop: macOS Apple Silicon" src="https://img.shields.io/badge/桌面端-macOS_Apple_Silicon-1A1816.svg" />
  <img alt="CLI & MCP: macOS / Linux" src="https://img.shields.io/badge/CLI_%26_MCP-macOS_%7C_Linux-27795C.svg" />
  <img alt="Release: v0.1.1" src="https://img.shields.io/badge/Release-v0.1.1-C93B2B.svg" />
</p>

# 纸燕 · Siftark

**纸燕（Siftark）** 是一款基于 **Rust（GPUI + Metal）** 与 **Python** 构建的本地优先 AI 知识库与 [MCP](https://modelcontextprotocol.io/) 记忆库。

把网页文章、GitHub 仓库、RSS/OPML 订阅、X 帖子、YouTube 字幕与本地音视频文件收进本机不可变归档中：支持全文与本地向量混合检索、带出处核验的伴读问答、精准保留代码与技术单位的英译中全文翻译，并通过受控的人类确认审批机制安全接入 **Claude Desktop**、**Claude Code**、**Cursor** 和 **Codex**。

---

## 为什么做纸燕？

市面上的开源剪藏工具大多是 Docker 自建网页应用，需要维护容器、数据库和反向代理；云端稍后读工具则把你的资料锁在他人服务器上，且 AI 摘要往往难以追溯原文出处。纸燕选择了另一条路线：

- **开箱即用的原生桌面，而非服务器运维**：下载约 `160 MiB` 的 macOS DMG 安装包（解压后 `.app` 约 `285 MiB`，内置约 `70 MiB` `onnxruntime` 运行时）即可直接运行，底层只是本机目录里的 SQLite 索引库（Schema v9）与 SHA-256 校验的不可变原件，随时可备份、可校验、可脱敏导出为 Markdown/JSON。
- **有据可查的 AI，而非泛泛总结**：问答与摘要由 Pydantic AI 与 `OutputGuardrail` 严格核验引用出处，多篇资料存在分歧时会并列呈现而非强行抹平；英译中全文翻译原生保护 CommonMark 代码围栏、行内代码、签名链接及技术单位（如 `10x+`、`2m31s`、`390px`、`v2.1.210`）。
- **默认克制的 Agent 边界**：提供 19 项结构化 MCP 工具，默认仅返回 200 字以内摘要片段与分页正文；外部 Agent 只能发起语音转写或视觉分析等高成本操作的**申请**，绝不能越权自批准，所有敏感执行必须由你在桌面确认卡片上亲手点击批准。
- **工程级安全与隐私底线**：图片抓取内置 Pinned-IP 防 SSRF 内核，全链路自动脱敏 URL 查询参数与凭据，命令计算运行在 macOS Seatbelt 断网沙箱内，浏览器扩展坚持零 Cookie DOM 剪藏。

> **Wave 1 阶段坦诚说明**
> - 桌面端目前支持 **macOS（Apple Silicon）**，界面语言为简体中文；Python 引擎、命令行（`siftark`）与 19 项 MCP 服务同时支持 **macOS 与 Linux**（Linux 下向量模型缓存走 `$XDG_CACHE_HOME/siftark/...` 或 `~/.cache/siftark/...`；建议显式设置 `SIFTARK_LIBRARY_ROOT`、`SIFTARK_CONFIG_PATH` 与 `SIFTARK_SECRETS_DIR`）。
> - Wave 1 发布包采用免费自签名（需首次执行一行解除隔离命令），浏览器扩展以解压包形式加载；Apple 开发者公证、Homebrew Cask、Chrome Web Store 上架及完整英文桌面界面已排入 **Wave 2 路线图**。
> - 坚持纯本地架构，`v0.1.1` 不提供云端账号同步或移动端 App。

---

## 核心能力（极简合规核心）

- **干净可控的内容收录**
  - **通用网页**：提取清晰正文，支持懒加载图片补图，并可通过浏览器扩展将 `<canvas>` / `<svg>` 图表静态栅格化为 PNG 归档。
  - **GitHub 仓库**：匿名获取仓库元信息与 README 档案卡，自动清洗危险 HTML 与重写相对链接（不克隆仓库、不下载压缩包）。
  - **RSS / Atom 与 OPML 收件箱**：库内独立 OPML 订阅清单，受控公开拉取、自动去重与批量筛选（`⌘4`）。
  - **X（Twitter）**：支持公开帖子 oEmbed 抓取，以及用户主动触发的浏览器扩展剪藏（保存已展开正文、引用帖、配图与作者回复，评论区独立隔离存储，绝不混入正文与 AI 摘要）。
  - **YouTube**：零 Cookie 获取单条公开视频字幕与静态封面，支持精确 `?t=` 时间码跳播与无痕 `youtube-nocookie.com` 应用内嵌播放（零本地视频缓存）。
  - **本地文件与音视频导入**：支持导入本地 HTML、Markdown、图片及音视频文件，完整保留原件哈希与版本历史。
- **三栏原生 Metal 阅读工作台**
  - 基于 Rust `gpui` 与 `gpui-component` 原生绘制，提供浅色 / 深色双主题。
  - 五大核心视图：**全部收藏（`⌘1`）**、**今日选读（`⌘2`）**、**摘录本（`⌘3`）**、**订阅收件（`⌘4`）**、**浏览器剪藏（`⌘5`）**。
  - 右侧伴读问答栏自动锁定当前文章或专题范围，支持段落摘录、两段对照、历史版本切换与脱敏导出。
- **检索、模型与费用透明**
  - **混合检索**：默认使用 SQLite FTS5 即时关键词检索（零额外内存开销）；按需下载 **`Qwen3-Embedding-0.6B`** 即可启用本地 1024 维语义检索。
  - **本地模型 + 云端自带 Key**：开箱支持 **Ollama**、**LM Studio**、**oMLX** 等本地 OpenAI 兼容服务，也支持自带 **DeepSeek**、**OpenAI**、**Anthropic** 等云端接口；支持按模型配置上下文窗口与思考档位，内置本地 Token 与费用账本。
  - **可选联网搜索**：默认纯本地查库；需要时可自配 **Tavily**、**Brave Search** 或自建 **SearXNG** API（联网结果与本地出处严格区分标注）。
- **多浏览器 MV3 剪藏扩展**
  - 支持 **Chrome**、**Arc**、**Brave**、**Edge**、**Vivaldi** 与 **Chromium**。
  - 仅在用户主动操作时读取当前标签页可见内容，内置离线队列，通过单包标准输入输出原生消息（`app.siftark.clipper`）传回本地，不在本机监听任何网络端口。

---

## 5 分钟快速上手

### 第一步：安装 macOS 桌面端（Apple Silicon）

前往 [GitHub Releases](https://github.com/siftark/siftark/releases) 下载 `Siftark-0.1.1-arm64.dmg`（压缩包约 `162 MiB`，解压后 `.app` 约 `285 MiB`；可用同目录 `SHA256SUMS.txt` 校验），将 **Siftark.app** 拖入 `/Applications` 文件夹。

> **关于 macOS 首次打开提示（Gatekeeper 解除隔离）**
> Wave 1 版本使用免费自签名，暂未购买 Apple 开发者公证，首次打开时系统会提示「无法验证开发者」或「已损坏」。请打开终端执行以下一行命令解除下载隔离属性后再启动：
>
> ```bash
> xattr -dr com.apple.quarantine /Applications/Siftark.app
> ```
>
> 如果你更倾向从源码自行编译与打包，可参考 [构建与打包指南](./docs/BUILD.md)。

### 第二步：60 秒免配置体验「示例库（Sample Vault）」

首次打开纸燕，直接点击进入内置的 **示例库（Sample Vault）**（或指定你自己的本地资料库文件夹，路径配置保存在 `~/Library/Application Support/Siftark/config.json`）。

无需填写任何 API Key，也不用等待模型下载，你就能立即体验三栏 Metal 界面、今日选读（`⌘2`）、摘录对照（`⌘3`）、订阅收件（`⌘4`）和即时关键词检索（`⌘K`）。

### 第三步：配置 AI 模型（本地 Ollama 或自带 API Key）

进入应用内的 **设置 → AI 与用量**：

- **零云端费用（推荐先试）**：选择 **Ollama**（`http://127.0.0.1:11434/v1`）、**LM Studio**（`http://127.0.0.1:1234/v1`）或 **oMLX**，填入本地模型名称即可。
- **云端自带 Key**：选择 **DeepSeek**、**OpenAI**、**Anthropic** 或任意 OpenAI 兼容服务，填入 API Key 即可开启伴读问答、引用摘要与英译中全文翻译；填写各模型单价后可在本地查看每日与累计费用估算。
- **按需启用本地语义检索**：在设置中按需下载 `Qwen3-Embedding-0.6B` 模型权重（约 `1.2 GB`，固定修订并校验 SHA-256；也可在命令行执行 `siftark embeddings status` / `siftark embeddings download` 与 `siftark reindex` 或 `siftark embeddings reindex`），即可在关键词之外叠加语义召回。

### 第四步：3 步加载并配对浏览器扩展

从 Release 页面下载 `siftark-browser-extension-0.1.1.zip` 并解压到一个固定目录（例如 `~/Library/Application Support/Siftark/extension`）。该扩展内置固定公钥，加载后扩展 ID 固定为 `lelolfnjjhaojeebbomcagliehhmninm`：

1. 在纸燕桌面端按 **`⌘5`（浏览器剪藏）**，选择你常用的浏览器（Chrome / Arc / Brave / Edge / Vivaldi / Chromium），点击 **登记本机接收程序**（写入 `app.siftark.clipper` 配置）。
2. 打开浏览器扩展管理页（如 `chrome://extensions`、`arc://extensions`、`brave://extensions` 或 `edge://extensions`），打开右上角 **开发者模式**，点击 **加载已解压的扩展程序** 并选中刚才解压的文件夹（确认扩展 ID 为 `lelolfnjjhaojeebbomcagliehhmninm`）。
3. 点击浏览器工具栏上的纸燕图标，看到绿色 **已连接** 状态后即可一键剪藏网页文章、图表或 X 帖子。

### 第五步：接入 Claude / Cursor / Codex 的 MCP 记忆库

在桌面端 **设置 → 连接 AI 助手 (MCP)** 一键复制配置，或直接运行 `siftark mcp config` 输出各客户端即抄即用片段。以 **Claude Desktop**（`~/Library/Application Support/Claude/claude_desktop_config.json`）为例：

```json
{
  "mcpServers": {
    "siftark": {
      "command": "/Applications/Siftark.app/Contents/Resources/bin/siftark",
      "args": ["mcp", "serve"]
    }
  }
}
```

**Claude Code**、**Cursor**、**Codex** 的即抄即用配置，以及全部 **19 项 MCP 工具说明**与**人工确认卡片流程示例**，详见 **[docs/MCP.md](./docs/MCP.md)**。

### 纯命令行与 Linux 使用

如果你只需要无界面的知识库引擎、CLI 和 MCP 服务（支持 macOS 与 Linux）：

```bash
git clone https://github.com/siftark/siftark.git
cd siftark
uv sync --frozen

export SIFTARK_LIBRARY_ROOT="$HOME/siftark-vault"
uv run siftark init
uv run siftark doctor
uv run siftark capture "https://example.com/article"
uv run siftark search "sqlite"
uv run siftark ask "这篇文章的核心取舍是什么？"
uv run siftark mcp config
uv run siftark mcp serve
```

---

## 常用快捷键（macOS 桌面端）

| 快捷键 | 功能 | 快捷键 | 功能 |
| --- | --- | --- | --- |
| `⌘1` | 全部收藏 | `⌘K` / `⌘F` | 搜索收藏 |
| `⌘2` | 今日选读 | `⌘⇧K` | 全部对话历史 |
| `⌘3` | 摘录本 | `⌘N` | 新建单条收藏 |
| `⌘4` | 订阅收件（RSS/OPML） | `⌘⇧B` | 批量收藏链接 |
| `⌘5` | 浏览器剪藏与配对 | `⌘⇧N` | 新建对话 |
| `⌘B` | 显示 / 隐藏侧栏 | `⌘[` / `⌘]` | 后退 / 前进 |
| `⌘R` | 刷新当前视图 | `Esc` | 关闭浮层 / 面板 |

---

## 架构与安全要点

- **进程隔离**：Rust 原生界面进程只持有展示数据，绝不直接碰 SQLite 数据库或 API 密钥；所有数据操作经白名单化的私有 stdio JSON 管道交由 Python 核心层执行。
- **防 SSRF 安全抓图内核**：出站下载图片与封面时先校验并绑定公网 IP（拦截回环、内网、云元数据地址 `169.254.169.254`、CGNAT 及各种 IP 字面量变形），逐跳复验重定向，强制剥离 Cookie/Authorization，禁用压缩响应并经 Pillow 完整像素解码校验。
- **两道防线脱敏**：在对话、桥接、CLI、MCP 与导出边界统一剥离签名 URL 查询参数与凭据形态（含多层百分号编码变体与本地绝对路径），导出前执行二次泄漏扫描。
- **人类确认卡片与命令沙箱**：语音转写（本地单并发 `AsrWorker`）与视觉抽帧默认关闭，外部调用只能提交申请、不能自批准；问答助手执行的隔离计算运行在 macOS Seatbelt 断网沙箱（`/usr/bin/sandbox-exec`）内，无法触碰你的知识库或主目录。

完整威胁模型与漏洞反馈通道见 **[SECURITY.md](./SECURITY.md)**。

---

## 插件扩展（零 Fork 架构）

纸燕开源核心保持精简合规，同时预留了 **3 处极简扩展接缝**，支持在不 Fork 主仓、不重编 Rust 客户端的前提下扩展新来源、浏览器或私有插件：

1. **Python 入口点（`siftark.plugins`）**：通过标准 `importlib.metadata` entry points 注册新平台适配器、浏览器配置、搜索源或 CLI/MCP 命令。
2. **数据驱动的 Rust 界面能力**：来源徽章、插件图标（`<Bundle>/Resources/plugins/icons/<key>.svg`）、浏览器选项、转写开关与内嵌播放白名单全部由后端动态下发。
3. **浏览器扩展收集器接缝（`browser-extension/collectors.local.js`）**：无需前端打包器，按需扩展页面主动剪藏规则。

详见 **[插件开发指南](./docs/PLUGINS.md)** 与 **[构建与打包指南](./docs/BUILD.md)**。

---

## Wave 2 路线图

- **Apple Developer ID 正式签名与公证**：双击直开，告别 Gatekeeper 手动命令。
- **Homebrew Cask 安装**：支持 `brew install --cask siftark/tap/siftark`。
- **Chrome Web Store 上架**：浏览器扩展一键安装，免开发者模式。
- **桌面端与扩展完整英文界面（i18n）**：面向全球用户提供中英双语切换。
- **社区插件示例**：提供基于 `siftark.plugins` 的标准插件模板。

---

## 相关文档

- [MCP 工具参考与接入指南](./docs/MCP.md)
- [从源码构建与打包指南](./docs/BUILD.md)
- [插件与 Overlay 扩展指南](./docs/PLUGINS.md)
- [安全架构与漏洞报告](./SECURITY.md)
- [贡献指南](./CONTRIBUTING.md)
- [更新日志](./CHANGELOG.md)

---

## 开源许可与商标声明

- **源代码许可**：采用 **[Apache License 2.0](./LICENSE)** 开源协议。
- **商标声明**：**“Siftark”**、**“纸燕”** 名称及折纸燕品牌图标受商标政策保护。欢迎在 Apache-2.0 协议下自由 Fork、修改、打包或商用，但请在对外分发修改版时更换为您自己的品牌名称、图标与 Bundle ID，详见 **[TRADEMARKS.md](./TRADEMARKS.md)**。
