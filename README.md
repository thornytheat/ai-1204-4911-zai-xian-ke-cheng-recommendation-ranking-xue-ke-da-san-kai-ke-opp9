> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Course Feed Ranker (`course_feed_ranker`)

在线课程推荐精排与学科打散开课倒计时重排服务（纯 Python 3.11 标准库后端）。

## 核心定位

围绕在线学习平台的“学员学习意向候选课单”与“班级满员/开课截止时间”约束，完成从先修技能匹配、完课率校准、开课倒计时紧迫度、讲师曝光疲劳、班级名额守恒分配、学科滑动窗打散到跨模块对账回执的全链路精排与重排，输出兼顾完课率预估、学科多样性与临近开课优先的终排课表。

## 架构与模块划分

系统采用严格无环（DAG）的 8 个独立领域子包，跨模块交互仅通过各子包公开的 `contracts.py`、`service.py` 或 `__init__.py` 进行，底层通过 SQLite WAL 账本 `core/cohort_ledger_db.py` 维护班级余量、开课时段、讲师曝光状态与候补递补回执的版本演进：

1. `learner_skill_matcher`：学员技能画像与课程先修匹配、严格拦截未来结业事件穿越（``）与历史点击位置偏置 SNIPS 纠偏（``）。
2. `completion_calibrator`：多头完课率 LogSumExp 稳定融合（``）、温度缩放降低 ECE 与 OOD 未知学科拒识（``）、逐样本 Batch Invariance（``）。
3. `enrollment_clock_decay`：临近开课倒计时紧迫度曲线与半开报名时段 `[open, close)` 归属判定（``），并将时段快照持久化至 SQLite WAL。
4. `subject_diversity_cap`：学科滑动窗打散配额重排与空正样本/空榜单安全指标评估（``）。
5. `instructor_fatigue_guard`：讲师滚窗曝光疲劳账本与满员班级状态管控，持久化于 SQLite WAL。
6. `cohort_slot_optimizer`：结合实时余量采用 `Decimal` 最大余额法守恒分配冷启新课与常规课槽位（``）。
7. `course_rank_receipt`：编排全链路精排重排、执行名额与配额守恒对账、更新曝光账本并原子写入 JSON 回执。
8. `waitlist_promotion`：班级候补 FIFO 队列与余座入口的开课前退班/补位递补裁定。支持 `IMMEDIATE_PROMOTE`（名额释放即在同一事务内对队首候补生效，默认）与 `HOLD_CONFIRM`（释放保留待确认后再发放）两种裁定策略；`BEGIN IMMEDIATE` 事务 + 条件占座保证并发退补同一名额不补两次；已截止（`now >= close_ts`）或 `CANCELLED/STOPPED/SUSPENDED/CLOSED` 班级不再递补；同号（`idempotency_key` / `Idempotency-Key` / `request_id`）重试返回原回执且不改写队列；每张递补回执带 `sha256` 哈希链并可经 `verify_receipt` / HTTP 核验。

## 快速开始

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 命令行

```bash
# 运行标准样例课表精排与重排
PYTHONPATH=src python3 -m course_feed_ranker.cli demo

# 运行退化边界演练（极端 logit ±400、OOD 未知学科、未来结业泄露、全满员空榜单、batch=1 vs batch=6 一致性）
PYTHONPATH=src python3 -m course_feed_ranker.cli degraded

# 查询班级余量与讲师疲劳账本状态
PYTHONPATH=src python3 -m course_feed_ranker.cli cohort

# 基于自定义请求 JSON 执行精排
PYTHONPATH=src python3 -m course_feed_ranker.cli rank --request sample_data/learner_rank_requests.json

# 查询最近的对账回执
PYTHONPATH=src python3 -m course_feed_ranker.cli receipts --limit 5

# 运行班级候补退班/补位递补裁定演练（即时递补、待确认持有、迟到退班撤销、
# 截止/停开拦截、16 线程并发抢同一席位，输出全部可核验检查项）
PYTHONPATH=src python3 -m course_feed_ranker.cli waitlist
```

### 3. 启动 HTTP 服务

```bash
PYTHONPATH=src python3 -m course_feed_ranker.api
```

默认监听容器内 `8000` 端口（Compose 映射至宿主机 `18211` 端口）：

- `GET /healthz`：健康检查与数据库 WAL 状态
- `GET /routes`：可用路由清单
- `GET /api/v1/cohorts`：查看班级实时余量与报名窗状态
- `GET /api/v1/receipts`：查看对账回执列表
- `POST /api/v1/rank`：提交学员课单执行端到端精排重排
- `POST /api/v1/calibrate`：基于历史样本拟合温度参数并评估 ECE
- `POST /api/v1/cohorts/seats`：更新或核减班级席位库存（`delta_seats` + 可选 `expected_version`），变更后自动对该班候补队列执行 FIFO 递补，响应含 `waitlist_promotion`
- `POST /api/v1/cohorts/status`：切换班级生命周期状态（`OPEN/FULL/CANCELLED/STOPPED/...`），停开后不再递补
- `GET /api/v1/waitlist?cohort_id=`：查看候补队列（稳定序号、当前名次、状态）
- `POST /api/v1/waitlist/join`：加入候补队尾（body 或 `Idempotency-Key` 头传同号）
- `POST /api/v1/waitlist/drop`：开课前退班，原子释放名额并按策略裁定递补（`policy_mode=IMMEDIATE_PROMOTE|HOLD_CONFIRM`）
- `POST /api/v1/waitlist/drop-revoke`：裁定迟到的退班撤销（已签发递补回执不可回滚，按规则恢复或队尾重排）
- `POST /api/v1/waitlist/hold/confirm` / `POST /api/v1/waitlist/hold/cancel` / `POST /api/v1/waitlist/holds/expire`：待确认释放的发放 / 撤销 / 超时清扫（按策略递补或放回余座池）
- `POST /api/v1/waitlist/promote` / `POST /api/v1/waitlist/seat-entry`：补位扫描 / 事务内调座+递补
- `GET /api/v1/waitlist/receipts?cohort_id=`：列出哈希链递补回执
- `GET /api/v1/waitlist/receipts/verify?receipt_id=`：核验回执哈希链与账本状态（无效返回 422）
- `GET /api/v1/waitlist/events` / `GET /api/v1/waitlist/holds`：席位释放事件台账与待确认持有记录

所有写接口均支持 `idempotency_key`（或 `idem_key` / `request_id` / `Idempotency-Key` 头）：同号且参数指纹一致时返回首次原始结果（`replayed: true`），同号不同参数返回 409。

### 4. Docker Compose 部署

```bash
docker compose up --build
curl -s http://127.0.0.1:18211/healthz
```

## 目录说明

- `configs/course_rank_policy.json`：重排权重、温度缩放搜索区间、学科滑动窗配额、讲师疲劳阈值与候补递补裁定策略配置
- `docs/SPEC.md`：数据模型、API 协议、守恒不变量与状态迁移规范（含 M8 候补递补表与裁定协议）
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
- `sample_data/`：课程班级目录、正常请求、讲师曝光记录、校准样本与退化边界场景数据
- `tests/test_waitlist_promotion.py`：候补 FIFO、两种释放裁定、同号幂等、迟到撤销、截止/停开拦截、并发不双补与回执防篡改核验
