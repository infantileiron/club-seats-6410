# 晚汀独立影院·电影社候补席位

晚汀电影社把临时退回的座位按入队时间、社员近期偏好和片目去重交给下一位合适会员。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `WT-Q01`。异常样例结果为空或需澄清。

## 业务流程

- 15:00 场务录入三个放映厅仍可分配的座位、片目和开场分钟。
- 15:10 社员申报最多两人、无障碍要求与可到场时段。
- 15:20 系统优先使用较早候补记录，并按社员近期到场偏好平衡相近入队单。
- 15:25 同片已看过或已锁其他场次的社员跳过本次推荐。
- 16:00 场务留出一个限时席位，发给候补社员本人确认。
- 16:15 超时席位恢复，剧场交班单核验已认领人数与可分配余量。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
