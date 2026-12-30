# DiffPerf 工作流设计：面向 AICPU 的因果差分性能分析与优化

> **核心定位**：DiffPerf 是一套面向 AICPU（CPU 核 + 向量/矩阵加速单元 + 共享存储紧耦合架构）的软硬件协同性能分析与优化流程。它通过**“全图选目标 + 局部双图找根因 + 证据驱动验收”**，把性能调优从靠直觉试错推进到可解释、可验证的因果闭环。
>
> **配套手册**：硬件建图规范、差分算法与 CLI 审批细则见 [`HW_FLOW.md`](HW_FLOW.md)。

---

## 1. 设计动机：从“假设驱动”转向“因果差分驱动”

### 1.1 为什么旧流程容易产出“零收益”硬件优化？

在早期的自动化迭代中，即使加入了严格的实测验证门槛，Agent 提出的硬件改动仍频繁零收益。根本原因不在验证不够严，而在**分析范式仍是“假设驱动”**：
1. 看到某个聚合计数高（如某阶段总耗时大、队列偶发阻塞），便凭读代码直觉直接猜测一个局部微架构改法；
2. 但聚合计数只回答了**“发生了什么症状（What）”**，既无法说明该事件是否真的暴露在关键路径上（大量局部等待会被乱序或并行隐藏），也无法追踪跨部件的真实因果链（真正拖慢终点的根因往往在几十拍之外的上游控制或共享资源竞争）。

### 1.2 新流程的三大方法论支柱

为彻底扭转“先猜方案、再做验证”的盲区，新流程整合了三项核心思想，形成**先定因果、再推方案**的分析体系：

| 方法论支柱 | 解决的核心痛点 | 在 DiffPerf 中的落地方式 |
| :--- | :--- | :--- |
| **双图差分分析**<br/>（开题报告 4.3 节） | AICPU 紧耦合执行无法套用传统 CPU/GPU 指标框架，需要从“看到差距”直达“具体硬件机制” | 定义统一执行依赖图，对比**预期执行图 $G_E$** 与**实测执行图 $G_A$**，沿诊断决策树定位异常边与缺失重叠 |
| **时间比例归因**<br/>（TEA, ISCA '23） | 计数高的事件未必拖慢终点；无时间比例约束会把被隐藏的局部停顿误当主瓶颈 | 在任务/窗口完成点按**真实暴露时间**分解耗时，同一周期只归因一次，过滤被并行掩盖的伪热点 |
| **微架构因果追踪**<br/>（MicroFlow, MICRO '26） | 扁平日志丢弃了事件间的因果关系，无法跨层解释“是谁导致了停顿” | 用 **FID（事务流 ID）+ RID（共享资源 ID）** 记录生命周期与资源占用/释放，直接回溯停顿源头 |

### 1.3 两级差分与三重参照

DiffPerf 通过**全图**与**局部**两级差分衔接，兼顾全局排序速度与局部归因精度：

| 参照对象 | 含义与来源 | 所属尺度 | 核心用途 |
| :--- | :--- | :--- | :--- |
| **Oracle（$O$）** | LLMCompass 轻量架构模型（理想映射） | 全图算子 DAG | 快速估算各算子 E2E 潜在收益，锁定主攻目标 |
| **Expected（$E$）** | 固定当前软件映射、真实数据依赖与必要硬件约束生成的局部预期执行图 $G_E$ | 局部程序片段 | 建立“相同工作在固定资源下本可怎样执行”的合法参照 |
| **Actual（$A$）** | 从 RTL 实测与同口径事务探针重建的实测执行图 $G_A$ | 全图 / 局部 | 还原真实硬件事件、资源竞争与实际完成时间 |

在同一计时边界下，端到端差距被清晰拆分为两段：

$$T_{\text{Actual}} - T_{\text{Oracle}} = \underbrace{(T_{\text{Expected}} - T_{\text{Oracle}})}_{\text{当前软件映射与必要约束}} + \underbrace{(T_{\text{Actual}} - T_{\text{Expected}})}_{\text{实际执行偏离预期的部分（HW/analyze 聚焦）}}$$

- **全图差分（$A$ vs $O$）** 回答 **“选哪里”**：缩短哪个算子/内核族最能让整图提前完成？
- **局部差分（$A$ vs $E$）** 回答 **“慢在哪一步”**：具体是哪条依赖或资源许可推迟了完成时间？
- **配对验收** 回答 **“改动有效吗”**：解除该限制后，目标算子与整图 E2E 是否真实提前？

