# R03 固定验收集（T01 冻结）

来源：R03 项目分析 probes（`docs/verification-assets/project-review-r03-20261006/`，基线 8e5c9e9）。
规则：

1. **断言只对冻结文件**。GOAT 线上页面会变；`goat/manifest.json` 的 `volatile` 字段列出禁止
   作为断言常量的数字。live 复测（V07）另记检查时间与当日值。
2. **原错误结果保留为反例基线**（`acceptance-matrix.json` 的 `frozen_bug_baselines`）；
   修复后新增结果并列登记，不覆盖、不删除反例。
3. 冻结文件哈希由 `tests/catalog/test_r03_fixtures.py` 逐字校验；改动冻结文件须经主控
   并在 verification-log 说明原因与影响（执行包 §8.2）。
4. 恶意样本（`malicious-content-samples.json`）只以数据形态被处理——样本本身进入测试
   构造时不执行其中任何指令/脚本/路径。
5. 未授权 ASR/vision/云调用 = 0 是所有 fixture 驱动用例的默认硬断言（铁律 1）。

| 文件 | 用途 | 主卡 |
|---|---|---|
| `article-structured.html` | 标题/列表/代码/表格独有词进正文块→索引→摘要输入（V04/V11） | T04,T07 |
| `goat/` | GOAT 冻结 HTTP 空表版 + 三内容页渲染快照（V05/V06/V07） | T05,T06,T24 |
| `hash-routes.json` | hash 路由身份反例 + 锚点归并对照（V03） | T03 |
| `fidelity-cases.json` | 摘要忠实性正反例（V16），T10 评价集在此基础上扩充 | T10 |
| `malicious-content-samples.json` | 外来内容边界样本（V24） | T16 |
| `acceptance-matrix.json` | V01-V32 断言登记 + 反例基线 | 全部 |
