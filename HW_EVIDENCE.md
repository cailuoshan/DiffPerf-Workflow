# Step 3 硬件动态证据与优化审批规范（`HW_EVIDENCE`）

本规范是 Step 3 **HW 阶段**（固定架构约束、双侧动态证据、反事实收益与 RTL 审批门控）的唯一权威参考。目标是在投入昂贵的 RTL 改写与 Palladium 重编之前，用**同窗动态证据**证明瓶颈真实存在且暴露在关键路径上。

---

## 1. 边界约束（固定架构 & 负载带宽）

- **架构参数固定**：核数、PE 阵列规模、缓存容量、Bank 数、接口位宽、标称峰值带宽等属于设计输入，以目标镜像构建记录为准。若 Oracle 配置有误，先用 `model_hw_align` 校准模型（不计入实测收益）。
- **禁止的探索**：排除独立容量探测、峰值带宽微基准、架构扫参和资源扩容；RTL 优化仅针对**仲裁、调度、流水控制与同步**等固定资源内的实现改进。
- **目标负载有效带宽**：允许在目标负载下采集 L3 CHI / DRAM 有效带宽，按 `接口 × 读写方向 × 同一计时窗口与时钟域` 计算 `transferred_bytes / elapsed_cycles`。必须结合需求量、队列占用、停顿和计算利用率综合归因（低吞吐可能源于低需求），**禁止用实测吞吐覆盖 Oracle 峰值带宽**。

---

## 2. 五步闭环流程

1. **对账与排异**：运行 `audit-context --stage HW`，先用 `gap_review` 完成 `Actual - Serial Oracle` 有符号对账（不摊派 family 级计数器、不叠加嵌套项），排查模型省略、软件映射与观测扰动；仅在异常明确时提出**单个可证伪硬件假设**，否则留空 `hypotheses` 并只申请边界探针。
2. **定义配对逻辑窗口**：以调用/请求/阶段/tile 序号对齐 RTL 与模型两端，确保共享同一 `workload`、`architecture`、`mapping`、`cycle_domain` 与 `hypothesis`。所有窗口必须**互斥（`disjoint: true`）**，重叠部分按周期并集去重或分开分析。
3. **双侧采集**：优先复用已有计数器与运行日志；缺项时通过 `hw-evidence --plan` 生成双侧 `ProbeRequest`（`XSAI` 与 `LLMCompass`）。新增 RTL 观测逻辑须单独评审，仅加观测、不改调度策略。模型侧导出**本次实际选中的运行分解**，禁止用静态峰值或源码推断替代。
4. **四层嵌套联合事件**：对每个窗口在 RTL 侧量化四层递减的同周期联合计数（均指向同一因果链，单周期多请求只计一次，**禁止用边际计数相乘/取小/相加**）：
   - `demand`（存在真实需求） $\ge$ `blocked`（被目标机制阻塞） $\ge$ `actionable`（存在合法可行的改进机会） $\ge$ `exposed`（延迟未被其他工作隐藏、直接暴露在关键路径上）。
   - 未知项填 `null`（触发 `BLOCKED_ON_DATA`），**禁止填 `0`**。所有窗口的 `exposed` 之和构成 **`opportunity_ceiling`（暴露上限）**。
5. **反事实预测与门控**：在固定资源（`fixed_resources: true`）下以**实测 E2E 为基线**做模型回放，净节省须为正且 `<= opportunity_ceiling`。通过 `record --stage HW` 绑定 `evidence_id` 后，经人工 `--approve-hw` 才解锁 `hw_opt`；复测后在 trial 中自动记录 `predicted_saving`、`measured_saving` 与 `prediction_error`（负结果同样归档）。

---

## 3. 典型机制探针选型

| 机制类别 | RTL 侧观测重点 | 模型侧导出重点 | 否定候选的典型信号 |
| :--- | :--- | :--- | :--- |
| **流水仲裁** | 有效请求、就绪未授权、合法替代路径、策略改变决策次数 | 实际调度顺序、资源占用、发射间隔 | 等待由操作数未就绪主导 |
| **数据移动** | 在途请求、有效握手字节、队列深度、反压与消费端饥饿交集 | 分块读写量、复用、有效搬运时间、与计算重叠 | 低吞吐源于需求少，或等待已被隐藏 |
| **同步屏障** | 生产完成、等待者就绪、唤醒时刻、并行工作 | 依赖边、阶段起止与最长路径 | 缩短等待无法提前后继完成时间 |

### RTL 探针生命周期与主干洁净规范

为避免一次性诊断信号污染 RTL 主干或拖慢仿真/综合速度，新增 RTL 性能计数器须按复用价值分层管理：

- **优先零侵入**：小窗口或单 tile 因果验证优先在 Verilator 侧用外挂 monitor / DPI-C / 波形后处理统计四层联合事件，不修改 RTL。
- **临时探针分支（默认）**：针对单个假设的特化联合计数探针仅在独立临时分支（如 `probe/<tag>`）实现，并将 `.patch` 随 `evidence_id` 归档至 `runs/<run_id>/probes/`；**禁止合入 RTL 主干**，进入 `hw_opt` 时必须切回干净基线再实施微架构改动。
- **开关门控的常驻骨架（精选）**：仅当某计数器在 **$\ge 2$ 个算子或轮次**中高频复用时（如 PE 气泡、CUTE FIFO 阻塞、L2/L3 CHI/DRAM 有效 beats、同步停顿），才接入统一性能计数框架（如 `XSPerf` / Chisel `Config` 开关 / `ifdef ENABLE_PERF_COUNTERS`）单独提交，**默认构建关闭、性能分析构建开启**。

