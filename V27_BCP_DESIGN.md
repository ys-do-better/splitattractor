# MetaCoRSI V27BCP — Balance-Controlled Memory Plasticity (BCMP)

> **分支**：`v27BCP`（基于 `v26` `6288795`）  
> **定位**：在 V26 认知控制（Split-Attractor + Disinhibition Gating，解决“什么时候用知识”）之上，建立 **学习控制层（BCMP）与可学习反馈通路**，解决“哪些知识应该改、往哪个方向改、如何防止负迁移以及如何优化归因机制本身”。

---

## 1. 整体架构闭环

```text
Task & Environment
  └─► [V26 认知控制层] Perception → Split Attractor (PFG ↔ hΔK) → Disinhibition Gating
        ▲  (BCMP 连续权重 w_k & P2 触发边界收紧反馈调制 u_i(t))
        │
  └─► [Agent Execution] Diagnose → Materialize → Verify (DSH / MiniAgent)
        │
  └─► [Deep RCA + Independent Verifier] 提取 root_kind/root_stage、F2P/P2P、步级轨迹
        │
  └─► [V27 P0 局部信用分配] 6 维局部证据向量 × 可学习责任路由 → 区分有效知识与故障归因知识
        │
  └─► [V27 P0 BCMP 平衡可塑性] E_k / I_k / 参考态 R_k → 平衡误差 δ_k → HOLD / POTENTIATE / DEPRESS / REVISE_BOUNDARY / QUARANTINED
        │
  └─► [V27 P2 记忆集群重叠与干扰控制] ClusterInterferenceGraph → 保护健康高重叠邻居 + 收紧失败知识触发词
        │
  └─► [V27 P1 离线反事实回放与反馈通路学习] Leave-One-Out SplitAttractorWM 回放 → 投影梯度优化 FeedbackPathwayModel
        │
  └─► [CLS 版本化 Sidecar 存储] bcp_state.json 纳入 IndexedLTM manifest（SHA256 校验，100% 保护不可变 backbone 原子）
```

---

## 2. 核心机制与公式定义

代码主实现位于 `metacorsi/metacorsi/knowledge/bcp.py`。

### 2.1 P0：知识单元级局部信用分配（Local Credit Assignment）
- 对每次 `VerifiedEpisode` 中实际打开门控（`gate == 1`）或步中被撤回（`reinhibitory_erase`）的知识单元（Schema 级 `abstract_id` + 关联 `P/M/R/F/S` 原子），构造 **6 维局部证据向量** $x_k$：
  1. `post_latch_progress`（锁存后 1–3 步内错误签名变化或诊断错误清除）
  2. `reinhibitory_erase`（步中被反证据/停滞撤回，严格阻断正例搭便车）
  3. `rca_stage_alignment`（失败时 Deep RCA 根因与知识角色对齐标志）
  4. `verifier_f2p_gain`（独立 Verifier F2P 通过率）
  5. `verifier_p2p_preservation`（独立 Verifier P2P 回归保持率）
  6. `episode_outcome`（最终独立 reward）
- **零激活保护**：`gate == 0` 且未曾锁存的知识信用严格归零，权重保持不变。
- **职责路由矩阵**：`FeedbackPathwayModel.root_kind_routing[root_kind][unit_kind]` 决定各类根因（如 `patch_materialization_failure`、`preservation_regression`、`contract_boundary_gap`）向 `P/M/R/F/S/SCHEMA` 的归因责任。

### 2.2 P0：平衡控制的记忆可塑性（BCMP）
每个知识单元 $k$ 维护兴奋证据 $E_k$、抑制证据 $I_k$、稳态参考态 $R_k = (E_k^{\text{ref}}, I_k^{\text{ref}}, w_k^{\text{ref}})$、稳态阻尼 $\tau_k$（backbone 原子/schema 具备更高阻尼 $\tau_k = 4.0$）和抑制增益 $\gamma_k$：

$$\delta_k = \frac{E_k - \gamma_k I_k}{E_k + \gamma_k I_k + \tau_k} - \frac{E_k^{\text{ref}} - \gamma_k I_k^{\text{ref}}}{E_k^{\text{ref}} + \gamma_k I_k^{\text{ref}} + \tau_k}$$

