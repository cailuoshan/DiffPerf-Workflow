# DiffPerf Workflow：LLMCompass 上限与 XSAI 实测性能差距归因分析流程与工具设计

## 1. 背景与核心问题

在面向 XSAI（RISC-V + RVV + CUTE/AME 矩阵扩展）评估 `llama.cpp`（如 `Qwen3-0.6B` Prefill/Decode）性能时，我们将 **LLMCompass 架构级理论上限（Oracle）** 与 **XSAI 实测运行周期（Actual）** 进行逐节点对比，得到每个算子以及端到端的性能差距（`Gap = Actual - Oracle`）。

这一性能差距并非单一原因造成，最终必然归属于**三类本质不同、优化责任主体不同**的来源：

| 归因类别 | 英文标识 | 本质含义 | 优化动作与对上下界的影响 |
| :--- | :--- | :--- | :--- |
| **第一类：建模未对齐** | `MODEL_ALIGNMENT_GAP` | LLMCompass 忽略或低估了硬件/ISA/数据格式**必然决定**的开销（以架构对齐为目标仍存在未对齐项） | 修正 LLMCompass 建模与配置，**校准（抬高）Oracle 下界**，形成 `Calibrated Oracle` |
| **第二类：软件未充分优化** | `SW_OPTIMIZATION_GAP` | 实际 `llama.cpp` 算子实现与硬件最优执行路径/最优 Mapping（tiling、packing、RVV 向量化、双缓冲流水等）存在差异 | 优化软件 kernel / 布局 / 调度，**压低 Actual 周期**，逼近 `Calibrated Oracle` |
| **第三类：微架构瓶颈** | `UARCH_BOTTLENECK_GAP` | 在建模已对齐且软件已逼近最优 Mapping 后，XSAI 微架构内部部件限制了性能潜力（如端口/Bank 争用、FIFO 深度、防死锁串行、访存子系统有效带宽/延迟） | 通过 PMU / 仿真器 / RTL 计数器确认瓶颈部件，提出**微架构优化方案** |

**核心原则：软硬件协同迭代（SW ↔ HW Co-Design），边查证据、边校尺子、边做优化。**
模型未对齐（`MODEL_ALIGNMENT_GAP`）并非只能在事前一次性查清，而是天然分为 **Model-SW 对齐**（融合算子语义、ISA 指令能力、多步格式转换等）与 **Model-HW 对齐**（依据负载有效带宽和停顿事件校准端口争用、FIFO 背压等实现开销），分别融入软件与硬件迭代阶段随实测证据持续校准；同时硬件优化落地后需回到软件层重新释放潜力。

---

## 2. 软硬件协同闭环分析流程（DiffPerf Workflow）

```mermaid
flowchart TD
    S1["Step 1: 数据采集与运行时 DAG 对齐<br/>(Ingest Oracle + Actual + Runtime Graph)"]
    S2["Step 2: E2E 收益驱动的算子优先级排序<br/>(What-If Critical-Path & Kernel-Family Ranking)"]
    subgraph S3["Step 3: 单算子 SW ↔ HW 协同迭代循环"]
        SW["SW 阶段<br/>• 子阶段 Profile (Probe)<br/>• 软件优化 (sw_opt)<br/>• Model-SW 建模对齐 (model_sw_align)"]
        HWF["HW 快路径 (自动)<br/>• 核对并固定架构参数<br/>• 分解差距、核对工作量与边界<br/>• 排查模型与软件原因<br/>• 有针对性地验证硬件假设<br/>• Model-HW 建模对齐 (model_hw_align)<br/>• 利用模型进行优化收益评估"]
        HWS["HW 慢路径 (人工审批门控)<br/>• RTL 微架构修改 (hw_opt)<br/>• 重编镜像后切回 SW 释放新潜力"]
        SW -->|"SW 预算耗尽 / 连续无收益"| HWF
        HWF -->|"收益显著且审批通过"| HWS
        HWF -->|"仅校准 / 无需改 RTL"| SW
        HWS -->|"RTL 改动验证完成"| SW
    end
    EV["数据/计数器补采门控<br/>(ProbeRequest -> Pause & Resume)"]
    S4["Step 4: 归因账本沉淀与统一迭代记录<br/>(Ledger, Optimization Impact & Report)"]

    S1 --> S2
    S2 -->|"选取 Top-1 算子/算子族"| SW
    SW -.->|"缺少子阶段 Profile"| EV
    HWF -.->|"缺少 PMU / RTL 计数器"| EV
    EV -.->|"注入新数据续跑"| SW
    EV -.->|"注入新计数器续跑"| HWF
    SW -->|"每次验证通过后记录"| S4
    HWF -->|"每次校准后记录"| S4
    HWS -->|"每次验证通过后记录"| S4
    S3 -->|"目标收敛 / 双阶段无进展 /<br/>满固定轮数触发全局 Re-Rank"| S2
```

