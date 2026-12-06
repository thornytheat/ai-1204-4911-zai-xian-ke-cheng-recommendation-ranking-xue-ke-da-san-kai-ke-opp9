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
5. `waitlist_promotion`（M8）复用同一 SQLite WAL 库与 `ledger_version` 单调版本：候补队列、报名生命周期、释放裁定流水、持有记录与哈希链递补回执写入第 6 节定义的新表；其事务使用 `BEGIN IMMEDIATE` 与排名链路的 `_connect` 事务通过 SQLite 写锁 + `busy_timeout` 串行共存。`CourseRankReceiptService.waitlist` 是 M8 的门面实例，`POST /api/v1/cohorts/seats` 的席位变更在提交后驱动 M8 补位扫描。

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
| `waitlist` | 运行候补退班/补位递补裁定全流程演练（即时递补、待确认、迟到撤销、截止/停开、并发抢座、回执核验） | 含 `ok` 与逐项 `checks` 的 JSON |

### HTTP API 端点（默认容器端口 `8000`，Compose 映射 `18211`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 返回服务健康状态、当前温度参数与 SQLite WAL 摘要 |
| `GET` | `/routes` | 返回可用 HTTP 路由表 |
| `GET` | `/api/v1/cohorts` | 查询班级库存（支持 `?ids=COH-1,COH-2`） |
| `GET` | `/api/v1/receipts` | 查询最近对账回执（支持 `?limit=20`） |
| `POST` | `/api/v1/rank` | 提交学员课单请求并返回完整对账回执 |
| `POST` | `/api/v1/calibrate` | 提交 `calibration_pairs` 拟合温度并更新生效温度 |
| `POST` | `/api/v1/cohorts/seats` | 提交 `cohort_id`、`delta_seats` 与可选 `expected_version` 核减/补充席位；成功后自动触发该班 FIFO 递补，响应携带 `waitlist_promotion` |
| `POST` | `/api/v1/cohorts/status` | 切换 `cohort_status`（`OPEN/FULL/CANCELLED/STOPPED/SUSPENDED/CLOSED`），停开班不再递补 |
| `GET` | `/api/v1/waitlist?cohort_id=` | 候补队列快照（稳定 `queue_seq`、当前名次、状态、是否可递补） |
| `POST` | `/api/v1/waitlist/join` | 加入候补队尾；同 (cohort, learner) 已有 WAITING 条目时返回原位置 |
| `POST` | `/api/v1/waitlist/cancel` | 取消本人 WAITING 条目（不重排其他候补的稳定序号） |
| `POST` | `/api/v1/waitlist/enroll` | 余座入口直接占座（条件更新 `remaining_seats>0`，满员 409） |
| `POST` | `/api/v1/waitlist/drop` | 退班释放名额并按 `policy_mode` 裁定递补 |
| `POST` | `/api/v1/waitlist/drop-revoke` | 迟到退班撤销裁定（已签发递补不可回滚） |
| `POST` | `/api/v1/waitlist/hold/confirm` | 确认待确认释放并向队首递补 |
| `POST` | `/api/v1/waitlist/hold/cancel` | 撤销待确认释放并恢复原报名 |
| `POST` | `/api/v1/waitlist/holds/expire` | 清扫超过确认期限的持有（按策略递补或放回自由池） |
| `POST` | `/api/v1/waitlist/promote` | 按当前余量执行一次/批量 FIFO 补位扫描 |
| `POST` | `/api/v1/waitlist/seat-entry` | 单事务内 `delta_seats` 调座 + 递补（支持 `expected_version`） |
| `GET` | `/api/v1/waitlist/receipts?cohort_id=&limit=` | 列出哈希链递补回执 |
| `GET` | `/api/v1/waitlist/receipts/verify?receipt_id=` | 核验单张回执（哈希、前驱链、条目/释放依据联动）；无效返回 422 |
| `GET` | `/api/v1/waitlist/events` / `/api/v1/waitlist/holds` | 席位释放裁定事件台账 / 待确认持有记录 |

所有 M8 写接口接受同号幂等键：body 的 `idempotency_key`（兼容 `idem_key`、`client_token`、`request_id`、`biz_no`）或请求头 `Idempotency-Key`。同键且请求参数指纹一致时返回首次结果并标记 `replayed=true`；同键不同指纹返回 `409 idempotency_key_conflict`。

## 5. 数据表结构摘要（SQLite WAL）