> **归因守恒原则**：所有差距最终归入四类——建模偏差（`MODEL_ALIGNMENT_GAP`）、软件损失（`SW_OPTIMIZATION_GAP`）、微架构损失（`UARCH_BOTTLENECK_GAP`）及未解释残差（`RESIDUAL`），始终满足 $\text{Total Gap} = \Delta C_{\text{model}} + \Delta C_{\text{sw}} + \Delta C_{\text{uarch}} + \Delta C_{\text{residual}}$。证据不足的部分一律留在残差中，绝不强行归因。

---

## 2. 端到端闭环流程（S1–S5）

```mermaid
flowchart TD
    S1["S1 · 冷启动数据对齐<br/>统一模型与实测的算子 DAG"]
    S2["S2 · E2E 优先级排序<br/>串行 & 双流 DAG 锁定 Top-1 目标"]

    subgraph S3["S3 · 单算子软硬件协同循环（聚焦当前目标）"]
        SW["S3-SW · 软件分析与优化<br/>核实映射、分段计时、sw_opt 与 Model-SW 校准"]
        HWA["S3-HW 分析 · HW/analyze (A1–A5)<br/>对比预期图 G_E 与实测图 G_A，定位可避免等待"]
        HWO["S3-HW 优化 · HW/optimization (O1–O5)<br/>推导候选、闭环预测、审批实现与无探针验收"]

        SW -->|"提交当前映射与剩余差距"| HWA
        HWA -->|"确证可避免瓶颈<br/>(OPPORTUNITY_CONFIRMED)"| HWO
    end

    S4["S4 · 统一迭代账本与报告<br/>沉淀实测快照、诊断报告与优化前后对比"]
    S5{"S5 · 预算与退出判定<br/>（单算子收敛 / 阶段切换 / 全局停机）"}
    DONE["输出最终优化分支与归因报告"]

    S1 --> S2
    S2 -->|"选定 Top-1 active_target"| SW
    S3 -.->|"每轮实测与诊断实时沉淀<br/>（不中断当前算子循环）"| S4
    HWA -->|"仅受必要约束或本轮证据不足"| S5
    HWO -->|"本轮验收完成（成功或回退）"| S5
    S5 -->|"回到 SW 释放新硬件潜力 / 复查映射"| SW
    S5 -->|"继续未完成的硬件诊断"| HWA
    S5 -->|"单算子退出：复用 S4 最新全图数据重选目标"| S2
    S5 -->|"满足全局停机条件"| DONE
```

### S1 · 冷启动数据导入与全图复用（Ingest & Alignment）

- **冷启动对齐**：首轮运行导入 `LLMCompass` 导出的 `oracle_snapshot.json` 与 `XSAI` 导出的 `actual_snapshot.json`（已有日志/CSV 通过 `adapters.py` 转换），校验节点覆盖、工作量一致、计时边界（`GGML node` vs `AME macro`）及周期守恒。
- **零重复仿真的数据复用**：进入 S3 后不再为 S1 单独重跑基线仿真：
  - 仅校准模型（`model_cal`）时复用原实测快照；
  - 探针采集（`probe`）用同镜像核对无观测扰动，诊断结果跨轮沉淀但与正式基线隔离；
  - 软件或硬件优化验收通过后，无探针正式全图实测直接更新为下轮基线。

### S2 · 端到端收益驱动的优先级排序（E2E Impact Ranking）

同时计算**单算子/内核族可压降空间**与**双流异步 DAG 关键路径敏感度**，避免选中占比极小的高倍数算子或被另一执行流完全隐藏的伪热点：

1. **串行空间**：$\Delta C_i = \max(0, \text{Actual}_i - \text{Oracle}_i)$，对应 $\text{Gain}_{\text{serial}}(i) = \Delta C_i / T_{\text{E2E, actual}}$。
2. **双流异步 What-If**：在 `matrix + vector` 并行依赖图上将目标节点替换为 Oracle 周期，重算整图 `Makespan` 缩减量 $\Delta T_{\text{E2E}}^{\text{async}}(i)$。
3. **内核族聚合**：将共享同一内核的调用归族（如 7 个 Q8 线性层归为 `q8_linear_family`），整族同步替换重算，避免重复叠加收益。

### S3-SW · 软件分析与优化