### Step 1：双项目标准契约导入与运行时 DAG 对齐（Ingest & Graph Alignment）

**核心原则**：将 **`LLMCompass`（Oracle Provider）** 与 **`XSAI / xsai-env`（Actual Provider）** 作为两个完全并列的外部可调用项目。`DiffPerf-Workflow` 不直接耦合两者内部源码，而是通过**标准化 JSON 契约**接收两侧导出的数据（已有对比 CSV 也可经薄适配器转为同一契约）：

* **双侧标准输入契约**：
  1. **`oracle_snapshot.json`（由 `LLMCompass` 侧导出）**：
     * 运行元数据（硬件配置 JSON 路径、`dram_bpc`、`residency`、git commit）；
     * 运行时算子依赖图（DAG 节点列表、`deps` 依赖边、`exec_stream`）；
     * 逐节点理论上限（`node_ideal_cycles_serial/pipelined`、`matrix_ideal_cycles`、`pre/post_convert_cycles`、`l2/l3/dram_moved_bytes`、`best_mapping`）。
  2. **`actual_snapshot.json`（由 `XSAI / xsai-env` 侧导出）**：
     * 运行元数据（平台 Palladium/FPGA、llama.cpp commit、启动参数与 AME 环境变量）；
     * 逐节点/逐类别实测周期（`actual_cycles`、`timing_boundary`）以及可选的初始子阶段 profile（如 `ame_tile_call`, `prepare_cache`, `pack_b`, `scale`）。
  3. **兼容适配器（`adapters.py`）**：提供从现有对比 CSV（如 `qwen3_0.6b_prefill_minimal_oracle_vs_actual.csv`）一键生成上述两份标准 JSON 的轻量转换脚本，支持零改造冷启动。
* **守恒与合法性校验**：
  * 实测节点集与模型图节点集严格 `1-to-1`（或通过显式类别映射表多对一）覆盖；
  * `sum(node_actual) == E2E_actual`（在容差内自洽）；
  * 明确计时边界（`GGML node` vs `AME macro`）与带宽口径，避免口径混用。

---

### Step 2：端到端收益驱动的算子优先级排序（E2E Impact Ranking）

**目标**：从几十个算子中找出**降低其周期数对端到端（E2E）运行提升最明显**的目标算子或算子族。

仅仅看 `Actual / Oracle` 倍数（可能选中占比 < 1% 的小算子）或仅看 `Actual` 占比（可能选中已接近硬件上限的算子）都不够准确，因此采用 **Headroom × E2E 关键路径敏感度** 的联合评估：

1. **单算子可压降空间（Headroom）**：
   $$\Delta C_i = \max(0,\ \text{Actual}_i - \text{Oracle}_i)$$
2. **串行 E2E 收益（Serial E2E Gain）**：
   * 绝对节省周期：$\Delta C_i$
   * 相对端到端缩减比例：$\text{Gain}_{\text{serial}}(i) = \frac{\Delta C_i}{T_{\text{E2E, actual}}}$
   * 理论端到端加速比：$\text{Speedup}_{\text{serial}}(i) = \frac{T_{\text{E2E, actual}}}{T_{\text{E2E, actual}} - \Delta C_i}$
