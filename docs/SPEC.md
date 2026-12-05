# 技术规范与数据契约（SPEC）

## 1. 业务域与模块依赖拓扑

`course_feed_ranker` 面向在线教育推荐精排与重排场景，将学员先修画像、多头完课率校准、开课倒计时紧迫度、讲师疲劳约束、班级席位配额和学科滑动窗打散组织为严格无环（DAG）的 7 个独立模块：

```text
learner_skill_matcher (M1)
        │
        ▼
completion_calibrator (M2)   enrollment_clock_decay (M3)   instructor_fatigue_guard (M5)
        │                             │                             │
        └──────────────┬──────────────┴──────────────┬──────────────┘
                       ▼                             ▼
                   cohort_slot_optimizer (M6)  ◄─── SQLite WAL Ledger
                       │
                       ▼
                 subject_diversity_cap (M4)
                       │
                       ▼
                 course_rank_receipt (M7)  ───────► Atomic JSON Receipt & WAL Ledger
```

跨模块引用严格限定于各子包的公开契约 `contracts.py`、`service.py` 或 `__init__.py`，底层引擎文件仅供模块内部调用。

## 2. 跨模块状态与版本传播

SQLite WAL 数据库（`core/cohort_ledger_db.py`）维护全局单调递增的 `ledger_version` 与班级行级乐观锁 `version`：

1. `instructor_fatigue_guard` 与 `enrollment_clock_decay` 读取/写入 `cohort_inventory`、`enrollment_window_audit` 与 `instructor_exposure_ledger`。
2. `cohort_slot_optimizer` 读取当前可用班级席位余量，执行 Hamilton 最大余额法分配冷启新课（`newcomer`）与常规课（`established`）配额，并将分配计划写入 `slot_allocation_ledger`（递增 `ledger_version`）。
3. `subject_diversity_cap` 在分配后的可用班级集合上实施学科滑动窗打散（默认窗长 `W=3`，单窗同学科上限 `1`，整榜同学科上限 `2`）。
4. `course_rank_receipt` 对终排课表执行 6 项守恒核验，回写本次终排产生的讲师曝光记录至 `instructor_exposure_ledger`，随后通过临时文件 + `fsync` + `os.replace` 原子导出 JSON 回执并登记到 `rank_receipts`。

## 3. 核心数学与不变量约定

- **因果特征边界**：技能结业事件仅当 `completed_at_ts <= request_ts` 生效，交互日志仅当 `event_ts <= request_ts` 生效。
- **SNIPS 位置纠偏**：`w_i = min(max_ips_weight, 1 / max(propensity_floor, propensity_i))`，以自归一化加权均值结合相对纠偏质量估计学科亲和度。
- **稳定 LogSumExp 与温度缩放**：以 `m = max(logits)` 平移后计算 `m + log(sum(exp(x_i - m))) - log(K)`，再经分段 Sigmoid 计算 `sigmoid(z / T)`；通过网格粗搜加黄金分割法在验证集上最小化 NLL 拟合温度 `T`。
- **OOD 拒识**：学科不在已知集合 `known_subjects` 或三维特征均方根 z-score 超过 `ood_zscore_threshold` 时置 `abstained = true`，并将完课率截断至保守回退值。
- **半开报名窗口**：开放判定严格定义为 `open_ts <= now_ts < close_ts`，临近截止按剩余小时数分段单调提升紧迫度。
- **最大余额法守恒**：使用 `decimal.Decimal` 计算各桶精确配额与下取整余数，按余数降序、权重降序、键名升序分配剩余整数槽位，满足 `sum(bucket_quotas) == effective_slots`。
- **零正样本与空榜单评估**：正样本集为空或终排榜单为空时，`ndcg_at_k`、`precision_at_k`、`recall_at_k`、`mrr` 统一返回 `0.0` 并附带 `empty_positive_guard` / `empty_slate_guard` 布尔标记。

## 4. CLI 与 HTTP API 协议

### CLI 子命令（`python3 -m course_feed_ranker.cli`）

| 命令 | 说明 | 输出 |
| --- | --- | --- |
| `demo` | 使用内置样例数据运行温度校准与标准精排重排 | 含校准报告、WAL 状态与对账回执的 JSON |
| `degraded` | 运行 ±400 极端 logit、OOD 未知学科、未来结业泄露、全满员空榜单、batch=1 vs 6 不变性 5 类边界场景 | 含各边界校验结果的 JSON |
| `rank --request <path>` | 从指定请求 JSON 执行端到端精排重排 | 单条对账回执 JSON |
| `cohort` | 查询班级实时余量、版本与窗口信息 | 班级库存与账本健康 JSON |
| `receipts --limit N` | 列出最近 N 条对账回执 | 回执列表 JSON |

### HTTP API 端点（默认容器端口 `8000`，Compose 映射 `18211`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 返回服务健康状态、当前温度参数与 SQLite WAL 摘要 |
| `GET` | `/routes` | 返回可用 HTTP 路由表 |
| `GET` | `/api/v1/cohorts` | 查询班级库存（支持 `?ids=COH-1,COH-2`） |
| `GET` | `/api/v1/receipts` | 查询最近对账回执（支持 `?limit=20`） |
| `POST` | `/api/v1/rank` | 提交学员课单请求并返回完整对账回执 |
| `POST` | `/api/v1/calibrate` | 提交 `calibration_pairs` 拟合温度并更新生效温度 |
| `POST` | `/api/v1/cohorts/seats` | 提交 `cohort_id`、`delta_seats` 与可选 `expected_version` 核减/补充席位 |

## 5. 数据表结构摘要（SQLite WAL）

- `ledger_meta(meta_key, meta_value)`：全局账本单调版本号
- `cohort_inventory(cohort_id, ..., remaining_seats, open_ts, close_ts, cohort_status, version, updated_ts)`：班级主库存
- `enrollment_window_audit(audit_id, request_id, cohort_id, evaluated_ts, open_ts, close_ts, window_state, urgency_score)`：报名窗审计记录
- `instructor_exposure_ledger(exposure_id, learner_id, instructor_id, cohort_id, exposed_ts, request_id)`：讲师滚窗曝光账本
- `slot_allocation_ledger(allocation_id, request_id, learner_id, ledger_version, requested_slots, allocated_slots, newcomer_quota, established_quota, allocation_json, created_ts)`：槽位分配台账
- `rank_receipts(receipt_id, request_id, learner_id, ledger_version, conservation_passed, slate_size, receipt_json, export_path, created_ts)`：终排对账回执表
