# 硬件因果差分分析与优化操作手册（`HW_FLOW`）

> **本文定位**：本手册是 [`DESIGN.md`](DESIGN.md) 中 **S3-HW 阶段**的权威操作规范，定义执行依赖图契约、双图差分诊断决策树（`HW/analyze` A1–A5）、优化闭环（`HW/optimization` O1–O5）以及当前 CLI 的证据审批命令。
>
> **核心铁律**：**先用因果图解释“同一份工作为何更晚完成”，再推导优化方案**；禁止资源扩容、架构扫参、独立容量/峰值带宽微基准，也禁止用实测吞吐覆盖模型峰值带宽。

---

## 0. 概念速查：诊断结论 vs. CLI 审批状态

阅读本手册时，请务必区分两套彼此独立的状态：

| 维度 | 归属阶段 | 描述对象 | 状态取值 |
| :--- | :--- | :--- | :--- |
| **诊断结论** | `HW/analyze` (A5) | **瓶颈本身**（是否已定位并证明可避免） | `NEED_DATA` / `CONSTRAINT_BOUND` / `LOCALIZED` / `OPPORTUNITY_CONFIRMED` |
| **审批状态** | `HW/optimization` (O2) | **单个候选方案**（是否满足收益与门控） | `BLOCKED_ON_DATA` / `NO_EXPOSED_OPPORTUNITY` / `OBSERVED` / `NO_GAIN` / `REVIEWABLE` |

同一份 `OPPORTUNITY_CONFIRMED` 瓶颈报告可以派生多个候选方案，每个方案独立走 O2 证据校验与审批。

---

## 1. 统一执行依赖图规范（融合 MicroFlow + TEA）

为了把 RTL 实测与硬件预期模型放在同一坐标系下逐事件差分，两侧必须共用同一套依赖图表示：

### 1.1 图元素与因果编码

1. **节点 = 动态事件**：每个节点记录发生时刻 $t(v)$、所属部件、有效工作量及逻辑工作键（如 `调用ID / Tile坐标 / K步 / 元素范围`）。
   - 借鉴 **MicroFlow**：为每条动态事务分配 **`FID`（Flow ID）** 串联其跨阶段生命周期；为共享硬件结构（队列槽位、写回端口、MSHR、Cache Line）分配 **`RID`（Resource ID）** 记录占用、等待与释放代际，直接保留因果链而非事后猜测。
2. **边 = 显式执行约束**：严格区分六类因果边——**控制依赖、数据依赖、资源占用/释放、协议握手、同步屏障、下游反馈**（反馈按动态迭代展开，资源释放连向实际复用者；仅时间邻近不构成因果边）。
3. **汇合点最晚许可计时**：对指向事件 $v$ 的每条入边 $(u,v)$，分别记录实测间隔 $t(v)-t(u)$ 与前驱固有延迟 $d(u,v)$：
   - 最早就绪时刻为 $t_{\text{ready}}(v) = \max_u\big(t(u) + d(u,v)\big)$；
   - 其余输入与最大值的差为**松弛裕量（Slack）**，说明其延迟已被主前驱掩盖；
   - $t(v) - t_{\text{ready}}(v)$ 为就绪后仍未启动的**显式等待**（仲裁、同步或未知），**只记一次，绝不重复分摊给每条输入边**。
4. **时间比例对账（借鉴 TEA）**：分别在 $G_E$ 和 $G_A$ 的任务/窗口完成点按真实暴露时间对账，将总耗时分解为**正常推进、供数不足、资源等待、输出反压、控制开销与未知**（同一视角每拍只计一次，并发阻塞保留为联合类别），确保优化聚焦在真正拖慢终点的环节。

### 1.2 AICPU 关键部件同口径观测清单

按实际目标路径选取对应部件，确保模型生成点与 RTL 探针点一一对应：

