01先看懂账本 · HOW IT BILLS

## $10 不是一份额度，是 59 份按模型发放的额度

这个套餐有两层限制：一层是**全局滚动窗口**——不管你用哪个模型，任意 5 小时内最多花 $14、任意 7 天最多 $35、一个月最多 $70；另一层是**每个模型自己的月额度**——那才是你在这个模型上真正能花到的钱。新上架的模型一律 $20 起步（仍是 $10 月费的 2 倍价值），等官方和厂商谈下折扣，额度会自动上调——没有促销码、也不用开开关。[1]

#### 全局滚动窗口（所有模型共享）

任意 5 小时内$14 用量

任意 7 天内$35 用量

任意月内$70 用量

窗口只约束订阅 credits；随时可加购的按量 credits **不受窗口限制、滚存永不过期**，并解锁全部模型（含 GOAT 外的 premium）。[2]

一次请求怎么折成钱？官方按「典型 agent 请求」估算：**约 800 个输入 token + 约 50,000 个缓存读 token + 125–200 个输出 token**（随模型家族略有不同）。开销大头是缓存读——所以**缓存读的单价几乎决定了你能跑多少量**。[3]

#### 按模型月额度阶梯（59 个计量模型 + 3 免费 · Ling 3.1 限免）

$707××4GPT-5.6 Sol · GLM-5.2 · Tencent Hy3 · Qwen 3.8 27B

$606××6DeepSeek V4 / V4.1 Flash / V4.1 Flash Fast · Kimi K2.7 Code / K3 · GLM-5.3 Flash（10-02 额度上调 50%）

$505××1LongCat 2.0（免费转付费 · 5 倍）

$474.7××1MiniMax M3

$404××2Gemini 3.8 / 3.7 Flash

$333.3××3Qwen 3.7 Max / Plus · 3.6 Plus

$303××1MiMo V2.5

$202××3939 个：新模型起步档 + 速度变体 + 旧代默认（9-25 MiMo V2.6 Flash 降至 $20、10-01 Grok 4.7 回落降档进来 / Kimi K3 升 $60 出去）

$101××2MiMo UltraSpeed + Claude Sonnet 5.5（GOAT 专属 · 均为 1 倍）

免费∞×3**Laguna S 2.1**（容量内常驻）· **Ling 3.0 Flash Sante**（限时 · 每日 100 次）· **Ling 3.1 Flash**（inclusionAI 限免 · 262K ctx · 9-28 上架）

**新模型 → $20 起步**deal 谈成后**自动上调**额度，无需任何操作。"no codes, no toggles"

**速度变体独立计价**不继承底档额度，一律 $20 档。GLM-5.2 Fast / K2.7 HS

**免费模型不占额度**限时或限容量发放，$0 计费。

| 套餐 | 月费 | 月 credits | 5h / 周 窗口 | 模型数 | API | 备注 |
| --- | --- | --- | --- | --- | --- | --- |
| Go | $1 | $10 | $3 / $6 | 40 | 无 | 入门档 · credits 永不过期 |
| GOAT ←本报告 | $10 | $70 | $14 / $35 | 62 | 有 | 每 $1 换 $7 · 官方宣传 ~75K 请求/月 · deal 叠加可超 $100 |
| Pro | $20 | $80 | $16 / $40 | 57 | 有 | +Claude Sonnet/Haiku、GPT 其余、Gemini |
| Provider | $15 | 按量 | — | 全部 | 有 | 裸 API 网关 · 零加价 · 永不过期 |
| Max 10x | $100 | $150 | $45 / $90 | 全部 | 有 | standard+premium 双池 |
| Max 20x | $200 | $300 | $90 / $180 | 全部 | 有 | 双池 $300/$200 |

02月请求预算全景 · REQUEST BUDGET

## 同一个 $10，月请求量差 861 倍

按官方「典型请求」口径，把每个模型的月额度换算成一个月能发多少次请求（横轴为对数刻度，每格差 10 倍）。DeepSeek 四个模型分高峰 / 低谷两种价（低谷价便宜一半）：实心条 = 全按低谷价算出的量，红色斜纹段 = 北京工作日高峰时段（09–12 / 14–18）会损失掉的量。

$70 满额 ×4 $67 $60 ×3 $50 $47 $40 $35 $33 ×3 $30 $20 ×37（新模型/旧代默认） $10 速度变体 高峰时段损失 E 估算（官方未给出，本报告推算）