在进入硬件深挖前，先固化软件侧事实，避免把软件冗余误判为硬件瓶颈：
1. **核实执行路径**：记录实际二进制、开关、分块、布局与循环结构，为后续生成 $G_E$ 提供准确输入。
2. **补齐分段计时**：仅有节点总耗时时先发 `ProbeRequest` 获取量化、打包、矩阵调用、后处理等子阶段拆分（嵌套项只用于解释父窗口）。
3. **原子优化与 Model-SW 校准**：每次隔离一项 `sw_opt`（NEMU 验真 + Z1 实测，目标与 E2E 同步改善才提交）；缺少原生 ISA 导致的必然转换由 `model_sw_align` 校准，不计为实测收益。

### S3-HW · 硬件性能分析与优化

> **固定架构铁律**：核数、时钟、发射宽度、寄存器数量、矩阵与向量算力、各级缓存容量和组织、bank 数、接口位宽及峰值带宽全程冻结。允许增减队列与缓冲深度（含 ROB、MSHR、写缓冲）及端口数量，前提是各项冻结上限保持不变。按 [HW_FLOW §0.1](HW_FLOW.md) 比对基线锁与生成资源，人工与自动审批均不能豁免。禁止架构扫参和独立容量或峰值带宽微基准。可在目标负载窗口测量 L3 CHI / DRAM 有效带宽并结合需求与排队归因，禁止用实测吞吐覆盖模型峰值。

S3-HW 明确拆分为**诊断（`HW/analyze`）**与**优化（`HW/optimization`）**两段——**未通过诊断确证可避免瓶颈，绝不推导或实施 RTL 改动**。完整建图规范与算法见 [`HW_FLOW.md`](HW_FLOW.md)。

#### 第一段：`HW/analyze`（A1–A5，从双图差分定位瓶颈）

```mermaid
flowchart LR
    A1["A1 选定片段<br/>统一工作量与完成终点"] --> A2["A2 构建预期图 G_E<br/>当前映射 + 固定资源合法调度"]
    A1 --> A3["A3 重建实测图 G_A<br/>同口径 RTL 事务与资源追踪"]
    A2 --> A4["A4 双图对齐与关键路径差分<br/>识别异常边、新增依赖与丢失重叠"]
    A3 --> A4
    A4 --> A5{"A5 因果验证<br/>能否在固定资源下避免？"}
    A5 -->|"OPPORTUNITY_CONFIRMED"| OUT1["交付瓶颈报告 → 进入 O1"]
    A5 -->|"CONSTRAINT_BOUND"| OUT2["记为必要约束 → 回 SW 或退出"]
    A5 -.->|"模型漏约束"| A2
    A5 -.->|"缺观测证据 (NEED_DATA)"| A3
```

- **A1 · 选定片段与终点**：基于 `gap_review` 锁定差距最大的子阶段与关联部件，明确“何为完成”（区分首结果、稳态相邻完成间隔与尾部排空）。
- **A2 · 构建局部预期图 $G_E$**：从真实二进制恢复动态指令/微操作与数据依赖，在固定硬件资源下做合法参考调度（**仅局部临时生效，不拖慢主干 Oracle**），同时输出 A3 所需的观测清单。
- **A3 · 重建实测图 $G_A$**：用与 $G_E$ 相同的事件定义、工作量键及 `FID/RID` 追踪真实握手、占用与释放，覆盖主路径与预期之外的重试/阻塞。
- **A4 · 双图对齐与关键路径差分**：先比终点时长与控制前驱，再沿共同事件计算偏移 $\delta(v) = t_A(v) - t_E(v)$ 与区间增量 $\delta(v) - \delta(u)$，精准区分**产生差距的源头**与**仅传递延迟的下游**。
- **A5 · 验证根因并输出诊断结论**：通过独立窗口或闭环重放排除竞争解释，产出结构化结论（`NEED_DATA` / `CONSTRAINT_BOUND` / `LOCALIZED` / `OPPORTUNITY_CONFIRMED`）。只有确证为 `OPPORTUNITY_CONFIRMED` 时，才交付**瓶颈报告**进入优化阶段。