| 部件 / 路径 | 两侧共同记录的事件 | 重点对比的差异 | XSAI 典型切入点 |
| :--- | :--- | :--- | :--- |
| **CPU → 加速单元** | 可发送、握手、入队、就绪、获准、启动、退休 | 何时具备合法条件，哪项许可推迟了发送 | `TaskController`、发射队列 |
| **矩阵供数** | 按 M/N/K 分块追踪 A/B/C 加载、写入、读出与消费 | 首/末块到达、复用、供数间隔及与计算重叠 | `CUTETOP` A/B/C 数据控制器 |
| **矩阵计算阵列** | 有效输入、阵列推进、部分和、结果可见、资源归还 | 有效 MAC、启动间隔、填充/排空与尾块利用 | CUTE 计算引擎 |
| **向量流水** | 按 VL/SEW/LMUL/掩码追踪元素组读、算、转发、写、归还 | 首组可消费时刻、分片间隔、空组占用与链式执行 | `VSplit`、`VMergeBuffer`、VFEX |
| **共享存储与交接** | 有效字节范围、拆分/合并、仲裁、返回、可见与下游接收 | 排队与服务时长、重放、L3/DRAM 有效带宽与交接延迟 | `DCache`、`MissQueue`、`Sbuffer`、`LoadQueueReplay` |

---

## 2. `HW/analyze` 操作细则（A1–A5）

| 步骤 | 核心问题 | 关键动作与防错要点 | 交付给下一步 |
| :--- | :--- | :--- | :--- |
| **A1 选片段** | 同一份工作从何开始、何为完成？ | 用 `audit-context` 的 `gap_review` 对账，保留负差额与未单列项；锁定差距最大子阶段及其上下游，明确首结果、稳态间隔与排空终点 | 工作清单、窗口与完成事件定义 |
| **A2 建预期图 $G_E$** | 固定资源下本可怎样合法并行？ | 从真实二进制恢复动态指令/微操作与数据依赖，在固定资源下执行参考调度（**仅局部临时生效，轮末回退**）；**严禁把含待查回压的实测 ready 序列作为输入** | 预期图 $G_E$、约束来源与观测清单 |
| **A3 建实测图 $G_A$** | 实际由谁供数、谁占资源、谁放行？ | 覆盖 $G_E$ 关键/近关键路径的全部许可条件，同时允许记录预期之外的重试、额外请求与阻塞；按 `FID/RID` 与逻辑工作键对齐（分拆/合并只计一次有效工作量，**禁止用模型补实测缺边**） | 实测图 $G_A$、事务对应表与覆盖率 |
| **A4 对齐与差分** | 差距在哪产生，多少传到了终点？ | 沿下方**诊断决策树**比对终点、控制前驱与边权偏移 $\delta(v)$；共同限制保留为异常子图，不强行拆摊 | 异常子图、关键前驱与时间差账本 |
| **A5 验证根因** | 预期是否合法，等待能否避免？ | 对照 $G_E$ 核实合法性，用独立窗口或闭环重放排查竞争解释，核对中间事件数量与节奏，输出诊断结论 | 瓶颈报告（或补采/约束记录） |

**A1 先比较整个算子，再决定在哪一段建图。** 在已有的 `boundary_alignment` 中简述以下判断。

1. 按实际执行顺序列出主要子阶段，对齐工作量和计时边界。核对各段与算子总耗时，保留未解释时间，重叠或嵌套区间只计一次。
2. 按差额拍数比较。已有同口径 Expected 时，区分 Actual − Expected 与 Expected − Oracle。否则用 `gap_review.ranked_gaps` 中的 Actual − Serial Oracle 初筛。它可能只有节点级数据。`estimated_nodes` 是分摊值，`substage_cycles` 是原始计数，均不能直接证明子阶段差额。
3. 比较领先阶段的并行遮蔽、等待和下游完成时间，优先追踪传到算子终点的最大差额，说明为何选它。若数据无法区分候选，先补采能区分它们的阶段边界，再对选中阶段和相邻依赖建图。已有局部图不能代替这一步。

**按问题选择观测层级**。L0 用整体计时和热点确定窗口。L1 用已有部件事件重建事务，核对工作量、握手及完成点。只有仍会改变结论的缺边才进入 L2。

