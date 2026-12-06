# 系统设计文档 · 在线课程推荐精排与学科打散开课倒计时重排（`course_feed_ranker`）

## 1. 系统定位与架构概览

- 项目代号：4911（`course_feed_ranker`）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯 Python 3.11 标准库后端（CLI + ThreadingHTTPServer HTTP API + SQLite WAL）
- 核心业务目标：输入学员学习意向候选课单与班级满员/开课截止时间，输出兼顾完课率预估、学科多样性与临近开课优先的终排课表与对账回执。
- **业务对象与输出**：对象：学员学习意向候选课单与班级满员/开课截止时间；结果：兼顾完课率预估、学科多样性与临近开课优先的课表终排
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `learner_skill_matcher` | 构建请求时刻的因果技能画像，拦截未来结业事件穿越，并以 SNIPS 纠偏历史点击位置偏置 | 模块门面 `service.py` | `src/course_feed_ranker/learner_skill_matcher/contracts.py` `src/course_feed_ranker/learner_skill_matcher/prereq_ips_scorer.py` `src/course_feed_ranker/learner_skill_matcher/service.py` | `tests/test_learner_skill_matcher.py` |
| `completion_calibrator` | 多头完课率 logit 的 LogSumExp 稳定融合、温度缩放降低 ECE、OOD 未知学科/特征离群拒识与 Batch Invariance | 模块门面 `service.py` | `src/course_feed_ranker/completion_calibrator/contracts.py` `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py` `src/course_feed_ranker/completion_calibrator/service.py` | `tests/test_completion_calibrator.py` |
| `enrollment_clock_decay` | 半开报名时段 `[open, close)` 归属校验与临近开课倒计时紧迫度曲线，将时段快照持久化到 SQLite WAL | 模块门面 `service.py` | `src/course_feed_ranker/enrollment_clock_decay/contracts.py` `src/course_feed_ranker/enrollment_clock_decay/countdown_window_kernel.py` `src/course_feed_ranker/enrollment_clock_decay/service.py` | `tests/test_enrollment_clock_decay.py` |
| `subject_diversity_cap` | 在可用班级候选集上执行学科滑动窗配额打散重排，并提供空正样本/空榜单安全的 NDCG/Precision/Recall/MRR 评估 | 模块门面 `service.py` | `src/course_feed_ranker/subject_diversity_cap/contracts.py` `src/course_feed_ranker/subject_diversity_cap/sliding_quota_reranker.py` `src/course_feed_ranker/subject_diversity_cap/service.py` | `tests/test_subject_diversity_cap.py` |
| `instructor_fatigue_guard` | 在 SQLite WAL 中维护讲师滚窗曝光疲劳账本与班级剩余席位/满员状态，实施乐观版本控制与硬上限拦截 | 模块门面 `service.py` | `src/course_feed_ranker/instructor_fatigue_guard/contracts.py` `src/course_feed_ranker/instructor_fatigue_guard/fatigue_ledger_engine.py` `src/course_feed_ranker/instructor_fatigue_guard/service.py` | `tests/test_instructor_fatigue_guard.py` |
| `cohort_slot_optimizer` | 消费实时班级席位余量与上游打分，以 `Decimal` 最大余额法（Hamilton）守恒分配新课冷启与常规课槽位并写入 SQLite WAL | 模块门面 `service.py` | `src/course_feed_ranker/cohort_slot_optimizer/contracts.py` `src/course_feed_ranker/cohort_slot_optimizer/seat_remainder_solver.py` `src/course_feed_ranker/cohort_slot_optimizer/service.py` | `tests/test_cohort_slot_optimizer.py` |
| `course_rank_receipt` | 编排全链路精排重排、执行名额与配额守恒跨模块对账、推进讲师曝光账本版本并原子导出 JSON 回执 | 模块门面 `service.py` | `src/course_feed_ranker/course_rank_receipt/contracts.py` `src/course_feed_ranker/course_rank_receipt/reconciliation_audit.py` `src/course_feed_ranker/course_rank_receipt/service.py` | `tests/test_course_rank_receipt.py` |
| `waitlist_promotion`（M8） | 班级候补 FIFO 队列与余座入口在开课前退班/补位时的递补裁定：即时释放优先 vs 待确认持有双策略、并发同席位不双补、同号重试原回执、截止/停开拦截、哈希链可核验递补回执 | 模块门面 `service.py` | `src/course_feed_ranker/waitlist_promotion/contracts.py` `src/course_feed_ranker/waitlist_promotion/promotion_engine.py` `src/course_feed_ranker/waitlist_promotion/service.py` `src/course_feed_ranker/waitlist_promotion/scenario.py`（兼容别名包 `src/course_feed_ranker/cohort_waitlist/`） | `tests/test_waitlist_promotion.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 半开时间与数值区间边界 | 报名窗口半开区间 `[open_ts | close_ts)` 归属校验：`now_ts == open_ts` 判为开放、`now_ts == close_ts` 判为关闭，相邻窗口无空隙且无重复计入 | `src/course_feed_ranker/enrollment_clock_decay/countdown_window_kernel.py:15` | `tests/test_enrollment_clock_decay.py::TestEnrollmentClockDecay::test_half_open_window_exact_boundaries` `tests/test_enrollment_clock_decay.py::TestEnrollmentClockDecay::test_adjacent_windows_partition_without_overlap_or_gap` |
| 离散配额舍入守恒分配 | 边界输入与退化状态处理（离散配额舍入守恒分配） | 整数槽位分配守恒：使用 `Decimal` 与最大余额法（Hamilton Largest Remainder）分配冷启新课与常规课配额并处理容量溢出再分配，确保配额总和精确守恒 | `src/course_feed_ranker/cohort_slot_optimizer/seat_remainder_solver.py:14` | `tests/test_cohort_slot_optimizer.py::TestCohortSlotOptimizer::test_hamilton_largest_remainder_exact_conservation` `tests/test_cohort_slot_optimizer.py::TestCohortSlotOptimizer::test_hamilton_respects_capacity_overflow_redistribution` |
| 极端得分数值溢出稳定性 | 极端 logit 数值稳定性：采用平移 LogSumExp 与分段稳定 Sigmoid 处理 ±400 量级 logit | 避免 `OverflowError` 与 `NaN`/`Inf` | `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:17` | `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_extreme_logits_logsumexp_and_sigmoid_stability` |
| 时序防穿越与折外隔离 | 边界输入与退化状态处理（时序防穿越与折外隔离） | 防未来结业事件穿越：构建学员先修掌握度与交互画像时严格过滤 `completed_at_ts > request_ts` 与 `event_ts > request_ts` 的未来记录并计入拦截审计 | `src/course_feed_ranker/learner_skill_matcher/prereq_ips_scorer.py:27` | `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_future_completion_events_blocked` `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_exact_request_timestamp_event_is_allowed` |
| 空集与零正样本安全评测 | 空正样本与空榜单安全指标评估：当正样本集合为空或过滤后终排榜单为空时返回 0.0 与显式保护标记 | 不触发除零异常 | `src/course_feed_ranker/subject_diversity_cap/sliding_quota_reranker.py:60` | `tests/test_subject_diversity_cap.py::TestSubjectDiversityCap::test_empty_positive_set_safe_metrics` `tests/test_subject_diversity_cap.py::TestSubjectDiversityCap::test_empty_slate_safe_metrics` |
| 置信度校准与分布外拒识 | 概率校准与 OOD 拒识：通过 NLL 最小化拟合温度缩放参数降低 ECE | 并对未知学科分类或离群特征 z-score 触发拒识降权 | `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:99` `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:174` | `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_temperature_scaling_reduces_nll_and_ece` `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_ood_unknown_subject_abstention` |
| 多路异构分数融合与位置纠偏 | 历史点击位置偏置纠偏：使用带下限截断与权重上界的自归一化逆倾向加权（SNIPS）估计学科亲和度 | 避免高位曝光偏置压制低位高转化课程 | `src/course_feed_ranker/learner_skill_matcher/prereq_ips_scorer.py:42` | `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_snips_position_bias_debiasing` `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_ips_propensity_floor_clips_extreme_weights` |
| 单条与拼批推理结果一致性 | 推理批次不变性（Batch Invariance）：完课率打分严格逐样本计算 | 不使用批内统计量，保证 `batch=1` 与填充后的 `batch=6` 输出逐位一致 | `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:201` | `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_batch_invariance_solo_vs_padded_batch_6` |
| 退班释放与并发补位的名额唯一性 | 退班释放名额可能被新学员立刻占走、迟到撤销又使释放依据失效：必须裁定“释放先对现有候补生效”还是“保留待确认后发放”，且并发退补同一名额不能补两次 | 双策略可配（默认 `IMMEDIATE_PROMOTE` 融合事务，备选 `HOLD_CONFIRM` 持有+确认）；所有退班/占座/递补在单个 `BEGIN IMMEDIATE` 事务内完成，条件占座 `remaining_seats>0` 与条目 `WAITING` 双认领，`UNIQUE(cohort_id, receipt_no)` 兜底；迟到撤销按已提交处置裁定（已签发回执不可回滚，恢复空位或队尾重排） | `src/course_feed_ranker/waitlist_promotion/service.py` | `tests/test_waitlist_promotion.py::TestImmediateDropPromotion` `tests/test_waitlist_promotion.py::TestLateDropRevocation` `tests/test_waitlist_promotion.py::TestHoldConfirmationPolicy` `tests/test_waitlist_promotion.py::TestConcurrency` |
| 同号重试与递补结果可核验 | 同号重试必须返回原回执，不能重复占位或改写下一位候补；已截止/停开班不再递补；递补结果需可独立核验 | `waitlist_operation_log` 以幂等键+参数指纹与业务状态同事务落盘，重放原始回执；`queue_seq` 稳定单调；截止（`now>=close_ts`）/停开状态闸门；回执 sha256 规范哈希 + 同班前驱哈希链 + 条目/释放事件联动校验，篡改即 `valid=false` | `src/course_feed_ranker/waitlist_promotion/promotion_engine.py` `src/course_feed_ranker/waitlist_promotion/service.py` | `tests/test_waitlist_promotion.py::TestImmediateDropPromotion::test_same_number_retry_returns_original_receipt_and_keeps_next_candidate` `tests/test_waitlist_promotion.py::TestClosedAndStoppedGating` `tests/test_waitlist_promotion.py::TestReceiptVerificationTamper` `tests/test_waitlist_promotion.py::TestHttpAndCliSurface::test_cli_waitlist_command_reports_all_checks_passed` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **候补递补唯一性与可核验性（M8）**：同一释放名额至多产生一张递补回执（`BEGIN IMMEDIATE` 序列化 + 条件占座 + 唯一回执号）；同号重试只重放原回执；递补回执构成 sha256 哈希链并与队列条目、释放事件双向联动，任何篡改可被 `verify_receipt` 检出；截止或停开班级在任何路径下都不签发递补。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