- **稳态死区保护**：当 $|\delta_k| \le \epsilon_{\text{dead}}$（backbone 为 `0.16`，普通知识为 `0.10`）时执行 `HOLD`，避免单次噪声波动破坏既有能力。
- **方向性连续更新**：
  - $\delta_k > +\epsilon_{\text{dead}}$ → `POTENTIATE`，提升可塑性权重 $w_k \in [0.25, 1.45]$；
  - $\delta_k < -\epsilon_{\text{dead}}$ → `DEPRESS` / `REVISE_BOUNDARY` / `QUARANTINED`（非破坏性运行时休眠，不篡改底层不可变原子）。
- **运行时闭环**：`IndexedLTM.score_candidates()` 使用融合权重 $w_{\text{eff}} = 0.70 w_{\text{schema}} + 0.30 \bar{w}_{\text{atoms}}$ 调制候选强度 $u_i(t)$ 与提示残差权重，同时严格保持 V25/V26 诊断门控条件不被绕过。

### 2.3 P1：离线反事实回放与可学习反馈通路（Learnable Feedback Pathways）
- 在 `bcp_state.replay_buffer`（有界 64 条紧凑步级快照，不含源码/补丁文本）上离线执行 **Leave-One-Out 反事实仿真**：逐一静音激活 Schema 重跑 `SplitAttractorWM`，结合独立 Verifier 结果估计每个单元的反事实边际影响 $y_{\text{cf}}(k)$。
- 使用带先验 L2 锚定正则的有界投影梯度下降更新 `FeedbackPathwayModel` 的 6 维通道权重与 `(root_kind, unit_kind)` 责任路由矩阵，持续降低信用归因 MSE。

### 2.4 P2：记忆集群重叠与负迁移控制（Memory Interference Control）
- `ClusterInterferenceGraph` 基于触发词、支撑原子标签、能力簇和因果位点计算 Schema 间重叠度：
  $$O_{ij} = 0.55 \cdot \text{Jaccard}(\text{tags}_i, \text{tags}_j) + 0.25 \cdot \mathbb{I}[\text{cap}_i = \text{cap}_j] + 0.20 \cdot \mathbb{I}[\text{locus}_i = \text{locus}_j]$$
- **Interference Shield**：当某 Schema 产生强负向更新/撤回时，对其高重叠健康邻居施加抑制阻尼护盾，同时把造成串扰的共享触发词加入失败 Schema 的 `suppressed_triggers`（`REVISE_BOUNDARY`），在运行时缩小误激活面。

---

## 3. 实验臂与快速复现命令

### 支持策略
- 演进策略（`algorithm.evolution_policy`）：`bcp_full` | `bcp_plasticity` | `bcp_ablate_plain_score` | `grounding_feedback`
- 运行时策略（`agent.ltm_policy`）：`v27_bcp_full` | `v27_bcp_plasticity` | `bcp_ablate_plain_score` | `split_attractor_v25_lenient`
- 零密钥示例配置：`flashrsi/examples/quickstarts/v27_bcp_deepswe.yaml`

### 本地四臂消融对照（无外部 API 密钥）
```bash
python flashrsi/scripts/run_v27_bcp_benchmark.py
```

实测结果（同一混合压力轨迹集）：

| 实验臂 | 有效 `P` 权重 | 归因 `F` 权重 | 局部区分度 (`P-F`) | 健康 Schema 权重 | 误导 Schema 权重 | 未激活 Schema 权重 | 干扰盾拦截 (P2) | 反事实 MSE 下降 (P1) | 词面噪声误开门 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `v26_baseline` | 1.0000 | 1.0000 | 0.0000 | 1.0000 | 1.0000 | 1.0000 | 0 | 0.0000 | False |
| `bcp_ablate_plain_score` | 0.7800 | 0.7800 | 0.0000 | 0.7800 | 1.0000 | 1.0000 | 0 | 0.0000 | False |
| `v27_bcp_plasticity` (P0) | **1.0542** | **0.8960** | **+0.1582** | **1.0000** | **0.7013** | 1.0000 | 0 | 0.0000 | False |
| `v27_bcp_full` (P0+P1+P2) | **1.0542** | **0.8960** | **+0.1582** | **1.0000** | **0.7013** | 1.0000 | **2** | **0.2287** | False |

> **验证范围说明**：
> - **已实测通过**：全部本地单元测试、FlashRSI 快照与原生桥接集成测试、以及上述四臂离线消融对照。
> - **尚未验证**：线上真实 LLM + Docker Verifier（DeepSWE / SWE-bench Pro / Terminal-Bench / AppWorld）多轮自进化实测对比，需配置 `METACORSI_DSH_API_KEY` 后通过 `flashrsi/examples/quickstarts/v27_bcp_deepswe.yaml` 执行。