3. **双流异步 DAG 关键路径敏感度（Async DAG What-If Sensitivity）**：
   * 在真实的 2-stream（`matrix` + `vector`）依赖图上执行反事实（What-If）调度模拟：
     将算子 $i$ 的耗时从 $\text{Actual}_i$ 降为 $\text{Oracle}_i$（同时可选测试降幅 50% 的边际斜率），重新计算带共享总线（L2/L3/DRAM）仲裁的整图 `Makespan`：
     $$\Delta T_{\text{E2E}}^{\text{async}}(i) = \text{Makespan}(\mathbf{C}_{\text{actual}}) - \text{Makespan}(\mathbf{C}_{\text{actual}}[i \leftarrow \text{Oracle}_i])$$
   * **价值**：自动过滤掉处于非关键路径（被另一执行流完全掩盖）的伪热点，精准锁定真正决定端到端耗时上限的关键算子。
4. **共享 Kernel 族聚合排序（Kernel-Family Aggregation）**：
   * 将共享同一软件实现/硬件路径的算子归族（例如：`q8_linear_family` = 7 个 Q8 线性层；`attn_bf16_family` = `kq + kqv`；`rmsnorm_family` = 4× `RMS_NORM`；`norm_scale_family` = 4× `MUL`）。
   * 工程上优化一个 kernel 会同时收益全族节点，因此同时给出 **Node-Level Top-K** 和 **Kernel-Family-Level Top-K** 两个视图，由用户或策略选择本轮主攻目标。

---

### Step 3：单算子软硬件协同循环归因与优化（SW ↔ HW Co-Design Loop）

对 Step 2 选出的目标算子/算子族，采用 **`SW 阶段 ↔ HW 阶段`** 交替协同循环的方式，在账本中持续维护守恒的归因分解：
$$\text{Total\_Gap} = \Delta C_{\text{model}} + \Delta C_{\text{sw}} + \Delta C_{\text{uarch}} + \Delta C_{\text{residual}}$$
（账本仍向下兼容 `stage A/B/C` 结构化记录接口，用于沉淀每次软件/硬件/建模审计证据。）

#### 3.1 SW 阶段（Software Optimization & Model-SW Alignment）
* **目标**：在软件层面把实测周期压近理论上限，同时修正软件侧的建模偏差。
* **核心动作与检查清单**：
  1. **子阶段 Profile 门控（`probe_sw`）**：若仅有 GGML 节点总周期，无法拆分 `quant` / `pack` / `tile_call` / `softmax` / `scale` / `store` 占比，先发 `ProbeRequest` 补采（如开启 `GGML_AME_PROFILE=1` / `GGML_AME_FLASH_ATTN_PROFILE=1`）。
  2. **软件优化（`sw_opt`）**：核查加速路径与开关（`WHOLE_K`、`MSCT`、输出双缓冲流水）、tiling/复用与 `best_mapping` 对齐度、冗余 `pack`/量化、标量回退与跨步访存（`vlse`）。每次只改一项，经功能正确性校验与实测验证后，**有收益独立 commit，失败或无收益自动回滚**。
  3. **Model-SW 建模对齐（`model_sw_align`）**：当发现 LLMCompass 忽略了 ISA/格式必然开销（如无原生 `vfexp2`、无 `Zvfbfmin` 导致的多步 `q8_0→bf16`/`f32→bf16`、`fp32→i16→i8` 二次窄化、融合因果 FlashAttention 与稠密非融合差异、L1D↔L2 `fence` 流量）时，直接校准 LLMCompass 并以 `--oracle` 原地迭代更新 `Calibrated Oracle`。

#### 3.2 HW 阶段（Two-Step Hardware Co-Design：快路径 + 慢路径）