> **直觉案例：为什么加载快了 10 拍，整个矩阵任务反而晚了 50 拍？**
> 假设第二次矩阵计算依赖第一次计算的部分和（第 100 拍就绪）与新加载的操作数：
> - **预期图 $G_E$**：第 20 拍发出加载（耗时 60 拍）→ 第 80 拍数据到达（尚有 20 拍裕量，与前一次计算并行重叠）→ 第 100 拍启动计算（40 拍）→ **第 140 拍完成**。
> - **实测图 $G_A$**：第 100 拍才发出加载（耗时虽缩至 50 拍）→ 第 150 拍数据才到（控制前驱从“部分和”切换为“操作数”）→ 第 150 拍启动 → **第 190 拍完成（净晚 50 拍）**。
> - **双图差分一眼抓出根因**：问题根本不在加载速度，而在**第 20 拍为何未发出加载**——发晚 80 拍、加载快 10 拍、原有 20 拍裕量吸收部分延迟，净暴露 +50 拍。接下来 A5 只需核查第 20 拍的发射许可（请求未生成 → 回 SW；寄存器不可复用 → 修 $G_E$；仅因保守等待前任务提交 → 确证为可避免的 RTL 控制瓶颈）。

#### 第二段：`HW/optimization`（O1–O5，从瓶颈报告到正式验收）

1. **O1 · 多方案推导**：围绕同一份瓶颈报告比较多种固定资源内的实现方案，明确应改变的中间指标、覆盖范围与潜在副作用。
2. **O2 · 闭环收益预测与审批**：核对四层联合事件（`demand ≥ blocked ≥ actionable ≥ exposed`），通过闭环回放校验跨迭代可累加性；仅当暴露上限与预测净收益均达到 `--hw-min-gain-pct`（默认 `0.5%`）且通过审批后，才解锁 RTL 修改。
3. **O3 · 无探针基线实现与本地预验证**：切回无探针 RTL 基线实现，审查共享模块副作用（如公共 `ExeUnit` 对 `Mcfg` 的影响、冲刷优先级与写回元数据）；上 Z1 前须通过 Verilator 目标单元边界测试 + 标量/向量/矩阵全单元冒烟测试（NEMU 仅验软件）。
4. **O4 · 无探针配对验收**：在无探针 RTL 与无诊断标记的同一正式负载上实测，满足**功能通过 + 目标算子周期严格下降 + E2E 净收益达标**三重条件才独立 commit 并更新基线；否则自动回滚并归档预测误差。
5. **O5 · 失败归因闭环**：若中间指标未变或引入额外开销，回 O1 调整方案；若中间指标已充分改善且排除副作用但下游仍无响应，回 A5 重查因果边。

### S4 · 统一迭代账本与 S5 · 循环编排