---

## 4. 双侧采集与导入命令

```bash
# 1) 查看 gap_review 与 dynamic_plan.identity
python3 -m diffperf audit-context --run-id "$RUN" --target "$TARGET" --stage HW > context.json

# 2) 生成配对探针模板（不触碰任何设备）
python3 -m diffperf hw-evidence --run-id "$RUN" --target "$TARGET" --plan "avoidable queue wait" > plan.json

# 3) 可选：通过 probe 流程跟踪采集（将 plan.json 的 rtl / model 分别存为请求文件）
python3 -m diffperf request-probe --run-id "$RUN" --target "$TARGET" --stage HW --provider XSAI --spec rtl-request.json
python3 -m diffperf request-probe --run-id "$RUN" --target "$TARGET" --stage HW --provider LLMCompass --spec model-request.json
python3 -m diffperf attach-probe  --run-id "$RUN" --probe-id "$RTL_ID"   --result rtl.json
python3 -m diffperf attach-probe  --run-id "$RUN" --probe-id "$MODEL_ID" --result model.json

# 4) 导入双侧快照（支持 @<probe_id> 或直接传 JSON 路径）
python3 -m diffperf hw-evidence --run-id "$RUN" --target "$TARGET" --rtl "@$RTL_ID" --model "@$MODEL_ID"
```

- 每次导入都是完整快照，规范化后按内容 SHA-256 存入 `iterations/<iter>/hw_evidence/` 并返回 `evidence_id`；单侧导入会标记缺失，补齐后重新提交双侧。

---

## 5. 数据契约（JSON Schema 速查）

### 顶层字段

| 字段组 | 必填字段 | 说明 |
| :--- | :--- | :--- |
| **身份绑定**（两侧完全一致） | `run_id`, `iteration`, `target`, `snapshot_sha256` | 直接复制自 `context.json` 的 `dynamic_plan.identity` |
| **配对语义**（两侧完全一致） | `workload`, `architecture`, `mapping`, `cycle_domain`, `hypothesis` | 标识负载、固定架构、映射、统一周期域与原始假设 |
| **提供方元数据**（各自填写） | `revision`, `source`, `definitions`, `disjoint` (`true`), `windows` | `definitions` 须解释全部 `details` 键（RTL 侧还须解释 4 个 `events`） |
| **反事实预测**（仅 `model` 可选） | `what_if`: `{change, method, control, uncertainty, fixed_resources: true, baseline_e2e, candidate_e2e}` | `baseline_e2e` 须等于快照实测 E2E；`gain = baseline_e2e - candidate_e2e <= opportunity_ceiling` |

### 配对窗口示例（完整样例见 [`tests/test_hw_evidence.py`](tests/test_hw_evidence.py)）

```json
// RTL 侧窗口（可用逐周期布尔数组 trace 替代 events，引擎自动做前缀逻辑与）
{"id": "transfer.1", "boundary": "enqueue to completion", "work": 32, "work_unit": "bytes", "calls": 1,
 "cycles": 10, "details": {"beats": 2},
 "events": {"demand": 9, "blocked": 6, "actionable": 4, "exposed": 3}}
```

```json
// Model 侧窗口
{"id": "transfer.1", "boundary": "enqueue to completion", "work": 32, "work_unit": "bytes", "calls": 1,
 "cycles": 6, "details": {"service": 6}, "assumptions": "no queue wait", "overlap": "serial"}
```

---

## 6. 状态机与审批门控

| 状态 | 含义与处理规则 |
| :--- | :--- |
| `BLOCKED_ON_DATA` | 缺少某侧导出或存在 `null` 事件；`findings` 须为空、`delta_uarch_cycles` 须为 `0` |
| `NO_EXPOSED_OPPORTUNITY` | `opportunity_ceiling == 0`；否决该候选或扩大观测窗口 |
| `OBSERVED` | 存在暴露机会但尚无 `what_if`；可记录诊断，**不能**审批 `hw_opt` |
| `NO_GAIN` | `what_if` 预测净收益 `<= 0`；保留负结果，不进入慢路径 |
| `REVIEWABLE` | `0 < predicted_saving <= opportunity_ceiling`；满足 `min_gain_pct` 且人工审批后可解锁 `hw_opt` |

### 审计提交与审批命令

```bash
python3 -m diffperf record --run-id "$RUN" --target "$TARGET" --stage HW --result review.json
python3 -m diffperf report --run-id "$RUN"
# 核对竞争解释与阈值后，人工解锁慢路径
python3 -m diffperf loop next-phase --run-id "$RUN" --approve-hw
```

- **单机制审查**：每次 `record --stage HW` 只确认一个机制（`len(findings) == 1`），绑定当前 `evidence_id`、`hypothesis`、`verification_evidence` 与 `alternative_review`，且 `delta_uarch_cycles <= finding.estimated_cycles <= opportunity_ceiling`（同时不超过剩余可归因 gap）。
- **强绑定防绕过**：审批时 `finding.recommended_change` 必须严格等于 `what_if.change` 且预测收益达到 `min_gain_pct`。证据内容、目标或迭代变更后自动失效，需重新审核；即使关闭人工审批，动态证据校验依然生效。