> **边界约束（详见 [`HW_EVIDENCE.md`](HW_EVIDENCE.md)）**：
> - **架构参数固定**：核数、PE 规模、缓存容量、Bank 数、位宽与标称带宽以目标镜像构建记录为准，排除容量探测、峰值微基准、架构扫参与资源扩容；若 Oracle 配置有误，先用 `model_hw_align` 校准（不计入实测收益）。
> - **负载有效带宽**：允许采集目标负载下 L3 CHI / DRAM 有效带宽（同窗口同方向同域 `bytes / cycles`），须结合需求、队列与停顿综合归因，禁止用实测吞吐覆盖 Oracle 峰值带宽。

当 SW 阶段达到单阶段预算或连续无收益后，切入 HW 阶段；针对软件（小时级）与 RTL（天/周级）迭代成本的不对称性，拆分为两步：
* **快路径（`HW/fast`，可自动执行）**：
  1. **架构核对 & 差距对账**：先固定架构配置，再运行 `audit-context --stage HW` 核查 `gap_review`（`Actual - Serial Oracle` 有符号差额，不摊派 family 计数器、不叠加嵌套项）。
  2. **排异 & 可证伪假设**：在 `boundary_alignment` / `model_sw_review` / `unexplained` 中排查模型省略、软件映射与观测扰动；仅对明确异常提出单个可证伪假设，否则留空 `hypotheses` 并只申请边界探针。
  3. **双侧动态验证（`hw-evidence`）**：按 [`HW_EVIDENCE.md`](HW_EVIDENCE.md) 采集配对的 RTL 与模型互斥窗口，量化四层联合事件（`demand >= blocked >= actionable >= exposed`）得到 `opportunity_ceiling`，绑定 `evidence_id`。缺数据标记 `BLOCKED_ON_DATA`，未经验证不写入 `findings` 或 `delta_uarch_cycles`。
  4. **校准与反事实评估**：用 `model_hw_align` 校准已验证的实现开销，在固定资源约束下以实测 E2E 为基线执行 `hw_whatif`（预测净节省须为正且 `<= opportunity_ceiling`），达到 `REVIEWABLE` 与阈值后进入审批。
* **慢路径（`HW/slow`，默认人工审批门控）**：
  * 仅当快路径产出有效的 `REVIEWABLE` 证据且经人工审批（`diffperf loop next-phase --approve-hw`）后，才执行 `hw_opt` 修改 RTL 并重编镜像；复测记录预测误差后**切回 SW 阶段**，在软件侧重新释放新硬件潜力。

#### 3.3 两级退出条件与固定轮数全局重排
1. **阶段切换条件（`SW ↔ HW`）**：单阶段试次达 `--phase-max-trials`、时长达 `--phase-max-hours`，**或**连续无收益次数达 `--max-no-gain-streak`（如 2 次）。
2. **算子退出条件（离开当前算子）**：满足任一即退出——① 目标算子相对校准 Oracle 差距 `< --gap-pct`；② 完整一轮 `SW + HW` 均无有效进展（双阶段零进展，防止乒乓死循环）；③ 每完成 `--rerank-every-rounds`（默认 2 轮）完整 `SW + HW` 协同循环后，执行一次全局 Step 2 排名检查，若出现新的全局 Top-1 瓶颈则切换目标。
3. **全局停机条件**：达到总时间上限（如 `--max-hours 24`）、端到端相对 Oracle 差距 `< --gap-pct`（如 `10%`）或达到最大总试次 `--max-trials`。

---

### Step 4：归因账本沉淀与统一迭代闭环（Unified Iterative Layout）

* 所有 `runs/<run_id>/` 统一采用**零冗余的迭代目录结构**：
  * 根目录仅保留跨迭代共享状态：`case_meta.json`、`ledger.json`、`report.md`、`probes/`；
  * 单轮快照（`raw/`、`oracle_snapshot.json`、`actual_snapshot.json`、`snapshot.json`、`ranking.json`、`stage_*.json`、`diff_from_prev.json`、`iter_report.md`）全部隔离存放于 `iterations/iter_NNN_<tag>/` 内，不在根目录重复拷贝。