向量路径可在 XSAI 构建时选择 `PLDM_TRACE_TABLES=VecExecTrace`，按同一构建的 manifest 解码连续短窗。保留原始事件，避免只保留同一 uopIdx 的首次出现。

```bash
python3 -m diffperf.vector_trace trace.db --events uops.jsonl > vector.json
python3 -m diffperf attach-probe --run-id "$run" --probe-id "$probe" --result vector.json
```

将摘要挂到对应的 XSAI HW 请求，逐微操作明细用于建图。`producers` 仅列出同拍结果与 WB 就绪上升沿唯一匹配的向量或 v0 前驱。缺失匹配不代表没有依赖。先检查覆盖率和重试，再沿物理寄存器、就绪变化和实际握手追到下游。队列驻留时间允许重叠，不能作为收益相加。

A5 仍有竞争解释时，用已有 `request-probe` 登记 L2。用 `reason` 写清假设、反例及各自预期，`requested_fields` 只列缺失信号、关联键和触发窗口。仅在隔离副本加入临时表，保存补丁与 manifest，复核基线计时和丢包后再用 `attach-probe` 回填。证据不足保持 `NEED_DATA`。验收镜像移除临时表并关闭 L1。

### 2.1 A4 诊断决策树与时间偏移法则

对 $G_E$ 与 $G_A$ 的共同事件 $v$（均以各自窗口起点为第 0 拍），定义时间偏移 $\delta(v) = t_A(v) - t_E(v)$。区间 $u \to v$ 的**新增差距**为 $\Delta\delta(u,v) = \delta(v) - \delta(u)$：
- **$\Delta\delta > 0$**：该环节**新产生**了延迟（根因候选）；
- **$\Delta\delta = 0$**：该环节只是**被动传递**上游延迟；
- **$\Delta\delta < 0$**：该环节的裕量**吸收**了部分上游延迟。

```mermaid
flowchart TD
    START["A4 起点：比较终点时长 T_A vs T_E"] --> Q1{"T_A 是否显著长于 T_E？"}
    Q1 -->|"否（误差内或更短）"| OK["核对有无正负抵消<br/>无显著暴露瓶颈"]
    Q1 -->|"是"| Q2{"关键路径的控制前驱<br/>是否发生切换？"}
    Q2 -->|"是（结构变化）"| S_BR["定位首次切换节点：<br/>检查新增依赖边 / 丢失的重叠<br/>（如任务被推迟发射）"]
    Q2 -->|"否（同路径变慢）"| T_BR["沿共同事件分段计算 Δδ(u,v)：<br/>剥离 Δδ=0 的下游传递，<br/>锁定 Δδ>0 的源头环节"]
    S_BR --> A5_IN["交 A5 核查该环节的最早合法时刻与实际阻挡许可"]
    T_BR --> A5_IN
```

### 2.2 视觉图解：加载快了 10 拍，任务为何晚了 50 拍？

```mermaid
flowchart LR
    subgraph GE["预期图 G_E · 加载与前一次计算并行重叠（140 拍完成）"]
        ES["第 20 拍<br/>发送加载"] -->|"加载 60 拍"| ED["第 80 拍<br/>操作数就绪"]
        ED -->|"裕量 20 拍"| EST["第 100 拍<br/>启动计算"]
        ESUM["第 100 拍<br/>部分和就绪"] -->|"决定启动"| EST
        EST -->|"计算 40 拍"| EF["第 140 拍<br/>完成"]
    end
    subgraph GA["实测图 G_A · 加载被推迟，控制前驱切换（190 拍完成）"]
        ASUM["第 100 拍<br/>前任务提交 & 部分和就绪"] -.->|"待验证：保守发送依赖？"| AS["第 100 拍<br/>发送加载"]
        AS -->|"加载 50 拍 (-10)"| AD["第 150 拍<br/>操作数就绪 (+70)"]
        ASUM -->|"已就绪"| AST["第 150 拍<br/>启动计算 (+50)"]
        AD -->|"前驱切换：决定启动"| AST
        AST -->|"计算 40 拍 (Δδ=0)"| AF["第 190 拍<br/>完成 (+50)"]
    end
```

