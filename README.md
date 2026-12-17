# Stocking Sheet Sync

12 月 11 日已恢复混表历史搬运。混表老款沿用季节默认截止日；已确认的特殊单据按记录配置日期并在批次中冻结。发布步骤见[运行手册](docs/operations.md)。

下单需求表格填充。由飞书多维表 Webhook 触发，查询需求表中的SKU，读取京东自营源 PostgreSQL 与其他平台数仓销量，按配置填写市场部历史数据和老品公式预估。

同单重搬需要保留已确认起点时，配置 `source.forecast_as_of`；未配置的单据仍取本次搬运日。已确认的零出库日通过 `source.zero_shipment_dates` 按记录、平台和日期隔离，只放行去年后续周期的指定缺日，其他异常继续拦截。日期和例外在填充批次中冻结。公司近30天汇总快照整日不存在时，沿用已有公司及京东出库明细查询同一周期，继续检查明细完整性，不将缺失数据当成零。抖音部拆分的官店、旗舰店、运动店计入人工需求汇总，手填数量和自定义汇总仍保留。

首次交付生成原始备份、处理备份和市场部工作表。首次填充失败时交付原始备份。公司下单源表只读。

同单再次自动触发时，比较源表与上次原始备份的表头、合并区域和商品清单。结构相同保留原链接，不重复建表、查销量或群发通知。结构变化先备份运营表。能安全插行时先在副本演练，再更新原链接。删行、调序或列布局变化时先在隔离副本按商品编码和平台迁移人工需求，只补空白，保留已有的 0 和公式。重新交付卡片说明继续用原链接或改用新链接。映射不唯一、版本变化或写入结果不明确时停止并告警。

自动任务的结果通知先写入应用状态库，再逐人发送。源记录读取失败和后台重试耗尽也会通知失败名单。网络等临时异常由后台持续补发，间隔从一分钟递增到最多一小时。已移出两份名单的接收人停止补发。飞书明确拒投（230013）时结束该条通知并提醒巡检负责人。补发不重跑搬运或填写。已发送标记永久保留，同批次恢复不会重复通知。

消息请求携带稳定的 `uuid`，[飞书消息接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create)仅保证同 uuid 在一小时内至多成功发送一次。接口已接收消息但回执丢失、且恢复超过该窗口时，仍可能重复通知。可单独开启巡检容器，每 5 分钟检查服务和任务，每 15 分钟核对需求收集中的记录。巡检不查询销量、不自动重搬。服务和巡检同机时，整机或网络中断仍需外部可用性监测。

## 启动

本分支启用独立 PostgreSQL 状态库。首次启动前请按[迁移与回退手册](docs/postgres-migration.md)导入原状态并完成回读。旧机仍在运行时只演练，禁止双端接单。

需要 Python 3.12+、uv、独立的 PostgreSQL 状态库，以及飞书、数仓和京东自营源 PostgreSQL 的读取权限。

```bash
uv sync
cp .env.example .env
cp config/config.example.toml config/config.toml
```

填写 `.env` 中的凭证和连接信息，在 `config/config.toml` 中设置来源、目录、通知及运行参数。商品、平台来源、表头和预测规则位于 `config/rules.toml`，日常使用无需修改。

```bash
uv run stocking-sheet-sync serve
```

Docker 启动与 Webhook 接入见 [运行指南](docs/operations.md)。

## 填充开关

根目录 `.env` 提供四个独立开关，示例配置如下：

```dotenv
FILL_OLD_HISTORY_ENABLED=true
FILL_OLD_FORECAST_ENABLED=false
FILL_NEW_HISTORY_ENABLED=true
FILL_NEW_FORECAST_ENABLED=false
```

新品只支持近30天历史。新老品共用同一工作表时按款号执行各自的填充规则；老品历史与预估按开关执行。新品预测暂由运营填写。

## 常用命令

```bash
# 所有子命令及参数
uv run stocking-sheet-sync --help

# 强制创建一个新的搬运填充批次
uv run stocking-sheet-sync rerun --record-id rec_xxx

# 使用相同请求标识恢复该批次
uv run stocking-sheet-sync rerun --record-id rec_xxx --request-id batch_xxx

# 指定链接原地填历史和预测，不通知
uv run stocking-sheet-sync fill --url "https://kocotree.feishu.cn/sheets/表格token" --history --forecast
```

手动操作使用 `rerun`（重新搬运、按配置填充并通知）和 `fill`（指定链接原地填写、不通知）。`fill` 至少选择 `--history` 或 `--forecast`，可同时指定；支持 `--as-of`、`--sheet-id` 和可重复指定的 `--platform`。默认已有不同内容保留并报告，`--overwrite`允许覆盖所选历史或预测已有值，人工需求保留。市场部字段按规则填写，需求汇总公式逐列合计各平台人工需求栏，其他公式保留。`serve`用于启动Webhook服务。各命令使用 `--help` 查看参数。

## 文档

- [架构与流程](docs/architecture.md)
- [业务规则](docs/business-rules.md)
- [配置说明](docs/configuration.md)
- [运行与排错](docs/operations.md)
- [验证与支持边界](docs/verification.md)

## 开发检查

```bash
uv run --group lint ruff check src tests
uv run pytest -q
```

源码按入口、应用服务、领域规则、基础设施分层。测试使用配置模板和外部接口替身，不需要实际凭证，不会写入在线业务表。