* **按 Prompt 自由指定新开 Run 或追加 Iteration**：
  * **新开 Run**：指定新的 `--run-id <new_id>`，从 `iter_001_baseline` 起步；
  * **在指定 Run 上追加 Iteration（`diffperf iterate --run-id <id>`）**：
    1. `--kind probe`（插桩补采重跑）：自动解析新日志并核销 `--fulfill <probe_id>`，继承已有模型对齐结论直接续跑当前阶段；
    2. `--kind model_cal`（Model-SW / Model-HW 建模校准重跑）：仅更新 `--oracle`，复用实测快照并校验新 Oracle 收敛度；
    3. `--kind sw_opt / uarch_opt`（优化重跑）：通过 `--applied` 与 `--focus-target` 记录本轮具体落地了上一轮的哪些建议；`report.md` 会**先以表格报告 `0.1 Optimization Impact`（优化前后 E2E、目标算子及剩余算子的周期/加速比对比）**，再展开新一轮 S1–S4 数据与建议；同时继承未变更的模型对齐结论，仅重置受影响目标的优化阶段状态。
  * **历史合并（`diffperf merge-iter`）**：可将两个已有 Run 合并为同一迭代目录。

### Step 5：执行器解耦的自动化编排（`diffperf loop` + `executors/`）

上述 Step 3 协同循环通过**“通用循环引擎 + 可插拔场景执行器”**落地实现，彻底隔离流程逻辑与具体硬件命令：

* **通用循环引擎（`diffperf/opt_loop.py` + `diffperf loop {init,preflight,status,step,next-phase,switch-target}`）**：
  * 持久化管理 `loop_state.json`（当前 `active_target`、`phase`、`hw_subphase`、`completed_rounds`、两级退出/重排状态与全部试次历史）；
  * `sw_opt` / `hw_opt` 严格按 `功能正确性校验 → 性能评估 → 隔离试算 → 有收益独立 git commit 并推进迭代 / 失败或无收益自动 git reset --hard 回滚` 原子执行；`model_sw_align` / `model_hw_align` 通过 `--oracle` 原地校准。
* **场景执行器插件（`executors/xsai_pldm_z1.py` + `executors/xsai_pldm_z1.json`）**：
  * 仅实现 `BaseExecutor` 三个标准方法（`preflight / build_and_verify / measure`），封装当前 XSAI 4 步命令（编译 `llama.cpp` → `build-and-upload-workload-pldm.sh` → `make run-nemu` → `z1host` 空闲检测与 `make pldm-run`）。切换其他硬件/仿真器只需替换执行器文件，无需改动核心流程。

---

## 3. 工具化与可调用 Agent 的代码架构设计

为使该流程**可复用、可迭代、且能被 Agent 稳定调用**，采用 **“双并列外部项目（LLMCompass / XSAI） + 标准化 JSON 契约与按需插桩（ProbeRequest） + DiffPerf 三层中枢（确定性引擎 + 状态机账本 + Agent 编排）”** 的架构：

```mermaid
flowchart LR
    subgraph Providers["并列可调用外部项目 (Providers)"]
        LC["LLMCompass<br/>(Oracle Provider)<br/>建模 / Mapping 搜索 / 按需插桩导出"]
        XS["XSAI / xsai-env<br/>(Actual Provider)<br/>llama.cpp 埋点 / PMU / RTL 计数器导出"]
    end

    subgraph DP["DiffPerf-Workflow (分析中枢)"]
        C["标准 JSON 契约<br/>oracle_snapshot.json<br/>actual_snapshot.json<br/>probe_result.json"]
        ENG["确定性引擎 (diffperf/)<br/>Ingest / DAG What-If Ranker / Ledger / OptLoop"]
        EXE["可插拔执行器 (executors/)<br/>preflight / build_and_verify / measure"]
        AGT["Agent 编排层<br/>SKILL.md + run_workflow (SW ↔ HW Co-Design)"]
        PR["ProbeRequest<br/>(按需插桩/补采需求单)"]
    end

    LC -->|"运行并导出 JSON"| C
    XS -->|"运行并导出 JSON"| C
    C --> ENG --> AGT
    ENG <--> EXE
    AGT -->|"信息不足时生成插桩单"| PR
    PR -.->|"修改代码插桩 / 校准重跑"| LC
    PR -.->|"软件埋点 / 硬件计数器采样"| XS
```

