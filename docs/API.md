# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 封闭影响里程统计

| 动作 | 作用 |
| --- | --- |
| `collect-closure-impact` | 按批统计多条路线的受阻里程、可通行里程、处置和归属，可重放 |
| `read-closure-impact` | 分页回读一个批次的每条路线统计 |
| `read-closure-impact-route` | 回读单条路线统计及其逐段封闭归属 |
| `list-closure-impact-batches` | 分页列出统计批次 |

`collect-closure-impact` 接收 `batch` 标识和 1–1500 条 `routes`，每条路线可带
`ref`（缺省按位置生成）、`plot` 与 `route`。里程沿路线弧长度量，先把每个封闭多边形
实际覆盖的弧长区间求并再求和，因此多记共线折点不改变里程，重叠封闭对同一段路只计一次；
各封闭记录自身覆盖的长度仍逐条保存在归属中，可单独回读，彼此允许重叠。

长度同时返回整数毫米（`*_mm`）和三位小数米（`*_metres`）。受阻里程与可通行里程
按毫米精确相加等于路线总长。处置 `disposition` 取值：`pass_clear`、`reroute_required`、
`hold_evidence`、`survey_review`、`topology_review`、`plot_unpublished`。擦边接触
封闭边仍判 `reroute_required`，只是受阻里程为零。加巡分档 `patrol_tier` 按受阻里程
分为 `no_patrol`（0）、`tier_1`（0–50 米）、`tier_2`（50–200 米）、`tier_3`（200 米以上）。

批次记录写入时的图则版次和事故水位。回读时若图则已改版或事故水位变化，`stale`
置为真并在 `stale_reasons` 给出 `publication_changed`、`incident_changed`；旧统计的
里程与处置保持冻结不被改写。同一 `batch` 重试相同路线不新增记录、不改里程；绑定不同
路线返回 409 `impact_batch_reused`。该动作支持 Idempotency-Key 重放。

1500 条路线的批量统计 P95 不超过 350 毫秒，进程峰值内存不超过 80 MiB。性能契约通过
`RUN_PERF=1 python -m unittest tests.test_impact_performance` 运行。
