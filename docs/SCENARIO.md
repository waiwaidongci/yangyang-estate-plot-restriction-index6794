# 公墓迁葬施工地块封闭范围的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`route-cemetery-access` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-plot-survey` | `packet`、`accepted`、`rejected` |
| 2 | `show-source-rejections` | `next_position`、`rejected` |
| 3 | `publish-plot-map` | `version` |
| 4 | `route-cemetery-access` | `outcome`、`match_ids` |
| 5 | `capture-field-route` | `case`、`created` |
| 6 | `flag-evidence` | `incident_sequence` |
| 7 | `route-cemetery-access` | `outcome` |
| 8 | `replay-observation` | `result_changed`、`live_outcome` |
| 9 | `review-observation` | HTTP 409 |
| 10 | `clear-evidence` | `incident_sequence` |
| 11 | `stage-plot-survey` | `packet`、`accepted`、`rejected` |
| 12 | `publish-plot-map` | `version` |
| 13 | `route-cemetery-access` | `outcome`、`match_ids` |
| 14 | `restore-plot-map` | `version`、`restored_from` |
| 15 | `route-cemetery-access` | `outcome`、`match_ids` |
| 16 | `review-observation` | `verdict`、`ordinal` |
| 17 | `collect-closure-impact` | `route_count`、`version`、`stale` |
| 18 | `collect-closure-impact`（同批重试） | 不新增记录、里程不变 |
| 19 | `read-closure-impact-route` | 受阻/可通行/总长毫米、处置、分档 |
| 20 | `list-closure-impact-batches` | 批次列表与游标 |
