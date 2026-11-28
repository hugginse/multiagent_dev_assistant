# Eval Report

> 数据来源：`data/reports/eval_*.json`（本机 Ollama `qwen3.5:9b`，`OLLAMA_NUM_CTX=65536`）。
> **口径**：本地 sample_repo 沙箱 + 隐藏测试评分；非公开 benchmark 官方分数。
> 生成时间：2026-11-28（清库重建后全量运行，k=1，memory=off）。

## 总览

| 套件 | 任务数 | resolve_rate | 终态分布 | 总耗时 |
|---|---|---|---|---|
| smoke | 3 | **33.33%** (1/3) | success 2 / timeout 1 | 346.7s |
| main | 12 | **91.67%** (11/12) | success 11 / timeout 1 | 872.5s |

## smoke（3 条）

| 任务 | resolve | pass_ratio | iters | wall_s | status |
|---|---|---|---|---|---|
| T001 修复折扣码大小写与未知码校验 | ✅ | 1.00 | 1 | 56.2 | success |
| T002 实现订单最大条目数限制 | ❌ | 0.00 | 8 | 239.1 | timeout |
| T003 重构运费计算支持多档费率 | ❌ | **0.86** | 1 | 51.4 | success |

- pass@k：`{T001: 1.0, T002: 0.0, T003: 0.0}`
- tool_calls：`R:72 W:23 X:30 M:1 unknown:3` · max_hit_rate=33.3%

## main（12 条）

| 任务 | resolve | pass_ratio | iters | wall_s | status |
|---|---|---|---|---|---|
| T101 修复折扣码大小写不敏感 | ✅ | 1.00 | 1 | 48.6 | success |
| T102 运费计算拒绝负数并保持满额包邮 | ✅ | 1.00 | 1 | 58.5 | success |
| T103 订单条目数与单条数量上限校验 | ✅ | 1.00 | 1 | 93.5 | success |
| T104 运费多档费率重构 | ❌ | 0.00 | 8 | 163.1 | timeout |
| T105 按状态过滤订单列表 | ✅ | 1.00 | 1 | 34.9 | success |
| T106 取消订单必须回滚预扣库存 | ✅ | 1.00 | 1 | 53.8 | success |
| T107 仓储 exists 方法 | ✅ | 1.00 | 1 | 44.8 | success |
| T108 抽取定价魔数到 constants | ✅ | 1.00 | 1 | 39.3 | success |
| T109 单笔订单金额上限 | ✅ | 1.00 | 1 | 72.1 | success |
| T110 订单号前缀校验与重置 | ✅ | 1.00 | 1 | 45.4 | success |
| T111 CLI 增加 count 子命令 | ✅ | 1.00 | 1 | 55.4 | success |
| T112 折扣码注册表可扩展 | ✅ | 1.00 | 1 | 55.7 | success |

- pass@k：除 T104 外全部 1.0
- tool_calls：`R:215 W:50 X:55 M:11 unknown:4` · max_hit_rate=8.3%

## 失败分析

失败任务共 3 个，均有真实写入落盘并走完隐藏测试评分（无 error 空白）：

| 任务 | 根因 | 说明 |
|---|---|---|
| T002 | 模型引用未定义常量 `MAX_ITEMS_PER_ORDER` → `NameError` | 自身写坏代码，8 轮迭代修不完，触顶 timeout；隐藏测试 0/4 |
| T003 | 重构丢失 `express` 满额加倍语义 | 最接近通过：隐藏测试 6/7（ratio 0.86），差一条边界断言 |
| T104 | 删除公共常量 `BASE_SHIPPING_CENTS` → 隐藏测试 `ImportError` | 破坏公共 API 被隐藏测试正确拦截；同时 8 轮触顶 timeout |

分类工具：`uv run python tools/analyze_failures.py`（按错误类型 / 工具流 / 隐藏测试结果归因）。

## 运行环境与口径

- 模型：`qwen3.5:9b`（Ollama 本地，Q4_K_M）· Embedding：`qwen3-embedding:4b`
- 图：五节点 + 有界循环（图级 `MAX_ITERATIONS=8`，节点级 `MAX_TOOL_ROUNDS=8`）
- 工具：标准 tool-calling 循环（LLM 按 tier 选工具 → registry 硬校验 → 回灌）
- 记忆：off（本组数据为无记忆基线）；记忆库现存 23 条 convention
- 隐藏测试：评分阶段注入，Agent 全程不可见，真实 pytest 执行

## 质量门禁

```text
uv run ruff check .     → 0 error
uv run pytest -q        → 全绿（344 tests，含 tool-loop / 授权 / jail / 记忆）
```

## 已知限制

1. **模型能力边界**（当前主要失败来源）：删公共 API 常量致 ImportError（T104）、引用未定义符号致 NameError 触顶（T002）、重构丢边界语义（T003 差 1 条）。
2. **Ollama 偶发畸形 tool-call 输出**：`tool_loop` 已捕获不炸图（错误以事件可见、run 继续评分），模型侧仍偶发。
3. **API 通道畸形 tool_calls（缺 function name）**：回灌前已过滤，防网关 400。
4. SWE-bench 为**本地演示子集**，执行口径 ≠ 官方 Docker。
5. tokens：`LLMClient` 生命周期累计 usage；Ollama 无 usage 字段时按 ≈4 字符/token 估算。
6. k=1 单次采样，pass@k 方差未收敛；记忆 A/B 需另跑 `--ab` 对照。

---

*由 harness 报告汇总；新 eval 运行后覆盖本文件。*
