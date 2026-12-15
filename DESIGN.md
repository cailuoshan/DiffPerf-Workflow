# DiffPerf Workflow：LLMCompass 上限与 XSAI 实测性能差距归因分析流程与工具设计

## 1. 背景与核心问题

在面向 XSAI（RISC-V + RVV + CUTE/AME 矩阵扩展）评估 `llama.cpp`（如 `Qwen3-0.6B` Prefill/Decode）性能时，我们将 **LLMCompass 架构级理论上限（Oracle）** 与 **XSAI 实测运行周期（Actual）** 进行逐节点对比，得到每个算子以及端到端的性能差距（`Gap = Actual - Oracle`）。

这一性能差距并非单一原因造成，最终必然归属于**三类本质不同、优化责任主体不同**的来源：

| 归因类别 | 英文标识 | 本质含义 | 优化动作与对上下界的影响 |
| :--- | :--- | :--- | :--- |
| **第一类：建模未对齐** | `MODEL_ALIGNMENT_GAP` | LLMCompass 忽略或低估了硬件/ISA/数据格式**必然决定**的开销（以架构对齐为目标仍存在未对齐项） | 修正 LLMCompass 建模与配置，**校准（抬高）Oracle 下界**，形成 `Calibrated Oracle` |
| **第二类：软件未充分优化** | `SW_OPTIMIZATION_GAP` | 实际 `llama.cpp` 算子实现与硬件最优执行路径/最优 Mapping（tiling、packing、RVV 向量化、双缓冲流水等）存在差异 | 优化软件 kernel / 布局 / 调度，**压低 Actual 周期**，逼近 `Calibrated Oracle` |
| **第三类：微架构瓶颈** | `UARCH_BOTTLENECK_GAP` | 在建模已对齐且软件已逼近最优 Mapping 后，XSAI 微架构内部部件限制了性能潜力（如端口/Bank 争用、FIFO 深度、防死锁串行、访存子系统有效带宽/延迟） | 通过 PMU / 仿真器 / RTL 计数器确认瓶颈部件，提出**微架构优化方案** |

**核心原则：先校尺子（Model），再优软件（SW），最后查微架构（uArch）。**
如果跳过第一类直接优化软件或微架构，容易被失真的理论下界误导；如果跳过第二类直接归咎于微架构，容易把低效软件实现误判为硬件瓶颈。

---

## 2. 四步闭环分析流程（DiffPerf Workflow）

