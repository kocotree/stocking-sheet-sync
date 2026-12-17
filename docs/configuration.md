# 配置说明

运行目录为项目根目录。运行配置读取 `config/config.toml`，模板为 `config/config.example.toml`；业务规则独立存放在同目录的 `rules.toml`，由项目维护并随代码版本提交。`.env` 与实际配置不提交，也不进入Docker镜像。

## 环境变量

| 配置 | 用途 |
| --- | --- |
| `FEISHU_DATA_APP_ID`、`FEISHU_DATA_APP_SECRET` | 读取多维表、复制与填充表格的数据应用 |
| `FEISHU_MESSAGE_APP_ID`、`FEISHU_MESSAGE_APP_SECRET` | 发送通知的消息应用 |
| `WEBHOOK_SECRET` | Webhook Bearer认证 |
| `STATE_DATABASE_URL` | 非平台环境的独立应用库，禁止复用京东源 |
| `STOCK_SYNC_PLATFORM=1` | 由平台 Compose 设置。以下三个连接只读平台配置，缺失时拒绝回退到旧凭据 |
| `DATABASE_URL` | 状态库运行角色，6432 事务池，含 verify 验收 |
| `MIGRATION_DATABASE_URL` | 仅迁移工具使用，5432 直连，业务容器覆盖为空 |
| `DATABASE_URL_DATA_WAREHOUSE_RPA` | 京东只读事务，6432，仅当前和归档明细两表，平台模式取代 PG_* |
| `WAREHOUSE_HOST`、`WAREHOUSE_PORT`、`WAREHOUSE_DATABASE` | 数仓地址、端口和库名 |
| `WAREHOUSE_USER`、`WAREHOUSE_PASSWORD` | 数仓只读凭证 |
| `WAREHOUSE_CONNECT_TIMEOUT`、`WAREHOUSE_READ_TIMEOUT` | 数仓连接和读取超时 |
| `PG_HOST`、`PG_PORT`、`RPA_PG_DB_NAME` | 京东自营源 PostgreSQL 地址、端口和库名 |
| `PG_USER`、`PG_PASSWORD` | 京东自营源 PostgreSQL 只读凭证 |

数据库凭证仅从当前项目 `.env` 与环境变量读取，环境变量优先。

## 四项填充开关

| 环境变量 | 作用 | 模板值 |
| --- | --- | --- |
| `FILL_OLD_HISTORY_ENABLED` | 老品历史销量 | true |
| `FILL_OLD_FORECAST_ENABLED` | 老品公式预测 | false |
| `FILL_NEW_HISTORY_ENABLED` | 新品近30天 | true |
| `FILL_NEW_FORECAST_ENABLED` | 新品预测，当前规则未实现 | false |

缺省开关为false，接受true/false、1/0、yes/no、on/off，非法值拒绝启动。

老品仅历史开启时填近30天；仅预测开启时读取历史作为输入、只填预测；同时开启时填当前30天、去年同期30天、去年后续周期和预测。新品历史独立控制，新品预测关闭时跳过；开启时标记规则未实现，历史仍可交付。

兼容 `FILL_HISTORY_ENABLED` 和 `FILL_FORECAST_ENABLED` 两个老品别名；显式 `FILL_OLD_*` 优先。每次Webhook触发创建新批次并读取当前开关；同一任务恢复沿用该批次开关。

## TOML分区

`config.toml` 保存日常维护的运行设置，`rules.toml` 保存由项目维护的业务规则。

| 分区 | 内容 |
| --- | --- |
| `feishu` | 飞书接口地址 |
| `source` | 多维表、表格链接字段、触发记录筛选条件 |
| `target` | 备份目录、交付目录、命名前缀 |
| `notifications` | 成功与失败通知接收人 |
| `state` | key_prefix 沿用旧去重命名空间 |
| `web` | 对外HTTPS地址 |
| `runtime` | 超时、重试、锁、日志与临时文件策略 |

以下分区位于 `rules.toml`：

| 分区 | 内容 |
| --- | --- |
| `catalog` | 唯一商品主数据来源、字段与筛选 |
| `matching` | SKU、款号、名称、规格的表头别名 |
| `sheet` | 市场部结构、新老品年份、平台顺序、预估表头 |
| `forecast` | 季节截止日、兜底阈值、公司销量列识别；`growth_multiplier_cap` 为同比倍率上限，默认1.5 |
| `company_sales` | 全公司近30天ADS、指定周期DWD与店铺分组、京东来源 |
| `platforms.<平台>` | 数据表、连接来源、字段、筛选、去重键、表头别名与布局 |

京东平台还包含 `daily_fields`、`rolling_fields` 和业务日期偏移。平台来源与表头在同一平台分区维护，商品主数据只配置一处。

## 后台任务

以下字段位于 `config.toml` 的 `[runtime]`，均为正整数：

| 字段 | 默认值 | 作用 |
| --- | --- | --- |
| `queue_max_attempts` | 3 | 后台任务最大执行次数，锁忙不计次数 |
| `queue_retry_delay_seconds` | 10 | 执行失败或锁忙后的等待秒数 |
| `queue_result_ttl_seconds` | 604800 | 已结束任务结果保留秒数，默认7天 |

排队和执行中的任务没有过期时间；业务去重记录永久保存。HTTP服务与后台线程共用独立状态库和配置，在同一进程内运行。

## 文件目录与清理

当前本地测试配置：

- 备份：`T9vzf7RRUlvgGBdMvmjcC1IPnnb`。
- 交付测试：`TaT1fz5PMl5fjMdpWxGc5PN0nQh`。

实际目录以运行环境的配置为准。示例文件使用占位值，不包含生产凭证。

```toml
[runtime]
fill_report_dir = "artifacts/fill"
temp_max_files = 100
temp_max_bytes = 1073741824
```

验证通过且交付完成后，立即删除本次批次临时目录。失败或降级时保留现场。每次任务结束后，对剩余Excel、JSON、CSV等文件执行容量清理；按修改时间从旧到新删除，直到同时满足100个文件和1 GiB上限。不跟随符号链接，不删除飞书备份或应用状态库状态。被清理的本地报告不能继续作为审阅证据。独立诊断命令指定的其他输出目录由使用者管理。

## Docker目录映射

```yaml
volumes:
  - ./config:/app/config:ro
  - ./artifacts:/app/artifacts
  - ./logs:/app/logs
```

宿主机映射的配置目录需要同时包含 `config.toml` 和随项目提供的 `rules.toml`。无需额外配置目录环境变量。宿主机 `.env` 通过Compose的 `env_file` 注入，修改后需重新创建容器。

全公司自动出库使用 `rules.toml` 中的 `company_sales`：配置 `summary.table`、`summary.fields` 下的SKU/日期/数量字段，以及复用的 `jd_platform` 京东平台标识。宿主机映射的规则文件需要包含此配置。

`company_sales.summary` 定义近30天ADS来源；`company_sales.shops` 和 `company_sales.detail` 定义指定周期的店铺公司分组与DWD来源。三部分同时保留。指定周期读取店铺分组表需要飞书应用的多维表读取权限。