```text
DiffPerf-Workflow/
├── DESIGN.md                      # 本设计文档
├── SKILL.md                       # Agent Skill 规范：指导任意对话中的 Agent 按标准流程调用 DiffPerf
├── diffperf/                      # 确定性核心 Python 包（零第三方依赖）
│   ├── __init__.py
│   ├── schema.py                  # 数据契约：OracleSnapshot, ActualSnapshot, ProbeRequest, ProbeResult
│   ├── adapters.py                # 适配器：解析 XSAI 日志与对比 CSV 为标准 JSON 契约
│   ├── ingest.py                  # Step 1: 合并并校验双侧 JSON 契约与 DAG，生成统一 snapshot.json
│   ├── ranker.py                  # Step 2: 串行 & 2-stream DAG What-If 模拟、Node/Family 优先级排序
│   ├── audit_guides.py            # Step 3: SW/HW 协同阶段 Checklist、插桩模板与 Agent Schema 定义
│   ├── ledger.py                  # Step 4: 归因账本读写、统一迭代管理、跨轮 Diff、精简报告生成
│   ├── opt_loop.py                # Step 5: 执行器解耦的 SW ↔ HW 协同优化循环与两级退出控制
│   └── cli.py                     # 统一 CLI：`python3 -m diffperf <subcommand>`
├── executors/                     # 可插拔场景执行器（与核心流程解耦）
│   ├── xsai_pldm_z1.py            # XSAI llama.cpp -> NEMU 正确性校验 -> Palladium Z1 性能评估
│   └── xsai_pldm_z1.json          # 场景配置
├── workflows/                     # Antigravity `run_workflow` 多 Agent 编排脚本
│   ├── diffperf_analyze.py        # 自动化协同审计流水线（SW Phase / HW Phase）
│   └── workflow.json              # 工作流输入参数 Schema
└── runs/                          # 统一迭代目录（根目录仅存跨轮共享状态，零冗余）
    └── <run_id>/
        ├── case_meta.json         # 当前迭代指针与演进时间线
        ├── ledger.json            # 跨迭代归因账本
        ├── loop_state.json        # SW ↔ HW 协同循环状态与试次历史
        ├── probes/                # 跨迭代 ProbeRequest / ProbeResult
        ├── report.md              # 简洁可追溯总报告（含 0.1 Optimization Impact）
        └── iterations/
            └── iter_NNN_<tag>/    # 单轮专属快照（raw/, oracle/actual/snapshot/ranking.json, diff_from_prev.json, iter_report.md）
```

### 3.1 为什么采用“确定性引擎 + 可插拔执行器 + Agent 编排”三层形态？

1. **确定性计算全部固化为 Python 代码（`diffperf/`）**：
   * 日志/CSV 解析、节点守恒校验、2-stream DAG What-If 关键路径调度、归因账本加减核算、跨轮次 Diff 及两级退出/重排判定，全部由纯 Python 确定性完成，**杜绝 LLM 算错数或漏节点**。
2. **场景执行命令完全解耦至插件（`executors/`）**：
   * 不同芯片/仿真器/编译链只需实现 `BaseExecutor` 三个方法（`preflight`、`build_and_verify`、`measure`），核心循环引擎无需感知具体硬件命令。