Laguna S 2.1Poolside · 容量范围内免费

∞ 不占额度$0 计费

Ling 3.0 Flash SanteinclusionAI · 限时免费 · 每日上限 100 次

∞ 不占额度$0 计费

Ling 3.1 FlashinclusionAI · Free while it lasts · 每次请求 $0 计费

∞ 不占额度$0 计费

DeepSeek V4 Flash (latest) DeepSeek · $60

DeepSeek V4.1 Flash DeepSeek · $60

MiMo V2.5 Xiaomi · $30 · 98% off

Muse Spark 1.3 Contributor Meta · $20

Muse Spark 1.2 Contributor Meta · $20

MiMo V2.6 Flash Xiaomi · $20

DeepSeek V4.1 Flash Fast DeepSeek · $60

Qwen 3.7 FlashE Alibaba · $20

DeepSeek V4 Flash Vision (exp) DeepSeek · $20

MiMo V2.5 Pro Xiaomi · $20 · 99% off

MiMo V2.6 Pro Xiaomi · $20

Qwen 3.8 27B Alibaba · $70

Qwen 3.8 Omni Flash Alibaba · $20

Qwen 3.8 Flash Alibaba · $20

Step 3.5 Flash StepFun · $20

MiniMax M3 MiniMax · $47 · 50% off

MiniMax M2.5E MiniMax · $20

DeepSeek V4 Pro (latest) DeepSeek · $20

Step 3.7 Flash StepFun · $20

Qwen 3.7 Plus Alibaba · $33

Tencent Hy4 Preview Tencent · $20

MiniMax M2.7E MiniMax · $20

Qwen 3.6 Plus Alibaba · $33

Kimi K2.7 Code Moonshot AI · $60

DeepSeek V4 Flash Fast DeepSeek · $20

Step 5 Preview StepFun · $20

Gemini 3.8 FlashGOAT专属 Google · $40

Gemini 3.7 FlashGOAT专属 Google · $40

Inkling Small Thinking Machines · $20

Kimi K2.5E Moonshot AI · $20

Nemotron 3 Ultra NVIDIA · $20

Muse Spark 1.3GOAT专属 Meta · $20

Muse Spark 1.2GOAT专属 Meta · $20

Kimi K2.6E Moonshot AI · $20

GPT-5.6 SolGOAT专属 OpenAI · $70

Inkling Thinking Machines · $20

MiMo V2.6 Pro UltraSpeedGOAT专属 Xiaomi · $10

Qwen 3.8 Max 0902 Alibaba · $20

Qwen 3.8 Max Alibaba · $20

Qwen 3.6 Max PreviewE Alibaba · $20

Qwen 3.7 Max Alibaba · $33

Kimi K2.7 Code HighSpeed Moonshot AI · $20

Claude Sonnet 5.5GOAT专属 Anthropic · $10

03聪明 × 量大 · SMART × PLENTY

## 挑模型就两个维度：够不够聪明，够不够用

横轴 = 月请求量（官方口径，对数刻度），纵轴 = 官方 Intelligence / Coding 评分。金圈 = 性价比首选区（智能分 ≥42 / 编码分 ≥65，且每月至少 2 万次）。越靠右上角越是「又聪明又能跑」；左上角是聪明但量少的旗舰，要省着用。

智能分 Intelligence编码分 Coding

$70$67$60$50$47$40$35$33$30$20$10

1K3K10K30K100K20304050又聪明又能跑（性价比首选区）→← 聪明但稀缺（省着用）量大管饱（跑量区）→左下：不推荐LongCat 2.0MiMo V2.5DS V4 FlashDeepSeek V4.1 FlashTencent Hy3DS V4 Flash VisionMiMo V2.5 ProQwen 3.8 27BGLM-5.3 FlashStep 3.5 FlashGPT-5.6 LunaMiniMax M3MiniMax M2.5DeepSeek V4 ProStep 3.7 FlashQwen 3.7 PlusMiniMax M2.7Qwen 3.6 PlusKimi K2.7 CodeGLM-5.2Gemini 3.8 FlashGemini 3.7 FlashInkling SmallKimi K2.5Nemotron 3 UltraMuse Spark 1.3Muse Spark 1.2Kimi K2.6GPT-5.6 SolInklingGLM-5GLM-5.3GLM-5.1Qwen 3.8 Max 0902Qwen 3.8 MaxQwen 3.6 Max PreviewQwen 3.7 MaxKimi K3Grok 4.6Grok 4.5MiMo V2.6 FlashGrok 4.7GPT-6 LunaMiMo V2.6 ProClaude Sonnet 5.5Step 5 Preview月请求量（官方口径 · 对数刻度）官方 Intelligence 评分