- **偏移拆解**：发送晚 `+80` 拍 → 加载缩短 `-10` 拍（到达晚 `+70` 拍）→ 原有 `20` 拍裕量吸收 `-20` 拍（启动晚 `+50` 拍）→ 计算 `40` 拍不变（$\Delta\delta=0$，纯传递）→ 终点净晚 **`+50` 拍**。
- **A5 判定**：只有证实第 20 拍请求已生成、寄存器与缓冲均合法可用、唯独被前任务提交信号阻挡时，才将虚线确认为 `OPPORTUNITY_CONFIRMED`。

### 2.3 A5 诊断结论与瓶颈报告交付

| 诊断结论 | 含义 | 下一步动作 |
| :--- | :--- | :--- |
| `NEED_DATA` | 关键链缺失或误差足以改变排序 | 明确能区分竞争解释的最小观测需求，回 A3 补采（或模型漏约束则修 $G_E$） |
| `CONSTRAINT_BOUND` | 仅受固定架构/必要软件约束限制 | 返回 SW 调整映射，或记录设计天花板并结束本轮 |
| `LOCALIZED` | 已锁定受限机制，但尚未证实可避免 | 继续核实最早合法时刻与实测时刻间的等待能否合法消除 |
| `OPPORTUNITY_CONFIRMED` | 已证实固定资源内存在可避免的暴露等待 | 交付**瓶颈报告**（含双图、对应表、异常子图、RTL 位置、竞争解释与预期变化的中间指标），进入 O1 |

---

## 3. `HW/optimization` 操作细则（O1–O5）

```mermaid
flowchart TD
    O1["O1 · 基于瓶颈报告推导多种方案<br/>写明预期改变的中间量与副作用"]
    O2{"O2 · 闭环收益预测 + 审批<br/>暴露上限与预测净收益 ≥ hw_min_gain_pct？"}
    O3["O3 · 无探针基线实现 + 本地预验证<br/>Verilator 单元边界 & 全单元冒烟"]
    O4{"O4 · 无探针正式配对验收<br/>功能通过 + 目标严格降 + E2E 达标？"}
    O5{"O5 · 回退并按中间指标归因失败"}
    A5["回 A5 · 复查矛盾因果边"]
    S4["进 S4 · 归档结果与预测误差"]

    O1 --> O2
    O2 -->|"达标且获人工批准"| O3
    O2 -->|"未达标 / 无获批方案"| S4
    O3 -->|"本地验证通过"| O4
    O3 -->|"本地验证失败"| O5
    O4 -->|"通过：独立 commit 并更新基线"| S4
    O4 -->|"未通过"| O5
    O5 -->|"覆盖不足或引入新开销"| O1
    O5 -->|"中间量已改且无副作用，但下游不响应"| A5
    O5 -->|"本轮结束，保留原基线"| S4
```