- `ledger_meta(meta_key, meta_value)`：全局账本单调版本号
- `cohort_inventory(cohort_id, ..., remaining_seats, open_ts, close_ts, cohort_status, version, updated_ts)`：班级主库存
- `enrollment_window_audit(audit_id, request_id, cohort_id, evaluated_ts, open_ts, close_ts, window_state, urgency_score)`：报名窗审计记录
- `instructor_exposure_ledger(exposure_id, learner_id, instructor_id, cohort_id, exposed_ts, request_id)`：讲师滚窗曝光账本
- `slot_allocation_ledger(allocation_id, request_id, learner_id, ledger_version, requested_slots, allocated_slots, newcomer_quota, established_quota, allocation_json, created_ts)`：槽位分配台账
- `rank_receipts(receipt_id, request_id, learner_id, ledger_version, conservation_passed, slate_size, receipt_json, export_path, created_ts)`：终排对账回执表

## 6. M8 班级候补队列与递补裁定（`waitlist_promotion`）

### 6.1 裁定策略（名额释放的两种生效方式）

退班在 `cohort_inventory.remaining_seats` 上产生一次 `+1` 释放，并写入 `seat_release_events(event_kind='DROP')`；随后按班级策略 `waitlist_promotion.default_release_policy`（可被单次请求 `policy_mode` 覆盖，接受 `IMMEDIATE`/`RELEASE_FIRST`/`HOLD`/`PENDING_CONFIRM` 等别名）裁定：

1. **`IMMEDIATE_PROMOTE`（默认：释放先对现有候补生效）**：退班、名额 `+1`、队首候补占座 `-1`、条目翻转 `PROMOTED`、报名行 `PROMOTED`、递补回执与事件台账在**同一个 `BEGIN IMMEDIATE` 事务**内提交。释放的名额不可能被并发新学员占走，也不可能补出两次。
2. **`HOLD_CONFIRM`（保留待确认后再发放）**：退班仅生成 `seat_release_holds(status='HELD')` 与 `disposition='HELD_PENDING_CONFIRM'` 的释放事件，不产生递补回执；席位仍计入 `remaining_seats` 自由池（余座入口/新学员可竞争）。`confirm_hold` 在同一序列化事务内执行队首递补；`revoke_drop`/`cancel_hold` 在确认前撤销则回滚该 `+1` 并把原报名恢复为 `REINSTATED`。持有超过 `hold_deadline_ts` 后由 `expire_holds`（`POST /api/v1/waitlist/holds/expire`）清扫，按 `hold_expiry_action=PROMOTE_NEXT`（默认，超时即向队首递补，回执来源标记 `HOLD_EXPIRY`，持有置 `EXPIRED_PROMOTED`）或 `RELEASE_TO_POOL`（持有置 `EXPIRED_RELEASED`，释放名额留在自由池）处理；清扫只处理 `HELD` 行，天然幂等。

**迟到退班撤销的裁定**（`revoke_drop`）以释放事件的已提交处置为准：

- 释放仍为 `HELD` 且持有记录未决 → `RESTORED_FROM_HOLD`：反向扣回席位、恢复报名、持有置 `CANCELLED_RESTORED`；
- 释放已产生 `PROMOTED` 回执 → 回执是不可变事实，**不得回滚或改写**：若当前自由池有空位则 `RESTORED_VIA_FREE_SEAT`（用其他空位恢复原学员，原递补回执保留）；否则 `PROMOTION_FINAL_REQUEUED_TAIL`（原退班学员以新的 `queue_seq` 排到队尾，`W2/W3` 等既有候补序号与名次不变）；
- 释放时队列为空或被截止拦截 → 直接反向 `+1`（`RESTORED_FROM_HOLD`）；若席位已被其他入口消费导致无法反向，则 `SEAT_CONSUMED_REQUEUED_TAIL`。

### 6.2 并发与幂等不变量

- 所有 M8 状态切换均在 `CohortLedgerDB.immediate_transaction()`（`BEGIN IMMEDIATE` + `busy_timeout`）内完成；占座使用条件更新 `UPDATE cohort_inventory SET remaining_seats=remaining_seats-1 ... WHERE cohort_id=? AND remaining_seats>0` 并校验 `rowcount==1`，候补条目使用 `WHERE entry_id=? AND status='WAITING'` 二次认领。SQLite 写锁把并发退班/补位/直接报名串行化。
- 每个班级的递补回执号 `receipt_no` 单调递增且 `UNIQUE(cohort_id, receipt_no)`；`receipt_id = WPR-<cohort_id>-<receipt_no:04d>`。
- 幂等日志 `waitlist_operation_log(idempotency_key PRIMARY KEY, request_fingerprint, result_json)` 与业务状态同事务写入：同号同指纹重放原始结果（含原 `receipt_id`/`receipt_hash` 与队列快照，响应 `replayed=true`）；同号不同指纹抛 `IdempotencyKeyConflictError`（HTTP 409）。重试绝不新增条目/回执，也不移动任何候补序号。
- 截止/停开闸门统一为 `cohort_status ∈ closed_statuses`（默认 `CANCELLED/STOPPED/SUSPENDED/CLOSED/TERMINATED`）或 `now_ts >= close_ts`（半开边界，`now==close_ts` 即已截止）。命中时 `join`/`enroll` 抛 `WaitlistClosedError`（HTTP 409）；退班仍如实记录释放但处置为 `BLOCKED_CLOSED`，补位扫描、`seat_entry` 递补段与 `confirm_hold` 均不签发回执。
- 守恒：一次“退班+即时递补”对 `remaining_seats` 的净变化为 0；`remaining_seats` 始终满足 `0 <= remaining <= seat_capacity`；每次席位变动都有 `seat_release_events` 流水（`DROP +1` / `DROP_REVOKED -1|0` / `WAITLIST_PROMOTION -1` / `DIRECT_ENROLL -1` / `SEAT_REFILL ±N`）。