共 46 个模型入图（13 个官方暂未评分未收录，见总表）；金环 = 甜点区（智能分 ≥42 且 ≥20,000 次/月）。虚线 = 中位数。悬停查看详情。

04官方明写的坑 · READ THE FOOTNOTES

## 两个速度变体，量直接砍到 1/7

速度变体是独立模型、独立 $20 额度，而且单价还更贵——名字里带 Fast / HighSpeed 的，月请求量反而断崖式下跌。这是 GOAT 页脚注原文明确警告的唯一一类坑。

#### Z.ai：GLM-5.2 → GLM-5.2 Fast×6.9 ↓

单价反而从 $1.40/$4.40 涨到 $3.00/$10.25（约 2.2×）

GLM-5.2$70 档 · $1.40/$4.40

GLM-5.2 Fast$20 档 · $3.00/$10.25

#### 月之暗面：K2.7 Code → K2.7 Code HighSpeed×6.0 ↓

单价翻倍（$0.95/$4.00 → $1.90/$8.00），额度从 $60 掉到 $20

Kimi K2.7 Code$60 档 · $0.95/$4.00

K2.7 Code HighSpeed$20 档 · $1.90/$8.00

#### 坑 3DeepSeek 高峰全项 ×2 —— 包括缓存读

北京**工作日 09:00–12:00 / 14:00–18:00** 为高峰（**周末全天低谷价**，9-11 起官方定为 Mon–Fri），输入/输出/**缓存读全部 ×2**，月请求直接减半。V4 Flash 低谷 153,800 次 → 高峰 76,900 次。你的 CLI 默认模型就是它。

"Rates shown are off-peak — 17h of every Mon–Fri, and all day Sat–Sun. Peak is 01–04 & 06–10 UTC, Mon–Fri (7h/day)."

#### 坑 4聪明 ≠ 量大：旗舰要省着用

Grok 4.6 评分 44.3 但月请求只有 **719 次**；Kimi K3（43.6 分）980 次；GLM-5.3（44.8 分）1,350 次。最扎心的是 **Muse Spark 1.3**：GOAT 最高 48.1 分，普通版月请求只有 2,140 次——同费率同量的 1.3C 贡献者版却有 90,900 次（评分 10-02 起官方撤回）。它们都在「聪明但量少」象限——留给难题，别拿来跑量。

#### 坑 5Claude 高端系不在 GOAT 里

Opus / Fable 要 $100+ 的 Max，Sonnet 5 / Haiku 要 $20 的 Pro——但 **Sonnet 5.5 在 GOAT 里（$10 档）**。全目录评分天花板是 Opus 5.5（57.6 · Max），**第二名正是 Sonnet 5.5（56 · 10-01 获评 · GOAT 专属 $10 档）**。想要「最聪明的 Claude」又只有 $10，GOAT 就是唯一能摸到它的地方。

#### 坑 6免费与 deal 都会提前收摊

免费档和限时 deal 都会提前收摊：MiniMax 免费变体提前下架、Gemini 3.7 五折提前结束；Grok 4.7 的四折 9-27 名义到期、实际 10-01 才回落（$2/$6/$0.5、额度档 $35→$20）；V4.1 Flash 的 $60 限时加成到期后干脆没回落、直接转正。一句话：**「到期」不等于「回落」**，一切以官网实时页面为准。免费区这个月进进出出 6 次，最新一幕是 10-06 Space Bunny Alpha 结束 stealth preview 下架（回到 3 个）；现役限时款只剩 Ling 3.1 Flash。

05DeepSeek 峰谷时钟 · OFF-PEAK ARBITRAGE

## 把重活挪到谷时，量直接翻倍

DeepSeek 四个 GOAT 模型按北京时间分高峰 / 低谷两种价。同样的月额度，低谷时段的用量是高峰时段的整整两倍——**高峰只在工作日，周末全天都是低谷价**。下面是实时表盘和下一个高峰的倒计时。

0003060912151821高峰 09–12高峰 14–18全项 ×2 计价

高峰 PEAK

北京时间 16:58 · 距换到低谷 01:01:13

#### DeepSeek V4 FlashCLI 默认模型 · 缓存读 $0.003/M（谷）全目录最便宜档 · 9-11 起 V4.1 Flash 同价同档（带视觉）

#### DeepSeek V4 Flash Vision实验版 · 支持视觉 · $20 档 · 9-14 跟进同款降价

#### DeepSeek V4 Pro旗舰版 · 编码分 68.8 · $20 档

"Off-peak rates are half of the peak rates." —— 官方 API 文档。高峰 / 低谷时段：UTC 01–04 & 06–10 **Mon–Fri**，即北京工作日 09–12 & 14–18；**周六周日全天低谷价**（9-11 起官方明确）。[4]

06用量模拟器 · WILL IT LAST

## 按你的节奏，每个模型能撑几天

拖动滑杆设置「每天请求次数」，看各模型的月额度折算成天数能撑多久。黑线 = 30 天（撑过整月 = 绿，撑不满 = 红）。勾选峰时模拟 DeepSeek 全在峰时用的最坏情况。

DeepSeek V4 Flash (latest) $60

99+ 天

DeepSeek V4.1 Flash $60

99+ 天

DeepSeek V4.1 Flash Fast $60

99+ 天

Muse Spark 1.3 Contributor $20

99+ 天

Muse Spark 1.2 Contributor $20

99+ 天

DeepSeek V4 Flash Vision (exp) $20

99+ 天

Qwen 3.8 Omni Flash $20

39 天

DeepSeek V4 Pro (latest) $20

19 天

Tencent Hy4 Preview $20

12 天

DeepSeek V4 Flash Fast $20

10 天

Gemini 3.8 Flash $40

7.8 天

Gemini 3.7 Flash $40

7.8 天

Nemotron 3 Ultra $20

5.7 天

MiMo V2.6 Pro UltraSpeed $10

2.8 天

Qwen 3.8 Max 0902 $20

2.6 天

Qwen 3.6 Max Preview $20

2.6 天

Kimi K2.7 Code HighSpeed $20

1.8 天

Claude Sonnet 5.5 $10

1.5 天

算法：能撑天数 = 模型月额度 ÷（单次请求成本 × 每天次数）；DeepSeek 勾选高峰后单次请求成本 ×2。免费模型不占额度、不参与模拟。「30 天」= 撑满一个计费月。

07六套组合拳 · THE PLAYBOOK

## $10 的正确花法

按「难题用旗舰、跑量用便宜、白嫖用免费」分层调度，五十九个模型就不再是一个平面，而是一套梯队。

PLAY 01 · 旗舰重锤

#### GPT-5.6 Sol 满额白嫖

唯一拿满 $70 的旗舰：智能分 47（GOAT 第二）、编码分 77.4（GOAT 第一）。架构级难题、最终 review 留给它，别拿来跑量。

$70 满额 · 2,070 次/月 $10 买 $70 的旗舰用量 = 7×

PLAY 02 · 低谷跑量冠军

#### DeepSeek V4 Flash 跑量

CLI 默认模型，缓存读 $0.003/M 全目录最便宜档，低谷 154,000 次/月，日常编码跑量就靠它。批量重构、跑测挪到**工作日 18:00 后 + 午休 + 周末**（都是低谷价）。Jev 按请求数虽是全榜第一，但它是只按输入计费的路由模型，干编码活还是 V4 Flash 划算。

谷 154,000 ⇄ 峰 77,000 次/月 聪明 34.3 分（够用）× 量大

PLAY 03 · 性价比双雄

#### GLM-5.3 Flash + Muse Contributor

日常开发主力：前者 41.8 分 × 35,400 次，后者 90,900 次/月、缓存读 $0.002/M 全场最低。质量接近旗舰、量接近免费。注意 Muse Contributor 的超低价是**用「允许拿你的提示训练 Meta 未来模型」换的**（OpenCode 文档页明写），公司代码慎用。

GLM-5.3 Flash：编码 71.5 分 Muse 1.3C：90,900 次/月

PLAY 04 · 速度优先

#### 速度分全站撤回：选型改看价格与评分

官方已撤下全部速度 / 延迟分（**末代速度王**是 Gemini 3.8 Flash 的 342.8 tok/s）。交互式补全现在按评分与价格选：要质量选 **Gemini 3.8 Flash**（编码王 76.3 分 · GOAT 专属 $40 档），要量选 Muse 1.3C（90,900 次/月）。

末代速度王 342.8 · Gemini 3.8 Flash 现按智能/编码分选型 · 编码王 76.3

PLAY 05 · 免费沙盒

#### 三免费档零额度消耗

三款 $0 计费、不占任何额度：**Laguna S 2.1**（容量内常驻）、**Ling 3.0 Flash Sante**（医疗调优 · 每天限 100 次）、**Ling 3.1 Flash**（限时免费）。试验、脚本、prompt 调试先在这里跑通，再上正式模型。

$0 计费 · 不占滚动窗口 Laguna + Ling Sante + Ling 3.1

PLAY 06 · 稀缺旗舰省着用

#### Grok 4.6 / Kimi K3 / GLM-5.3

三个高分新模型都只有 $20 档、量很少：Grok 4.6（44.3 分）719 次/月、K3（43.6）980 次、GLM-5.3（44.8）1,350 次。当「第二意见」用——Sol 用完或想交叉验证时轮换，deal 谈成额度会自动涨。

719 / 980 / 1,350 次/月 额度自动跟随 deal 上调

08全模型目录 · FULL CATALOG

## 62 个模型，一张表算清

点表头排序，点胶囊过滤。价格为每 100 万 token（DeepSeek 显示低谷价）；「单请求」= 额度 ÷ 月请求；E = 官方没给出数字、本报告按同一套方法估算；GOAT 专属 = $1 Go 档不含。

全部免费$70$60$47$40$33$30$20 新/旧默认有 dealGOAT 专属

| 模型 ▾ | 厂商 | 额度 | 月请求(谷) | 峰时月请求 | 单请求 | 入 $/M | 出 $/M | 缓存读 $/M | 智能 | 编码 | tok/s | 上下文 | deal / 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Jevone calibrated yes/no, choice or score a script can branch on; answers with probabilities, never textGOAT专属 | TypeSafe | $20 | **595,000** | — | $0.0000 | $0.042 | $0 | $0 | — | — | — | 32K |  |
| DeepSeek V4 Flash (latest)fast hybrid-attention reasoning推理 | DeepSeek | $60 | **154,000** | 77,000 | $0.0004 | $0.15 | $0.6 | $0.003 | 34.3 | 69.1 | — | 1M | 峰谷计价 |
| DeepSeek V4.1 FlashV4.1 hybrid-attention reasoning with vision视觉推理 | DeepSeek | $60 | **154,000** | 77,000 | $0.0004 | $0.15 | $0.6 | $0.003 | 39.5 | — | — | 1M | 峰谷计价 |
| MiMo V2.5efficient long-context agentic coding视觉 | Xiaomi | $30 | **97,400** | — | $0.0003 | $0.14 | $0.28 | $0.0028 | 25.2 | 56.8 | — | 1M | 98% off |
| Muse Spark 1.3 ContributorMuse Spark 1.3 contributor edition视觉推理 | Meta | $20 | **90,900** | — | $0.0002 | $0.1 | $0.2 | $0.002 | — | — | — | 1.048576M |  |
| Muse Spark 1.2 ContributorMuse Spark 1.2 at ~95% off视觉推理 | Meta | $20 | **90,900** | — | $0.0002 | $0.1 | $0.2 | $0.002 | — | — | — | 1.048576M |  |
| MiMo V2.6 Flashefficient multimodal agentic coding with 1M context视觉 | Xiaomi | $20 | **64,900** | — | $0.0003 | $0.14 | $0.28 | $0.0028 | 37.9 | — | — | 1.048576M |  |
| LongCat 2.0trillion-parameter agentic coding with 1M context推理 | Meituan | $50 | **64,100** | — | $0.0008 | $0.3 | $1.2 | $0.006 | 19.1 | 45.3 | — | 1.048576M |  |
| DeepSeek V4.1 Flash FastHigh throughput V4.1 Flash视觉推理 | DeepSeek | $60 | **57,500** | 28,750 | $0.0010 | $0.16 | $0.58 | $0.016 | — | — | — | 1M | 峰谷计价 |
| Qwen 3.7 Flashfast low-cost agentic coding & reasoning视觉推理E | Alibaba | $20 | **57,143**E | — | $0.0003 | $0.03 | $0.13 | $0.006 | — | — | — | 1M |  |
| DeepSeek V4 Flash Vision (exp)fast hybrid-attention reasoning with vision视觉推理 | DeepSeek | $20 | **51,300** | 25,650 | $0.0004 | $0.15 | $0.6 | $0.003 | 34.8 | 65 | — | 1M | 峰谷计价 |
| Tencent Hy3sparse-MoE reasoning & agentic tool use推理 | Tencent | $70 | **35,400** | — | $0.0020 | $0.14 | $0.58 | $0.035 | 25.3 | 58.8 | — | 262.144K |  |
| GLM-5.3 Flashfast, affordable GLM coding with 1M context视觉推理 | Z AI | $60 | **35,400** | — | $0.0017 | $0.15 | $0.5 | $0.03 | 41.8 | 71.5 | — | 1.048576M |  |
| GPT-6 Lunamost efficient OpenAI model for focused, high-volume tasks视觉推理 | OpenAI | $20 | **30,300** | — | $0.0007 | $0.1 | $0.5 | $0.01 | 37.3 | — | — | 1.05M |  |
| MiMo V2.5 Prohigh-capability long-context agentic coding | Xiaomi | $20 | **28,500** | — | $0.0007 | $0.435 | $0.87 | $0.0036 | 26 | 60.2 | — | 1M | 99% off |
| MiMo V2.6 Proflagship multimodal agentic coding with 1M context视觉 | Xiaomi | $20 | **28,500** | — | $0.0007 | $0.435 | $0.87 | $0.0036 | 46.3 | — | — | 1.048576M |  |
| Qwen 3.8 27Bcompact vision-language coding & agentic work视觉推理 | Alibaba | $70 | **24,000** | — | $0.0029 | $0.4 | $3 | $0.04 | 33.7 | 68.1 | — | 262.144K |  |
| Qwen 3.8 Omni Flashomni-modal understanding & multimedia agentic work视觉推理 | Alibaba | $20 | **19,700** | — | $0.0010 | $0.15 | $0.47 | $0.016 | — | — | — | 1M |  |
| Qwen 3.8 Flashfast low-cost agentic coding & reasoning视觉推理 | Alibaba | $20 | **19,600** | — | $0.0010 | $0.16 | $0.47 | $0.016 | — | — | — | 1M |  |
| Step 3.5 Flashfast sparse-MoE agentic reasoning推理 | StepFun | $20 | **17,700** | — | $0.0011 | $0.09 | $0.3 | $0.02 | 17 | — | — | 262.144K |  |
| GPT-5.6 Lunaoptimized for cost-sensitive workloads视觉推理 | OpenAI | $20 | **14,800** | — | $0.0014 | $0.2 | $1.2 | $0.02 | 37.3 | 71.4 | — | 1.05M |  |
| MiniMax M3frontier coding, agents & native multimodality视觉推理 | MiniMax | $47 | **13,900** | — | $0.0034 | $0.3 | $1.2 | $0.06 | 29.2 | 58.6 | — | 1M | 50% off |
| MiniMax M2.5cross-platform full-stack agentic devE | MiniMax | $20 | **10,101**E | — | $0.0020 | $0.3 | $1.2 | $0.03 | 22.8 | — | — | 200K |  |
| DeepSeek V4 Pro (latest)hybrid-attention long-context reasoning推理 | DeepSeek | $20 | **9,880** | 4,940 | $0.0020 | $0.66 | $1.98 | $0.022 | 36 | 68.8 | — | 1M | 峰谷计价 |
| Step 3.7 Flashmultimodal sparse-MoE reasoning视觉推理 | StepFun | $20 | **8,370** | — | $0.0024 | $0.2 | $1.15 | $0.04 | 19.5 | 39.6 | — | 256K |  |
| Qwen 3.7 Plusagentic coding & reasoning at lower cost视觉推理 | Alibaba | $33 | **7,110** | — | $0.0046 | $0.4 | $1.6 | $0.08 | 25.2 | 55.9 | — | 1M |  |
| Tencent Hy4 Previewagentic coding & sustained multi-step tool use推理 | Tencent | $20 | **6,120** | — | $0.0033 | $0.834 | $2.501 | $0.042 | — | — | — | 1.048576M |  |
| MiniMax M2.7end-to-end software engineering agentE | MiniMax | $20 | **5,747**E | — | $0.0035 | $0.3 | $1.2 | $0.06 | 22.8 | 52.6 | — | 200K |  |
| Qwen 3.6 Plusagentic coding & reasoning视觉推理 | Alibaba | $33 | **5,500** | — | $0.0060 | $0.5 | $3 | $0.1 | 27 | 54.5 | — | 200K |  |
| Kimi K2.7 Codeimproved long-horizon coding with vision视觉推理 | Moonshot AI | $60 | **5,420** | — | $0.0111 | $0.95 | $4 | $0.19 | 25.8 | 60.8 | — | 256K |  |
| DeepSeek V4 Flash Fasthigh-throughput DeepSeek V4 Flash variant推理 | DeepSeek | $20 | **5,210** | — | $0.0038 | $0.28 | $0.56 | $0.07 | — | — | — | 1M |  |
| Step 5 Preview600B sparse-MoE agentic coding with 1M context视觉推理 | StepFun | $20 | **5,210** | — | $0.0038 | $1 | $2.7 | $0.05 | 43.7 | — | — | 1M |  |
| GLM-5.2powerful coding with 1M context and long-horizon tasks推理 | Z AI | $70 | **4,740** | — | $0.0148 | $1.4 | $4.4 | $0.26 | 33.7 | 68.8 | — | 1M |  |
| GLM-5.3 FlashXhigh-speed GLM-5.3 Flash with 1M context视觉推理 | Z AI | $20 | **4,720** | — | $0.0043 | $0.37 | $1.25 | $0.075 | — | — | — | 1M |  |
| Gemini 3.8 Flashnew-gen Gemini Flash: coding & agentic workflows视觉推理GOAT专属 | Google | $40 | **3,920** | — | $0.0102 | $1.5 | $7.5 | $0.15 | 40.9 | 76.3 | — | 1M |  |
| Gemini 3.7 Flashhigher-quality coding & agentic workflows, fewer tokens视觉推理GOAT专属 | Google | $40 | **3,920** | — | $0.0102 | $1.5 | $7.5 | $0.15 | 39.1 | 76.1 | — | 1.048576M |  |
| Inkling Smalllightweight MoE reasoning at lower cost and latency视觉推理 | Thinking Machines | $20 | **3,550** | — | $0.0056 | $0.5 | $1.2 | $0.1 | 27.8 | 52.9 | — | 1M |  |
| Kimi K2.5multimodal frontend coding视觉E | Moonshot AI | $20 | **3,289**E | — | $0.0061 | $0.6 | $3 | $0.1 | 23.5 | 46.8 | — | 256K |  |
| Kimi K3long-horizon coding & knowledge work with 1M context视觉推理 | Moonshot AI | $60 | **2,940** | — | $0.0204 | $3 | $15 | $0.3 | 43.6 | 76.2 | — | 1M |  |
| Nemotron 3 Ultraopen reasoning model for long-horizon autonomous agents推理 | NVIDIA | $20 | **2,870** | — | $0.0070 | $0.6 | $2.4 | $0.12 | 22.9 | 49.3 | — | 1M |  |
| Muse Spark 1.3coding-optimized for agentic workflows and large codebases视觉推理GOAT专属 | Meta | $20 | **2,140** | — | $0.0093 | $1.25 | $4.25 | $0.15 | 48.1 | 75.8 | — | 1.048576M |  |
| Muse Spark 1.2coding-optimized for agentic workflows and large codebases视觉推理GOAT专属 | Meta | $20 | **2,140** | — | $0.0093 | $1.25 | $4.25 | $0.15 | 39.6 | 72.2 | — | 1.048576M |  |
| Kimi K2.6long-horizon coding with vision视觉E | Moonshot AI | $20 | **2,092**E | — | $0.0096 | $0.95 | $4 | $0.16 | 27 | 61.8 | — | 256K |  |
| GPT-5.6 Solfrontier model for complex professional work视觉推理GOAT专属 | OpenAI | $70 | **2,070** | — | $0.0338 | $5 | $30 | $0.5 | 47 | 77.4 | — | 1.05M |  |
| Inklingmultimodal MoE reasoning视觉推理 | Thinking Machines | $20 | **1,980** | — | $0.0101 | $1 | $4.05 | $0.17 | 25 | 52.1 | — | 256K |  |
| GLM-5multi-mode thinking & long-range planningE | Z AI | $20 | **1,748**E | — | $0.0114 | $1 | $3.2 | $0.2 | 27.9 | — | — | 200K |  |
| MiMo V2.6 Pro UltraSpeedlow-latency serving tier of MiMo V2.6 Pro视觉GOAT专属 | Xiaomi | $10 | **1,420** | — | $0.0070 | $4.35 | $8.7 | $0.036 | — | — | — | 1.048576M |  |
| GLM-5.3frontier coding with emergent cyber capabilities推理 | Z AI | $20 | **1,350** | — | $0.0148 | $1.4 | $4.4 | $0.26 | 44.8 | 74.8 | — | 1M |  |
| GLM-5.1long-horizon autonomous coding agentE | Z AI | $20 | **1,333**E | — | $0.0150 | $1.4 | $4.4 | $0.26 | 26.1 | 55.8 | — | 200K |  |
| Qwen 3.8 Max 0902upgraded Qwen 3.8 Max: stronger coding & agentic tool use视觉推理 | Alibaba | $20 | **1,310** | — | $0.0153 | $2 | $6 | $0.25 | 45.4 | 76.2 | — | 1M |  |
| Qwen 3.8 Maxautonomous long-horizon coding & professional work视觉推理 | Alibaba | $20 | **1,310** | — | $0.0153 | $2 | $6 | $0.25 | 40.2 | 71.8 | — | 1M |  |
| Qwen 3.6 Max Previewvibe coding & efficient agent execution推理E | Alibaba | $20 | **1,282**E | — | $0.0156 | $1.3 | $7.8 | $0.26 | 28.4 | — | — | 200K |  |
| Qwen 3.7 Maxfrontier coding & long-horizon agent execution推理 | Alibaba | $33 | **1,160** | — | $0.0284 | $2.5 | $7.5 | $0.5 | 29.5 | 66 | — | 1M |  |
| Kimi K2.7 Code HighSpeedhigh-speed long-horizon coding with vision视觉推理 | Moonshot AI | $20 | **904** | — | $0.0221 | $1.9 | $8 | $0.38 | — | — | — | 262K |  |
| Claude Sonnet 5.5best combo of speed and intelligence (recommended)视觉推理GOAT专属 | Anthropic | $10 | **746** | — | $0.0134 | $2 | $10 | $0.2 | 56 | — | — | 1M |  |
| Grok 4.6frontier performance on coding, knowledge work, and STEM视觉推理GOAT专属 | xAI | $20 | **719** | — | $0.0278 | $2 | $6 | $0.5 | 44.3 | 76.8 | — | 500K |  |
| Grok 4.5smartest model for coding, agentic tasks, knowledge work视觉推理 | xAI | $20 | **719** | — | $0.0278 | $2 | $6 | $0.5 | 38.8 | 72.4 | — | 500K |  |
| Grok 4.7coding and knowledge work, built for multi-hour tasks视觉推理GOAT专属 | xAI | $20 | **719** | — | $0.0278 | $2 | $6 | $0.5 | 46.4 | — | — | 500K |  |
| GLM-5.2 Fasthigh-throughput GLM-5.2 with 1M context | Z AI | $20 | **691** | — | $0.0289 | $3 | $10.25 | $0.5 | — | — | — | 1M |  |
| Laguna S 2.1 (Free)open-weight agentic coding and long-horizon work推理 | Poolside | 免费 | **∞** | ∞ | $0 | $0 | $0 | Free | — | — | — | 256K | 容量范围内免费 |
| Ling 3.0 Flash Santehealth & medicine tuned lightweight-MoE, still strong on code推理 | inclusionAI | 免费 | **∞** | ∞ | $0 | $0 | $0 | Free | — | — | — | 262.144K | 限时免费 · 每日上限 100 次 |
| Ling 3.1 Flashhybrid-reasoning MoE for coding and tool-using agents推理 | inclusionAI | 免费 | **∞** | ∞ | $0 | $0 | $0 | Free | — | — | — | 262.144K | Free while it lasts · 每次请求 $0 计费 |