- **O1 · 方案推导**：绑定瓶颈报告版本，对比同机制下的多种改法，显式评估合法性、事务覆盖率、共享路径与时序风险；若联动改了软件映射，须重建匹配的 $G_E$。
- **O2 · 闭环预测与审批门控**：按 [第 5 节契约](#5-现有-cli-证据与审批命令附录) 校验四层联合事件（`demand ≥ blocked ≥ actionable ≥ exposed`）；通过闭环回放校验**跨迭代可累加性**（核对到达间隔与外围循环是否吸收局部收益）；暴露上限与预测净收益均达到 `--hw-min-gain-pct`（默认 `0.5%`）且通过审批后，才允许改 RTL。
- **O3 · 实现与本地预验证**：强制从**无探针 RTL 基线**实现；逐项审查共享模块（如公共 `ExeUnit` 对 `Mcfg` 的影响）、`flush` 优先级与写回元数据；上 Z1 前必须通过 Verilator 目标单元边界测试 + 覆盖标量/向量/矩阵（含 `Mcfg`/CUTE）的公共路径全单元冒烟测试（NEMU 仅验软件）。
- **O4 · 配对验收**：正式实测使用**无探针 RTL + 无诊断标记的同负载二进制**，必须同时满足：**① 功能完整通过 + ② 目标算子周期严格下降 + ③ E2E 净收益达标**（缺一即回滚）；无论成败均归档 `predicted_saving`、`measured_saving` 与 `prediction_error`。
- **O5 · 失败归因**：若中间指标未按预期变化或新开销抵消收益，回 O1 改方案；若中间指标已充分改变且排除副作用但下游仍无响应，回 A5 重查对应因果边。

---

## 4. 采集预算、探针管理与验证基准

### 4.1 仿真预算与探针生命周期

- **预算纪律**：每轮默认至多 **1 次重量级探针仿真 + 1 次正式验收仿真**；单次探针镜像应同时覆盖主假设、2–3 个主要竞争解释与到达间隔（cadence），最大化单次仿真价值。
- **主干洁净规范**：
  1. **优先零侵入**：小窗口因果/间隔验证优先在 Verilator 外挂 monitor 或波形后处理完成，不改 RTL。
  2. **临时分支隔离（默认）**：假设特化计数器仅放在独立 `probe/<tag>` 分支，补丁与临时模型随 `evidence_id` 归档至 `probes/`，轮末清理，**严禁合入 RTL 主干**。
  3. **开关门控沉淀（精选）**：仅跨 $\ge 2$ 个算子或轮次高频复用的通用骨架计数器，才经编译开关（如 `XSPerf` / `ifdef`）默认关闭后单独提交。

每轮结束前，先归档分析结论、关键样本和验证证据，再清理已用完的 `trace.bin` 等临时产物。仍需复用的轨迹保留到最后一次分析完成。具体操作见 [SKILL.md](SKILL.md#trace-cleanup)。

### 4.2 分析方法正确性验证基准（待自动化测试套件）

| 构造测试场景 | 引擎应输出的正确判断 |
| :--- | :--- |
| 串行链中某阶段慢 8 拍，后续 3 节点均晚 8 拍 | 首次增量为 `+8`，后续增量均为 `0`，终点只晚 `8` |
| 加载晚 10 拍，但原有 20 拍裕量，仍由部分和控制启动 | 仅裕量缩减，终点不变，**不确认**暴露瓶颈 |
| 双任务案例：加载快 10 拍但发射推迟 80 拍 | 识别控制前驱切换、发射许可异常与 `+50` 拍终点差 |
| 两条输入链同时就绪并共同控制启动 | 保留联合限制，不任意归于单条也不重复叠加 |
| 模型 1 条向量请求对应 RTL 多片分拆 + 1 次重放 | 有效工作量只计一次，保留额外请求与重放开销 |
| 预期重叠违反实际寄存器版本或端口约束 | 修订 $G_E$ 后重算，**不误判**为 RTL 缺陷 |
| 关键窗口发生 ID 回绕且丢失代际 | 标记未知并补采，绝不凭时间邻近硬拼因果边 |
| 候选缩短局部间隔但另一路径立即成为新关键路径 | 闭环检出瓶颈转移，按新限制决策下一步 |

> **Q8 Linear 实操切入提示**：在向量后处理（Scale）循环中，若已有计数只看到“写缓冲满”和“派发停顿”却未关联到同一队列项（RID），无法判定提前写回能否让下一组计算更早发射，此时应记 `NEED_DATA`；补采时按 Tile 与有效元素组对齐加载返回、乘法完成、写入接纳、队列归还与下一组派发，对比数据、反馈、提交与下游许可谁最晚到达，再沿最晚前驱继续追查。

---

## 5. 现有 CLI 证据与审批命令附录

| 设计步骤 | 当前 CLI 支持与映射 |
| :--- | :--- |
| **分析 A1–A5** | `audit-context` 提供 `gap_review` 与快照身份；`request-probe` / `attach-probe` 跟踪采集；双图与瓶颈报告另行归档 |
| **候选评估 O1–O2** | 在 `diffperf loop` 的 `analyze` 子状态通过 `hw-evidence` 与 `record --stage HW` 校验配对证据与 ROI |
| **实现验收 O3–O5** | 证据通过并完成自动决策或人工 `--approve-hw` 后进入 `implement` 子状态，执行 `loop step --action-type hw_opt` 并触发三重验收 |

### 5.1 采集、导入与审批命令

```bash
# 1) 导出差距对账与快照身份（dynamic_plan.identity）
python3 -m diffperf audit-context --run-id "$RUN" --target "$TARGET" --stage HW > context.json

# 2) 生成双侧配对探针请求模板（只读，不触碰设备）
python3 -m diffperf hw-evidence --run-id "$RUN" --target "$TARGET" --plan "<hypothesis>" > plan.json

# 3) 可选：通过 probe 流程登记并回挂双侧导出
python3 -m diffperf request-probe --run-id "$RUN" --target "$TARGET" --stage HW --provider XSAI --spec rtl-request.json
python3 -m diffperf request-probe --run-id "$RUN" --target "$TARGET" --stage HW --provider LLMCompass --spec model-request.json
python3 -m diffperf attach-probe  --run-id "$RUN" --probe-id "$RTL_ID"   --result rtl.json
python3 -m diffperf attach-probe  --run-id "$RUN" --probe-id "$MODEL_ID" --result model.json

# 4) 导入双侧快照（支持 @<probe_id> 或 JSON 文件路径）
python3 -m diffperf hw-evidence --run-id "$RUN" --target "$TARGET" --rtl "@$RTL_ID" --model "@$MODEL_ID"

# 5) 记录审核结论、刷新报告并人工解锁 HW/implement
python3 -m diffperf record --run-id "$RUN" --target "$TARGET" --stage HW --result review.json
python3 -m diffperf report --run-id "$RUN"
# loop init 选择 --no-hw-approval 时省略 --approve-hw。证据和收益均通过则自动进入实现，否则记录原因并结束该轮。
python3 -m diffperf loop next-phase --run-id "$RUN" --approve-hw
```

### 5.2 配对快照核心契约与候选状态

| 字段组 | 必填字段 | 约束说明 |
| :--- | :--- | :--- |
| **身份绑定**（两侧一致） | `run_id`, `iteration`, `target`, `snapshot_sha256` | 直接复制自 `context.json` 的 `dynamic_plan.identity` |
| **配对语义**（两侧一致） | `workload`, `architecture`, `mapping`, `cycle_domain`, `hypothesis` | 标识负载、固定架构、映射、统一周期域与原始假设 |
| **提供方元数据** | `revision`, `source`, `definitions`, `disjoint` (`true`), `windows` | RTL 侧每个窗口须提供 `demand ≥ blocked ≥ actionable ≥ exposed`（未知填 `null`，禁填 `0`，禁由边际计数推导）；模型侧可选记 `scoped_refinement` |
| **反事实预测**（`model` 可选） | `what_if`: `{change, method, control, uncertainty, fixed_resources: true, baseline_e2e, candidate_e2e}` | `baseline_e2e == 快照实测 E2E`，`gain <= opportunity_ceiling`，建议补充 `cadence_check` |

| 候选审批状态 | 处理规则 |
| :--- | :--- |
| `BLOCKED_ON_DATA` | 缺某侧导出或存在 `null` 事件；`findings` 须为空、`delta_uarch_cycles` 须为 `0` |
| `NO_EXPOSED_OPPORTUNITY` | `opportunity_ceiling == 0`；否决该候选，跳过正式验收 |
| `OBSERVED` | 有暴露机会但尚无 `what_if`；仅可诊断归档，**不能**审批 |
| `NO_GAIN` | `what_if` 预测净收益 `<= 0`；保留负结果 |
| `REVIEWABLE` | `0 < predicted_saving <= opportunity_ceiling`；须同时满足 `e2e_ceiling_pct` 与 `predicted_pct >= hw_min_gain_pct` 及所配置的审批策略 |

> **离线自检**：运行 `python3 -B -m unittest discover -s tests -v`（合成数据样例见 [`tests/test_hw_evidence.py`](tests/test_hw_evidence.py)）。