### 6.3 可核验递补回执

`waitlist_promotion_receipts` 每行保存完整 `receipt_json` 与 `receipt_hash`：

- `receipt_hash = sha256(canonical_json(回执除 hash 外的全部字段))`，规范序列化使用 `ensure_ascii=False, sort_keys=True, separators=(",",":")`；
- 同班回执按 `receipt_no` 形成哈希链：每条记录 `prev_receipt_id` 与 `prev_receipt_hash` 指向前一条回执的哈希；
- `WaitlistPromotionService.verify_receipt(receipt_id)` 重算当前哈希、沿链回溯校验所有前驱节点、核对候补条目 `PROMOTED → receipt_id` 联动且每个条目至多一张回执、核对 `source_release_id` 对应的释放事件回链与班级存在性，返回逐项 `VerificationReport`；任何存储篡改都会使 `valid=false`（HTTP 核验端点对无效回执返回 422）。

### 6.4 M8 数据表

- `cohort_enrollments(enrollment_id PK, cohort_id, learner_id, status[ENROLLED/PROMOTED/REINSTATED/DROPPED], source, promotion_receipt_id, drop_event_id, enrolled_ts, updated_ts, UNIQUE(cohort_id, learner_id))`：班级报名生命周期（种子已占名额可用 `source=SEED/IMPLICIT_SEED` 登记，不改动余量计数）。
- `waitlist_entries(entry_id PK, idempotency_key UNIQUE, cohort_id, learner_id, queue_seq, status[WAITING/PROMOTED/CANCELLED/EXPIRED], enqueued_ts, promoted_ts, promotion_receipt_id, updated_ts)`：FIFO 队列，`queue_seq` 为同班单调稳定序号，排序索引 `(cohort_id, queue_seq)` 与 `(cohort_id, status, queue_seq)`。
- `waitlist_operation_log(idempotency_key PK, operation, request_fingerprint, result_json, created_ts)`：同号重试原回执台账。
- `seat_release_events(release_id PK, idempotency_key UNIQUE, cohort_id, learner_id, enrollment_id, event_kind[DROP/DROP_REVOKED/WAITLIST_PROMOTION/DIRECT_ENROLL/SEAT_REFILL], seat_delta, policy_mode, disposition, hold_id, promotion_receipt_id, source_release_id, cohort_version_before/after, remaining_before/after, occurred_ts, payload_json, created_ts)`：席位释放与裁定流水。
- `seat_release_holds(hold_id PK, release_id, idempotency_key UNIQUE, cohort_id, learner_id, seat_count, status[HELD/CONFIRMED_PROMOTED/CANCELLED_RESTORED/CANCELLED_SEAT_CONSUMED/BLOCKED_CLOSED/UNFULFILLABLE_NO_SEAT/...], policy_mode, hold_deadline_ts, created_ts, resolved_ts, resolution_detail, promotion_receipt_id)`：待确认持有。
- `waitlist_promotion_receipts(receipt_id PK, idempotency_key UNIQUE, receipt_no, cohort_id, entry_id, learner_id, queue_seq, source_release_id, source_kind, policy_mode, status, remaining_before/after, cohort_version_before/after, prev_receipt_id, prev_receipt_hash, receipt_hash, issued_ts, receipt_json, created_ts, UNIQUE(cohort_id, receipt_no))`：哈希链递补回执。

公开契约位于 `src/course_feed_ranker/waitlist_promotion/contracts.py`，事务编排位于 `service.py`，纯裁定/哈希函数位于 `promotion_engine.py`，端到端演练位于 `scenario.py`；另有兼容包 `course_feed_ranker.cohort_waitlist` 重新导出同一门面。回归测试：`tests/test_waitlist_promotion.py`（27 个用例）。