```mermaid
flowchart TD
    S1["Step 1: 数据采集与运行时 DAG 对齐<br/>(Ingest Oracle + Actual + Runtime Graph)"]
    S2["Step 2: E2E 收益驱动的算子优先级排序<br/>(What-If Critical-Path & Kernel-Family Ranking)"]
    S3A["Step 3A: 建模对齐审计<br/>(LLMCompass Model Alignment Audit)"]
    S3B["Step 3B: 软件与 Mapping 审计<br/>(llama.cpp Kernel & Mapping Audit)"]
    S3C["Step 3C: 微架构瓶颈审计<br/>(XSAI Microarchitecture Bottleneck Audit)"]
    EV["数据/计数器补采门控<br/>(Evidence Request -> Pause & Resume)"]
    S4["Step 4: 归因账本沉淀与多轮迭代 Diff<br/>(Attribution Ledger & Next Iteration)"]

    S1 --> S2
    S2 -->|"选取 Top-1 算子/算子族"| S3A
    S3A -->|"Oracle 需要校准"| S4
    S3A -->|"校准 Oracle 后仍有显著 Gap"| S3B
    S3A -.->|"Gap 已收敛"| S1
    S3B -->|"软件存在优化空间"| S4
    S3B -->|"软件已优/剥离后仍有显著 Gap"| S3C
    S3B -.->|"缺少子阶段 Profile"| EV
    S3C -.->|"缺少 PMU / RTL 计数器"| EV
    EV -.->|"注入新数据续跑"| S3B
    EV -.->|"注入新计数器续跑"| S3C
    S3C --> |"硬件部件存在瓶颈和优化空间"| S4
    S3C --> |"硬件优化后 Gap 已收敛"| S1
    S4 -->|"修复建模/优化软硬件后重新采样"| S1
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

### Step 3：单算子三阶段瀑布式归因漏斗（3-Stage Waterfall Attribution）

对 Step 2 选出的目标算子/算子族，严格按 **3A → 3B → 3C** 顺序逐层剥离 Gap，形成守恒的瀑布分解：
$$\text{Total\_Gap} = \Delta C_{\text{model}} + \Delta C_{\text{sw}} + \Delta C_{\text{uarch}} + \Delta C_{\text{residual}}$$

#### Stage 3A：LLMCompass 建模对齐检查（Model Alignment Audit）
* **输入**：目标算子在 LLMCompass 中的建模代码（`software_model/*.py`）、硬件配置 JSON、以及 XSAI 硬件/ISA 规格。
* **标准检查清单（Checklist）**：
  1. **硬件参数与带宽口径**：PE 阵列、MatrixReg、L1D/L2/L3 容量与带宽、实测平台（Palladium/FPGA/ASIC）对应的 `dram_bpc` 是否对齐。
  2. **数据格式与硬件指令能力**：是否假设了硬件不具备的能力（如 CUTE 无硬件 per-block Q8 累加、RVV 无原生 `vfexp2`、权重是否需要解包、RoPE `sin/cos` 查表或计算是否漏计）。
  3. **架构级必然访存与同步开销**：量化两趟扫描与多级窄化转换、L1D↔L2 `fence` 一致性流量、`MSC` 防死锁导致的部分串行、L2 共享端口仲裁、Write-Allocate RFO 流量、Scatter 写（如 `SET_ROWS`）的 cache-line 写放大。
* **输出与门控**：
  * 产出建模偏差清单与每项的理论周期增量 $\Delta C_{\text{model}}$，计算 `Calibrated_Oracle = Oracle + ΔC_model`。
  * 若 `Actual / Calibrated_Oracle <= threshold`（如 `1.2x`），归因结案；否则携 `Calibrated_Oracle` 进入 **Stage 3B**。

#### Stage 3B：软件算子与最优 Mapping 差距检查（Software & Mapping Audit）
* **输入**：`Calibrated_Oracle`、LLMCompass 搜索出的 `best_mapping`、`xsai-env/software/llama.cpp` 对应算子源码、以及实测子阶段 profile。
* **标准检查清单（Checklist）**：
  1. **执行路径与开关核查**：是否走到预期加速单元与优化路径（例如 `GGML_AME_PACKED_Q8`、`GGML_AME_WHOLE_K_Q8`、`GGML_AME_WHOLE_K_BF16`、`MSCT`、输出双缓冲流水是否开启）。
  2. **Mapping 与数据搬运对比**：实际 tile 尺寸、循环顺序、L2/L3 复用策略是否匹配 `best_mapping`；是否存在重复 `pack_a`/`pack_b`、重复量化、循环内 `malloc`/`memset`、非连续跨步访存（`vlse`）。
  3. **指令与向量化质量**：核心循环是否充分 RVV 向量化、是否存在标量回退或低效库函数（如标量 `expf`/`sinf`）。
  4. **证据门控（Evidence Gate）**：若现有实测日志仅有 GGML 节点总周期，无法拆分 `quant` / `pack` / `tile_call` / `scale` / `store` 占比，则**暂停并输出结构化 `EvidenceRequest`**（给出精确的环境变量或 `rdcycle` 埋点方案），待补采数据注入后自动续跑。
* **输出与门控**：
  * 拆分出软件可优化空间 $\Delta C_{\text{sw}}$，生成具体的 `llama.cpp` 优化建议（按收益排序）。
  * 当软件已优化到位，或通过子阶段剖面直接剥离软件开销（例如直接比较 `ame_tile_call` vs `MatrixIdeal`）后仍有显著残余 Gap，进入 **Stage 3C**。

#### Stage 3C：XSAI 微架构瓶颈定位（Microarchitecture Bottleneck Audit）
* **输入**：剥离建模与软件因素后的残余 Gap $\Delta C_{\text{uarch}}$、微架构参数、RTL/仿真器性能计数器与事件日志。
* **标准排查维度**：
  1. **计算阵列与向量引擎**：MatrixTE 实际发射利用率、PE 流水气泡、VPU 发射宽度与功能部件结构冒险。
  2. **片上存储与互连**：L1D miss/bank 冲突、L2 端口/Bank 争用（VPU 与 CUTE 并发访存）、L3 CHI 有效带宽与访问延迟。
  3. **控制与同步机制**：CUTE 宏指令 FIFO 深度阻塞、`mrelease/macquire` 同步延迟、`MSC` 与向量访存防死锁机制带来的流水停顿。
  4. **片外内存子系统**：DRAM 控制器有效带宽、row-buffer 命中率、预取效率。
* **证据门控（Evidence Gate）**：当缺少底层微架构证据时，自动输出需要从 Palladium / Verilator / RTL 采集的具体 **PMU 事件 / 硬件计数器列表** 与假设验证表（“若计数器 X > 阈值 Y，则证实瓶颈 Z”）。
* **输出**：定位瓶颈部件、量化其贡献 $\Delta C_{\text{uarch}}$，输出微架构改进提案。

---

### Step 4：归因账本沉淀与统一迭代闭环（Unified Iterative Layout）

* 所有 `runs/<run_id>/` 统一采用**零冗余的迭代目录结构**：
  * 根目录仅保留跨迭代共享状态：`case_meta.json`、`ledger.json`、`report.md`、`probes/`；
  * 单轮快照（`raw/`、`oracle_snapshot.json`、`actual_snapshot.json`、`snapshot.json`、`ranking.json`、`stage_*.json`、`diff_from_prev.json`、`iter_report.md`）全部隔离存放于 `iterations/iter_NNN_<tag>/` 内，不在根目录重复拷贝。
* **按 Prompt 自由指定新开 Run 或追加 Iteration**：
  * **新开 Run**：指定新的 `--run-id <new_id>`，从 `iter_001_baseline` 起步；
  * **在指定 Run 上追加 Iteration（`diffperf iterate --run-id <id>`）**：
    1. `--kind probe`（插桩补采重跑）：自动解析新日志并核销 `--fulfill <probe_id>`，继承 S3A 结论直接续跑 S3B/S3C；
    2. `--kind model_cal`（S3A 建模校准重跑）：仅更新 `--oracle`，复用实测快照并校验新 Oracle 收敛度；
    3. `--kind sw_opt / uarch_opt`（优化重跑）：通过 `--applied` 与 `--focus-target` 记录本轮具体落地了上一轮的哪些建议；`report.md` 会**先以表格报告 `0.1 Optimization Impact`（优化前后 E2E、目标算子及剩余算子的周期/加速比对比）**，再展开新一轮 S1–S4 数据与建议；同时继承未变更的 S3A 结论，仅重置受影响目标的 S3B/S3C，自动重排 Step 2 捕捉热点迁移。
  * **历史合并（`diffperf merge-iter`）**：可将两个已有 Run 合并为同一迭代目录。

### Step 5：执行器解耦的 S3B 自动软件优化闭环（`diffperf loop`）

为使 Agent 能够围绕 S3B 建议持续自动迭代，同时避免流程与具体构建/硬件命令强耦合，采用**“通用循环引擎 + 可插拔场景执行器”**两层解耦设计：

* **通用循环引擎（`diffperf/opt_loop.py` + `diffperf loop {init,preflight,status,step}`）**：
  * 完全不感知具体硬件或构建脚本，仅依赖 3 个标准接口（`BaseExecutor.preflight / build_and_verify / measure`）；
  * 支持从已有迭代目录（如 `qwen3_0.6b_pp128_261203_campaign`）或全新 run 启动；
  * 每实现一项 S3B 建议，按 **`功能正确性校验 → 性能评估 → 隔离沙箱试算 → 有收益则独立 git commit 并推进 run 迭代 / 失败或无收益则自动 git reset --hard 回滚`** 原子执行；
  * 统一停机约束：达到时间上限（如 `--max-hours 24`）、端到端与 Oracle 差距小于阈值（如 `--gap-pct 10`）、S3B 优化空间收敛（`STOP_CONVERGED_S3B`）或达到最大试次。
* **场景执行器插件（`executors/xsai_pldm_z1.py` + `executors/xsai_pldm_z1.json`）**：
  * 封装当前 XSAI 场景的 4 步实操：`make -C firmware/riscv-rootfs/apps/llama.cpp riscv` → `./scripts/build-and-upload-workload-pldm.sh` → `make run-nemu` 正确性校验 → 通过 `z1host` 等待空闲板卡并执行 `make pldm-run` 采集日志与释放校验。切换其他硬件/仿真器只需替换执行器文件，无需改动核心流程。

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
        ENG["确定性引擎 (diffperf/)<br/>Ingest / DAG What-If Ranker / Ledger"]
        AGT["Agent 编排层<br/>SKILL.md + run_workflow (3A -> 3B -> 3C)"]
        PR["ProbeRequest<br/>(按需插桩/补采需求单)"]
    end

    LC -->|"运行并导出 JSON"| C
    XS -->|"运行并导出 JSON"| C
    C --> ENG --> AGT
    AGT -->|"信息不足时生成插桩单"| PR
    PR -.->|"修改代码插桩 / 校准重跑"| LC
    PR -.->|"软件埋点 / 硬件计数器采样"| XS
```

```text
DiffPerf-Workflow/
├── DESIGN.md                      # 本设计文档
├── SKILL.md                       # Agent Skill 规范：指导任意对话中的 Agent 按标准流程调用 DiffPerf
├── diffperf/                      # 确定性核心 Python 包（可独立作为 CLI / Python 库使用）
│   ├── __init__.py
│   ├── schema.py                  # 数据契约：OracleSnapshot, ActualSnapshot, ProbeRequest, ProbeResult, Ledger
│   ├── adapters.py                # 轻量适配器：将现有 CSV/log 转为标准 oracle/actual snapshot JSON
│   ├── ingest.py                  # Step 1: 合并并校验双侧 JSON 契约与 DAG，生成统一 snapshot.json
│   ├── ranker.py                  # Step 2: 串行 & 2-stream DAG What-If 模拟、Node/Family 优先级排序
│   ├── ledger.py                  # Step 4: 瀑布归因账本读写、状态机流转、跨 run Diff、Markdown 报告生成
│   ├── audit_guides.py            # Step 3A/3B/3C 结构化 Checklist、插桩需求模板与 Agent Schema 定义
│   └── cli.py                     # 统一 CLI：`python -m diffperf <subcommand>`
├── workflows/                     # Antigravity `run_workflow` 多 Agent 编排脚本
│   ├── diffperf_analyze.py        # 自动化流水线：调用 CLI 算排名 -> 按状态机逐层调度 3A/3B/3C Agent -> 落盘
│   └── workflow.json              # 工作流输入参数 Schema（run_id, target_op, auto_stop_stage 等）
└── runs/                          # 每次分析迭代的持久化产物（支持断点续跑与版本对比）
    └── <run_id>/
        ├── oracle_snapshot.json   # LLMCompass 侧导出的标准输入
        ├── actual_snapshot.json   # XSAI 侧导出的标准输入
        ├── snapshot.json          # Step 1 对齐校验后的合并快照 + DAG
        ├── ranking.json           # Step 2 E2E 敏感度排名
        ├── ledger.json            # Step 3 归因账本（记录每个算子的 3A/3B/3C 结论与状态）
        ├── probes/                # 按需插桩记录：req_<id>.json（需求单）与 res_<id>.json（回传结果）
        └── report.md              # 自动生成的阶段性/最终归因报告
```

### 3.1 为什么采用“确定性代码 + Agent 编排”混合形态？

1. **确定性计算全部固化为 Python 代码（`diffperf/`）**：
   * 日志/CSV 解析、节点守恒校验、2-stream DAG What-If 关键路径调度、瀑布账本加减核算、跨轮次 Diff 等数值与图算法，全部由纯 Python 确定性完成，**杜绝 LLM 算错数或漏节点**，且易于编写单元测试。
2. **语义推理与跨仓代码审计交给 Agent（`SKILL.md` + `workflows/diffperf_analyze.py`）**：
   * Stage 3A（读 `LLMCompass` 与硬件规格）、Stage 3B（读 `llama.cpp` kernel 源码与 profile）、Stage 3C（解读 PMU/RTL 计数器并定位微架构瓶颈）需要跨代码库理解与推理，通过 `run_workflow` 分别调度三个角色清晰的 Agent：
     * `Model Alignment Auditor`（输出严格符合 `StageAResult` JSON Schema）
     * `SW Mapping Auditor`（输出严格符合 `StageBResult` JSON Schema）
     * `uArch Bottleneck Auditor`（输出严格符合 `StageCResult` JSON Schema）
3. **支持异步补采数据的“断点续跑”状态机**：
   * 实际性能分析中，经常需要在 Stage 3B/3C 暂停去 Palladium/FPGA 补采 profile 或硬件计数器。每个目标算子在 `ledger.json` 中维护显式状态：
     `PENDING` → `STAGE_A_DONE` → `STAGE_B_BLOCKED_ON_DATA` / `STAGE_B_DONE` → `STAGE_C_BLOCKED_ON_DATA` / `STAGE_C_DONE` → `CLOSED`
   * 一旦新数据到位，通过 `diffperf attach-evidence --run <id> --op <name> --file <log>` 注入后，即可从阻塞阶段直接恢复，无需从头再来。

### 3.2 核心 CLI 接口规划

```bash
# Step 1a (冷启动适配): 将已有对比 CSV 转换为标准双侧契约 (oracle_snapshot.json + actual_snapshot.json)
python -m diffperf adapt-csv \
  --compare-csv ../qwen3_0.6b_prefill_minimal_oracle_vs_actual.csv \
  --run-id qwen3_0.6b_pp128_v1

# Step 1b (标准入口): 导入并校验双侧标准契约 JSON，构建对齐快照与 DAG
python -m diffperf ingest \
  --oracle runs/qwen3_0.6b_pp128_v1/oracle_snapshot.json \
  --actual runs/qwen3_0.6b_pp128_v1/actual_snapshot.json \
  --run-id qwen3_0.6b_pp128_v1

# Step 2: 运行串行 + 2-stream DAG What-If 排序，输出 Top-K 算子与算子族
python -m diffperf rank --run-id qwen3_0.6b_pp128_v1 --top 10

# Step 3 (辅助/Agent 调用): 导出某算子当前阶段的上下文包与 Checklist
python -m diffperf audit-context --run-id qwen3_0.6b_pp128_v1 --target q8_linear_family --stage A

# Step 3 (按需插桩请求): 生成标准 ProbeRequest，交由 LLMCompass 或 XSAI 插桩运行
python -m diffperf request-probe --run-id qwen3_0.6b_pp128_v1 --target q8_linear_family --provider xsai --spec probe_spec.json

# Step 3 (回传插桩结果): 注入外部项目插桩运行后导出的 probe_result.json，解除 BLOCKED_ON_DATA 状态
python -m diffperf attach-probe --run-id qwen3_0.6b_pp128_v1 --probe-id probe_001 --result res_probe_001.json

# Step 3 (记录结论): 将 Agent 或人工审计的结构化结果写入账本，推进状态机
python -m diffperf record --run-id qwen3_0.6b_pp128_v1 --target q8_linear_family --stage A --result result_a.json

# Step 4: 生成归因瀑布报告 & 跨轮次迭代对比
python -m diffperf report --run-id qwen3_0.6b_pp128_v1
python -m diffperf diff --base qwen3_0.6b_pp128_v1 --curr qwen3_0.6b_pp128_v2
```

### 3.3 Agent 复用方式（双入口）

1. **交互式单对话复用（Skill 入口）**：
   * 通过 `DiffPerf-Workflow/SKILL.md`（可软链至 `~/.agents/skills/diffperf`），在任意对话中直接要求 Agent “使用 DiffPerf 分析 `<run_id>` 的 Top-1 算子”，Agent 即按标准 CLI + 3A→3B→3C 顺序交互推进，并在需要补采数据时向用户输出精确命令。
2. **批处理/自动化流水线（`run_workflow` 入口）**：
   * 通过 `run_workflow(ScriptPath=".../DiffPerf-Workflow/workflows/diffperf_analyze.py", Args={"run_id": "...", "top_k": 3})`，由 Python 编排脚本自动完成 `rank` → 逐个目标执行 `3A -> 3B -> 3C` Agent 流水线 → 写入 `ledger.json` → 输出汇总 `report.md`。

---

## 4. 建议的分阶段落地计划

1. **Phase 1（MVP 确定性引擎）**：实现 `diffperf/` 的 `schema.py`、`ingest.py`、`ranker.py`（含串行与 2-stream DAG What-If 敏感度模拟）、`ledger.py` 与 `cli.py`，直接用现有的 `qwen3_0.6b_prefill_minimal_oracle_vs_actual.csv` 跑通 Step 1 和 Step 2，输出首个优先级榜单。
2. **Phase 2（三阶段归因规范与 Agent 封装）**：编写 `audit_guides.py`、`SKILL.md` 和 `workflows/diffperf_analyze.py`，固化 Stage 3A/3B/3C 的 Checklist、JSON Schema 与 `EvidenceRequest` 断点续跑机制。
3. **Phase 3（实测闭环验证）**：选取 Phase 1 排出的 Top-1 算子（族），完整跑通一轮 `3A → 3B → 3C → 账本 → 迭代 Diff`，并根据实战反馈微调评分指标与 Checklist。