3. **语义推理与跨仓审计/改码交给 Agent（`SKILL.md` + `workflows/diffperf_analyze.py`）**：
   * **SW Co-Design Agent** 负责软件侧剖析、代码优化（`sw_opt`）与 Model-SW 校准（`model_sw_align`）；
   * **HW Co-Design Agent** 负责快路径 PMU/RTL 计数器解读、Model-HW 校准（`model_hw_align`）与 What-If 评估，经审批后进入慢路径 RTL 优化（`hw_opt`）。
   * 缺少子阶段 profile 或硬件计数器时，通过 `ProbeRequest` / `attach-probe` 暂停并支持断点续跑。

### 3.2 核心 CLI 接口

```bash
# Step 1: 解析 XSAI 日志（或对比 CSV）并对齐双侧契约与运行时 DAG
python3 -m diffperf adapt-xsai-log --log <xsai.log> --run-id <run_id>
python3 -m diffperf ingest --run-id <run_id>

# Step 2: 串行 + 2-stream DAG What-If 排序
python3 -m diffperf rank --run-id <run_id> --top 10

# Step 3: 导出 SW/HW 协同上下文、按需发 Probe、记录结构化审计结论
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage SW
python3 -m diffperf request-probe --run-id <run_id> --target <target_id> --stage SW --provider XSAI --spec probe_spec.json
python3 -m diffperf attach-probe --run-id <run_id> --probe-id <probe_id> --result res_probe.json
python3 -m diffperf record --run-id <run_id> --target <target_id> --stage B --result result.json

# Step 4: 原地追加迭代（自动输出 0.1 Optimization Impact）、生成报告或跨 run 对比
python3 -m diffperf iterate --run-id <run_id> --log <new.log> --kind sw_opt --tag <tag> --applied "<建议>" --focus-target <target>
python3 -m diffperf report --run-id <run_id>
python3 -m diffperf diff --base <run_v1> --curr <run_v2>

# Step 5: 执行器解耦的 SW ↔ HW 自动协同优化循环
python3 -m diffperf loop init --run-id <run_id> --executor executors/xsai_pldm_z1.py:XsaiPldmZ1Executor --config executors/xsai_pldm_z1.json --source-repo ../xsai-env/software/llama.cpp
python3 -m diffperf loop preflight --run-id <run_id>
python3 -m diffperf loop status --run-id <run_id>
python3 -m diffperf loop step --run-id <run_id> --action-type sw_opt --summary "<改动摘要>"
python3 -m diffperf loop next-phase --run-id <run_id> [--approve-hw] --note "<切换说明>"
python3 -m diffperf loop switch-target --run-id <run_id>
```

### 3.3 Agent 复用方式（双入口）

1. **交互式单对话复用（Skill 入口）**：
   * 通过 `DiffPerf-Workflow/SKILL.md`（可软链至 `~/.agents/skills/diffperf`），Agent 自动按 `Step 1-2 -> Step 3 (SW ↔ HW 协同循环) -> Step 4` 推进，并严格遵守 XSAI AME 硬件约束。
2. **批处理/自动化流水线（`run_workflow` 入口）**：
   * 通过 `run_workflow(ScriptPath=".../DiffPerf-Workflow/workflows/diffperf_analyze.py", Args={"run_id": "...", "phase": "SW"})`，调度 schema 约束的 SW/HW Co-Design Auditor Agent 完成分析并落盘。

---

## 4. 演进里程碑

1. **Phase 1（确定性核心引擎）**：完成 `schema.py`、`adapters.py`、`ingest.py`、`ranker.py`、`ledger.py` 与统一零冗余迭代目录结构，实现 S1–S4 闭环与 `0.1 Optimization Impact` 精简报告。
2. **Phase 2（执行器解耦与 SW ↔ HW 协同循环）**：完成 `opt_loop.py`、`executors/xsai_pldm_z1.py`、两级退出/固定轮数重排机制、双路径 HW 阶段与审批门控，并通过单测与 Palladium Z1 连通性校验。
3. **Phase 3（长时闭环实战）**：基于 `qwen3_0.6b_pp128_261203_campaign` 持续推进 SW ↔ HW 协同优化，逐步逼近 `<10%` 端到端收敛目标。