- **S4（零冗余目录）**：`runs/<run_id>/` 根目录保存跨轮状态（`case_meta.json`、`ledger.json`、`loop_state.json`、`architecture.lock.json`、`report.md`）；单轮快照、日志、证据与前后差异隔离存放于 `iterations/iter_NNN_<tag>/`。`report.md` 的 `0.1 Optimization Impact` 并列展示目标算子、其余算子与 E2E 变化。
- **本地输出与清理门禁** 每个 run 只允许 `iterations/`、`accepted/`、`tmp/` 三类子目录。每轮的探针请求、结果、候选补丁和验证证据归属对应的 iteration。最终成果归入 accepted。配置、状态与汇总文件放在根目录。控制逻辑统一实现于工作流代码中。禁止在 runs 下另外创建临时目录。
- **回收顺序** 执行器仅使用已分配的临时目录。先写入决策并核对永久证据，再回收整轮临时目录。跨轮复用需登记原因和最后使用轮号。任务退出前验证可恢复的提交历史，回收干净工作树并执行 `cleanup --check`。任何残留、越界路径、未归档工作或校验失败都阻止宣告完成。具体命令见 [SKILL.md](SKILL.md#trace-cleanup)。

- **S5（两级退出与全局停机）**：
  - **阶段切换**：单阶段达 `--phase-max-trials` / `--phase-max-hours` / `--max-no-gain-streak` 后复核切换；
  - **目标退出**：目标差距 `< --gap-pct`、完整一轮 SW+HW 零进展、确认 `CONSTRAINT_BOUND`，或每满 `--rerank-every-rounds`（默认 2 轮）触发全局重排；
  - **全局停机**：E2E 差距 `< --gap-pct` 或达 `--max-hours` / `--max-trials` 上限。

---

## 3. 工具架构与现状映射

DiffPerf 采用 **“确定性引擎（`diffperf/`）+ 可插拔执行器（`executors/`）+ Agent 编排层（`SKILL.md` / `workflows/`）”** 三层架构，确保数值校验与门控 100% 确定，语义推理与源码分析交给 Agent。

```mermaid
flowchart LR
    LC["LLMCompass<br/>(Oracle / 局部预期图)"] --> S1["S1 对齐快照"]
    XS["XSAI / xsai-env<br/>(Actual / RTL 事件)"] --> S1
    S1 --> S2["S2 E2E 排序"] --> S3["S3 Agent 协同分析与改码"]
    S3 -->|"证据与结论"| S4["S4 账本与报告"]
    S4 --> S5["S5 循环引擎 (opt_loop)"]
    S5 <-->|"构建 / 验真 / 实测"| EXE["可插拔执行器 (executors/)"]
    EXE -->|"回传全图日志"| S1
    S3 -.->|"缺事件/窗口"| PR["ProbeRequest"]
    PR -.-> LC
    PR -.-> XS
```

### 核心目录结构

```text
DiffPerf-Workflow/
├── DESIGN.md                 # 全局架构与方法论蓝图（本文）
├── HW_FLOW.md                # 硬件因果差分分析、优化与 CLI 审批手册
├── SKILL.md                  # Agent 交互式执行规范
├── diffperf/                 # 确定性核心引擎（零第三方依赖）
│   ├── schema.py             # 双侧快照与 Probe 数据契约
│   ├── adapters.py           # XSAI 日志 / 对比 CSV 适配器
│   ├── ingest.py             # S1 · 双侧对齐与守恒校验
│   ├── ranker.py             # S2 · 串行 & 2-stream DAG What-If 排序
│   ├── audit_guides.py       # S3 · SW/HW 审计清单与输出 Schema
│   ├── hw_evidence.py        # S3-HW · 差距对账、配对证据与 ROI 审批门控
│   ├── ledger.py             # S4 · 迭代账本、跨轮 Diff 与精简报告
│   ├── opt_loop.py           # S5 · 执行器解耦循环与三重验收控制
│   └── cli.py                # 统一 CLI：`python3 -m diffperf <subcommand>`
├── executors/                # 平台执行器（xsai_pldm_z1.py, xsai_pldm_rtl.py）
├── workflows/                # 多 Agent 批处理编排（diffperf_analyze.py）
└── tests/                    # 单元测试（test_hw_evidence.py, test_opt_loop.py）
```

### 核心 CLI 速查（硬件配对证据与审批命令见 [`HW_FLOW.md#5`](HW_FLOW.md#5-现有-cli-证据与审批命令附录)）

```bash
# S1–S2：冷启动导入与 E2E 排序
python3 -m diffperf adapt-xsai-log --log <xsai.log> --run-id <run_id>
python3 -m diffperf ingest --run-id <run_id>
python3 -m diffperf rank   --run-id <run_id> --top 10

# S3–S4：导出上下文、记录审计、原地迭代与生成报告
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage SW
python3 -m diffperf record        --run-id <run_id> --target <target_id> --stage SW --result result.json
python3 -m diffperf iterate       --run-id <run_id> --log <new.log> --kind sw_opt --tag <tag> --applied "<改动>" --focus-target <target>
python3 -m diffperf report        --run-id <run_id>

# S5：自动化协同循环
python3 -m diffperf loop init       --run-id <run_id> --executor <plugin.py:Class> --config <cfg.json> --source-repo <repo>
python3 -m diffperf loop status     --run-id <run_id>
python3 -m diffperf loop step       --run-id <run_id> --action-type sw_opt --summary "<改动摘要>"
python3 -m diffperf loop next-phase --run-id <run_id> [--approve-hw] --note "<切换说明>"
```

---

## 4. 演进里程碑与当前实现状态

> **现状说明**：当前 CLI 的 `diffperf loop` 使用 `analyze` / `implement` 两个 HW 子状态，`hw-evidence` 已实现配对窗口与 ROI 审批校验；**双图自动生成、事务对齐与图差分诊断引擎**为下一阶段待实现的自动化模块。

| 阶段 | 核心能力 | 当前状态 |
| :--- | :--- | :--- |
| **1. 全图差分** | 双侧契约导入、DAG 守恒校验、串行/双流排名、归因账本 | 已实现 |
| **2. 协同循环** | 可插拔 SW/RTL 执行器、两级退出/重排、三重验收与精简报告 | 已实现 |
| **3. 证据门控** | 配对窗口导入、四层联合计数、ROI 硬门槛与 `evidence_id` 强审批 | 已实现 |
| **4. 双图差分引擎** | 统一事件导出（FID/RID）、$G_E/G_A$ 自动对齐、关键路径差分与决策树诊断 | 方法已定稿，待工具化 |
| **5. 闭环实证** | 合成已知瓶颈基准校验 + 真实 LLM 负载下优化前后双图对比验证 | 待验证 |
