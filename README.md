> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Course Feed Ranker (`course_feed_ranker`)

在线课程推荐精排与学科打散开课倒计时重排服务（纯 Python 3.11 标准库后端）。

## 核心定位

围绕在线学习平台的“学员学习意向候选课单”与“班级满员/开课截止时间”约束，完成从先修技能匹配、完课率校准、开课倒计时紧迫度、讲师曝光疲劳、班级名额守恒分配、学科滑动窗打散到跨模块对账回执的全链路精排与重排，输出兼顾完课率预估、学科多样性与临近开课优先的终排课表。

## 架构与模块划分

系统采用严格无环（DAG）的 7 个独立领域子包，跨模块交互仅通过各子包公开的 `contracts.py`、`service.py` 或 `__init__.py` 进行，底层通过 SQLite WAL 账本 `core/cohort_ledger_db.py` 维护班级余量、开课时段与讲师曝光状态的版本演进：

1. `learner_skill_matcher`：学员技能画像与课程先修匹配、严格拦截未来结业事件穿越（``）与历史点击位置偏置 SNIPS 纠偏（``）。
2. `completion_calibrator`：多头完课率 LogSumExp 稳定融合（``）、温度缩放降低 ECE 与 OOD 未知学科拒识（``）、逐样本 Batch Invariance（``）。
3. `enrollment_clock_decay`：临近开课倒计时紧迫度曲线与半开报名时段 `[open, close)` 归属判定（``），并将时段快照持久化至 SQLite WAL。
4. `subject_diversity_cap`：学科滑动窗打散配额重排与空正样本/空榜单安全指标评估（``）。
5. `instructor_fatigue_guard`：讲师滚窗曝光疲劳账本与满员班级状态管控，持久化于 SQLite WAL。
6. `cohort_slot_optimizer`：结合实时余量采用 `Decimal` 最大余额法守恒分配冷启新课与常规课槽位（``）。
7. `course_rank_receipt`：编排全链路精排重排、执行名额与配额守恒对账、更新曝光账本并原子写入 JSON 回执。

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
- `POST /api/v1/cohorts/seats`：更新或核减班级席位库存

### 4. Docker Compose 部署

```bash
docker compose up --build
curl -s http://127.0.0.1:18211/healthz
```

## 目录说明

- `configs/course_rank_policy.json`：重排权重、温度缩放搜索区间、学科滑动窗配额、讲师疲劳阈值配置
- `docs/SPEC.md`：数据模型、API 协议、守恒不变量与状态迁移规范
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
- `sample_data/`：课程班级目录、正常请求、讲师曝光记录、校准样本与退化边界场景数据
