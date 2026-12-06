# 场刊查场：刊期归属、录齐闸门与整期勘误

社员拿旧场刊来查“今天某片名是哪部片、有没有场”。系统在既有 SQLite（WAL）库中新增
`program_*` 表与 `app/programs.py`（`ProgramService`），不影响候补席位与目录检索流程。

## 业务规则与落地

| 题面规则 | 系统行为 |
|---|---|
| 《潮声》春刊指甲片、夏刊指乙片；今天只有乙片在放 | 归属按 `(刊期, 片名)` 存储；今日场次按 `日期 + 影片` 查询。春刊查《潮声》→ 甲片 0 场，结果 `status=no_screening`，`answer` 含“甲片无场”；夏刊 → 乙片 2 场，`status=screening` |
| 报春刊就答甲片无场 | 查询带 `issue` 时严格读取该刊期**当前生效版本**的归属快照，再查当日场次；不参考其他刊期，也不受其他刊期录齐与否影响 |
| 只报片名要先分清是哪部 | 不带 `issue` 的查询汇总各期生效归属：归属影片不止一种 → `status=clarification, reason=ambiguous_attribution`，返回各期选项与当日有无场次，`question` 要求补报刊期 |
| 各期场刊先登记再寄来；晚到的旧刊记录照刊期认片 | 每条归属都带显式 `issue`（支持 `spring/春刊` 等别名）。写入顺序只影响自增 `sequence`，不决定归属；后登记的春刊不会覆盖夏刊，查询永远按记录自带刊期认片 |
| 春刊还没录齐时，别把夏刊唯一的命中当定论 | 刊期录齐 = 显式封期 `complete=1`，或登记条目覆盖 `expected_titles` 清单。片名查询时，若存在“未录齐且可能包含该片名”的刊期（清单为空或含该片名），即使只有夏刊一个命中，也返回 `clarification, reason=registration_incomplete`，`conclusive=false` |
| 拿夏刊的人照常查 | 带 `issue=夏刊` 的查询只看夏刊快照与当日场次，春刊未录齐不拦截（见 `test_summer_holder_queries_normally_while_spring_incomplete`） |
| 整期勘误换到一半若中断，保留旧版查询结果 | 勘误先把更正后整期映射写成**新版本快照**（`program_issue_versions`），切换进度只记在 `program_swaps`；查询始终读 `program_issue_active.version` 指针。`step` 推进或 `interrupt` 后指针不动，查询仍返回旧归属 |
| 换完后每个片名都按更正后的归属找场 | `complete` 在单个写事务内替换台账条目、原子推进生效指针、置切换完成；此后该期所有片名查询都走新快照。若更正后各期归属一致且全部录齐，只报片名也可直接定论 |

## 查询输入输出

`POST /v1/programs/query` 或 `python3 -m app programs-query <json>`：

```json
{ "issue": "春刊", "title": "《潮声》", "date": "2026-12-06" }
```

- `issue` 可省略（只报片名模式）；接受 `spring/春/春刊/春季刊` 与 `summer/夏/夏刊/夏刊` 等别名，也接受自定义刊期代码。
- `title` 会去除 `《》` 等括号与空白。
- `date` 为 `YYYY-MM-DD`，缺省取当天；测试与样例固定用 `2026-12-06`。

结果状态：

- `screening`：归属确定且当日有场，含 `film` 与 `sessions`（`start` 为 `HH:MM`、`hall`）。
- `no_screening`：归属确定但当日无场（春刊《潮声》→甲片即此态）。
- `clarification`：`reason` 为 `ambiguous_attribution`（跨期归属冲突）或
  `registration_incomplete`（有刊期未录齐），带 `options`、`pending_issues`、`question`。
- `entry_not_registered`：指明刊期但该期尚无此片名记录。
- `no_record`：所有可能覆盖该片名的刊期均录齐却无记录。

## 登记与勘误操作

CLI 均为 JSON 入参（文件路径或 `-` 标准输入）；HTTP 变更走
`/v1/programs/<register|schedule|complete|swap|seed>`，需要 editor/publisher 角色，
`/v1/programs/query` 与 `GET /v1/programs/status` 对 viewer 开放。

```sh
# 标准基线：春刊《潮声》→甲片、夏刊《潮声》→乙片，当日仅乙片两场
python3 -m app --db /tmp/prog.sqlite3 programs-seed --date 2026-12-06

# 三类查询
python3 -m app --db /tmp/prog.sqlite3 --role viewer programs-query examples/program-query-spring.json
python3 -m app --db /tmp/prog.sqlite3 --role viewer programs-query examples/program-query-summer.json
python3 -m app --db /tmp/prog.sqlite3 --role viewer programs-query examples/program-query-title.json

# 叙事自检（临时库演练全部规则，输出逐步 pass/fail）
python3 -m app programs-demo
```

登记刊期与归属（可一次声明 `expected_titles` 清单；重复登记按刊期合并，保留未给出的清单）：

```json
{
  "issue": {"code": "spring", "label": "春刊", "order": 1,
            "expected_titles": ["潮声", "春讯"]},
  "entries": [{"title": "《潮声》", "film": "甲片"},
              {"title": "春讯", "film": "甲片"}]
}
```

整期勘误生命周期（`programs-swap` 的 JSON `action`，或 CLI `--action`）：

1. `stage`：提交更正后的完整 `mapping`（或在现映射上给 `corrections`、可 `remove`），
   生成新快照与 `swap_id`，生效指针不变；同一刊期同时只允许一个未结束切换。
2. `step`：推进迁移进度（仅进度计数，查询仍读旧版）。
3. `interrupt`：标记中断，旧版结果继续服务；`resume` 可继续。
4. `complete`：校验快照校验和后，在一个事务内整期替换台账并原子切换指针。
5. `abort`：放弃切换，旧版保持生效。

带 `--key`（CLI）或 `Idempotency-Key`（HTTP）的变更复用 `requests` 回执：同键同内容
读回原结果，同键不同内容返回 409。所有动作写入主 `journal`，可经 `/v1/audit` 复核。

Python 直连：

```python
from app.db import Store
from app.programs import ProgramService

guide = ProgramService(Store("/tmp/prog.sqlite3"))
guide.seed_scenario(day="2026-12-06")
guide.query({"issue": "春刊", "title": "潮声", "date": "2026-12-06"})
```

规则验收见 `tests/test_programs.py`（26 个用例，含 CLI 子进程与 HTTP 角色用例）；
`python3 -m app programs-demo` 是不依赖测试框架的端到端规则演练。
