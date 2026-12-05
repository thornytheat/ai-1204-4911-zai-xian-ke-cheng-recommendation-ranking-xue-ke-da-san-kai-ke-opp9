# 架构与核心设计 · Course Feed Ranker (`course_feed_ranker`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `learner_skill_matcher` | 构建请求时刻的因果技能画像，拦截未来结业事件穿越，并以 SNIPS 纠偏历史点击位置偏置 | `src/course_feed_ranker/learner_skill_matcher/contracts.py` `src/course_feed_ranker/learner_skill_matcher/prereq_ips_scorer.py` `src/course_feed_ranker/learner_skill_matcher/service.py` | `tests/test_learner_skill_matcher.py` |
| `completion_calibrator` | 多头完课率 logit 的 LogSumExp 稳定融合、温度缩放降低 ECE、OOD 未知学科/特征离群拒识与 Batch Invariance | `src/course_feed_ranker/completion_calibrator/contracts.py` `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py` `src/course_feed_ranker/completion_calibrator/service.py` | `tests/test_completion_calibrator.py` |
| `enrollment_clock_decay` | 半开报名时段 `[open, close)` 归属校验与临近开课倒计时紧迫度曲线，将时段快照持久化到 SQLite WAL | `src/course_feed_ranker/enrollment_clock_decay/contracts.py` `src/course_feed_ranker/enrollment_clock_decay/countdown_window_kernel.py` `src/course_feed_ranker/enrollment_clock_decay/service.py` | `tests/test_enrollment_clock_decay.py` |
| `subject_diversity_cap` | 在可用班级候选集上执行学科滑动窗配额打散重排，并提供空正样本/空榜单安全的 NDCG/Precision/Recall/MRR 评估 | `src/course_feed_ranker/subject_diversity_cap/contracts.py` `src/course_feed_ranker/subject_diversity_cap/sliding_quota_reranker.py` `src/course_feed_ranker/subject_diversity_cap/service.py` | `tests/test_subject_diversity_cap.py` |
| `instructor_fatigue_guard` | 在 SQLite WAL 中维护讲师滚窗曝光疲劳账本与班级剩余席位/满员状态，实施乐观版本控制与硬上限拦截 | `src/course_feed_ranker/instructor_fatigue_guard/contracts.py` `src/course_feed_ranker/instructor_fatigue_guard/fatigue_ledger_engine.py` `src/course_feed_ranker/instructor_fatigue_guard/service.py` | `tests/test_instructor_fatigue_guard.py` |
| `cohort_slot_optimizer` | 消费实时班级席位余量与上游打分，以 `Decimal` 最大余额法（Hamilton）守恒分配新课冷启与常规课槽位并写入 SQLite WAL | `src/course_feed_ranker/cohort_slot_optimizer/contracts.py` `src/course_feed_ranker/cohort_slot_optimizer/seat_remainder_solver.py` `src/course_feed_ranker/cohort_slot_optimizer/service.py` | `tests/test_cohort_slot_optimizer.py` |
| `course_rank_receipt` | 编排全链路精排重排、执行名额与配额守恒跨模块对账、推进讲师曝光账本版本并原子导出 JSON 回执 | `src/course_feed_ranker/course_rank_receipt/contracts.py` `src/course_feed_ranker/course_rank_receipt/reconciliation_audit.py` `src/course_feed_ranker/course_rank_receipt/service.py` | `tests/test_course_rank_receipt.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 报名窗口半开区间 `[open_ts, close_ts)` 归属校验：`now_ts == open_ts` 判为开放、`now_ts == close_ts` 判为关闭，相邻窗口无空隙且无重复计入 | `src/course_feed_ranker/enrollment_clock_decay/countdown_window_kernel.py:15` | `tests/test_enrollment_clock_decay.py::TestEnrollmentClockDecay::test_half_open_window_exact_boundaries` `tests/test_enrollment_clock_decay.py::TestEnrollmentClockDecay::test_adjacent_windows_partition_without_overlap_or_gap` |
| INV-02 | 整数槽位分配守恒：使用 `Decimal` 与最大余额法（Hamilton Largest Remainder）分配冷启新课与常规课配额并处理容量溢出再分配，确保配额总和精确守恒 | `src/course_feed_ranker/cohort_slot_optimizer/seat_remainder_solver.py:14` | `tests/test_cohort_slot_optimizer.py::TestCohortSlotOptimizer::test_hamilton_largest_remainder_exact_conservation` `tests/test_cohort_slot_optimizer.py::TestCohortSlotOptimizer::test_hamilton_respects_capacity_overflow_redistribution` |
| INV-03 | 极端 logit 数值稳定性：采用平移 LogSumExp 与分段稳定 Sigmoid 处理 ±400 量级 logit，避免 `OverflowError` 与 `NaN`/`Inf` | `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:17` | `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_extreme_logits_logsumexp_and_sigmoid_stability` |
| INV-04 | 防未来结业事件穿越：构建学员先修掌握度与交互画像时严格过滤 `completed_at_ts > request_ts` 与 `event_ts > request_ts` 的未来记录并计入拦截审计 | `src/course_feed_ranker/learner_skill_matcher/prereq_ips_scorer.py:27` | `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_future_completion_events_blocked` `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_exact_request_timestamp_event_is_allowed` |
| INV-05 | 空正样本与空榜单安全指标评估：当正样本集合为空或过滤后终排榜单为空时返回 0.0 与显式保护标记，不触发除零异常 | `src/course_feed_ranker/subject_diversity_cap/sliding_quota_reranker.py:60` | `tests/test_subject_diversity_cap.py::TestSubjectDiversityCap::test_empty_positive_set_safe_metrics` `tests/test_subject_diversity_cap.py::TestSubjectDiversityCap::test_empty_slate_safe_metrics` |
| INV-06 | 概率校准与 OOD 拒识：通过 NLL 最小化拟合温度缩放参数降低 ECE，并对未知学科分类或离群特征 z-score 触发拒识降权 | `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:99` `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:174` | `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_temperature_scaling_reduces_nll_and_ece` `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_ood_unknown_subject_abstention` |
| INV-07 | 历史点击位置偏置纠偏：使用带下限截断与权重上界的自归一化逆倾向加权（SNIPS）估计学科亲和度，避免高位曝光偏置压制低位高转化课程 | `src/course_feed_ranker/learner_skill_matcher/prereq_ips_scorer.py:42` | `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_snips_position_bias_debiasing` `tests/test_learner_skill_matcher.py::TestLearnerSkillMatcher::test_ips_propensity_floor_clips_extreme_weights` |
| INV-08 | 推理批次不变性（Batch Invariance）：完课率打分严格逐样本计算，不使用批内统计量，保证 `batch=1` 与填充后的 `batch=6` 输出逐位一致 | `src/course_feed_ranker/completion_calibrator/logit_temperature_calibrator.py:201` | `tests/test_completion_calibrator.py::TestCompletionCalibrator::test_batch_invariance_solo_vs_padded_batch_6` |
