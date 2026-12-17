# 运行与排错

## 平台运行

首次使用 PostgreSQL 版本前先完成[状态迁移与验收](postgres-migration.md)。首次安装由维护者按迁移手册操作，发布工作流只更新运行中的服务。

在平台应用目录使用以下 Bash 命令。后续示例共用此函数。

```bash
stock_sync_compose() {
    docker compose --env-file release.env -f compose.platform.yaml --profile live "$@"
}
stock_sync_compose ps
stock_sync_compose logs --tail 30 stocking-sheet-sync stocking-sheet-monitor
```

### 升级与校验

- 手动运行 CD 时默认仅校验。工作流构建镜像并按摘要拉取，在短时容器内核对配置、消费锁、队列、通知和数据库连接，现有应用与巡检继续运行。
- 手动选中 `deploy` 或推送新版 `v*` 标签才会更新服务。先确认当前分支已使用平台工作流，避免触发旧版本中的发布脚本。部署前应在低峰核对原表、队列和通知，更新后检查公开入口、消费锁及巡检。
- 正式发布保留上一版的 `release.env` 和 `compose.platform.yaml`。若 Compose 启动或健康检查失败，脚本尝试用上一版配置启动同平台的两个服务。人工接管前核对实际容器与日志，禁止直接重启旧机消费者。

单个应用容器内运行一个应用进程，Waitress接收HTTP请求，后台线程串行处理任务，使用独立状态库；服务监听5000端口，Compose通过Traefik提供HTTPS。配置目录默认映射到 `/app/config`。本地开发可运行：

```bash
uv run stocking-sheet-sync serve
```

## Webhook

多维表自动化发送 `POST /webhooks/base-record`，请求头为 `Authorization: Bearer <WEBHOOK_SECRET>` 和 `Content-Type: application/json`。健康检查使用 `GET /healthz`。

```json
{"record_id":"rec_xxx"}
```

成功入队返回HTTP 202，例如 `{"status":"accepted","task_id":"123-0","record_id":"rec_xxx"}`；这是接收确认，最终结果通过原有通知和日志查看。入队失败返回503，可重新触发；相同请求再次入队后，未变更的同单复用原交付，不重复搬运和通知。`/healthz`仅表示Web进程可响应，不代表后台消费和外部依赖均可用。

Webhook 不接受手动批次参数。真实业务自动化由使用者选择测试记录触发，首先交付到测试目录。

## 独立巡检

在 `[notifications]` 配置 `monitor_open_id`，接收人须同时在成功和失败名单。创建与服务用户权限相符的持久目录 `monitor` 后运行 `stock_sync_compose up -d stocking-sheet-monitor`。主服务和巡检需采用同版本镜像。用 `stock_sync_compose logs --tail=10 stocking-sheet-monitor` 查看最近检查。

每 5 分钟核对内网健康接口、应用状态库、消费锁、队列和发给巡检接收人的待发通知。任务或待发结果超过 15 分钟视为积压。每 15 分钟只查询符合条件的记录状态和表格链接，按原专供排除规则对照交付收据，检查缺失链接和未交付。连续两次发现同一问题才通知，恢复后通知一次。接收人身份不随业务卡片扩散。

巡检只读，不重新计算或补单。已交付后同链接内容变更仍需要 Webhook 触发。巡检本身、整机或外网全部不可用时，需要主机外部监测。

## 本地Webhook测试

在项目目录运行 `uv run stocking-sheet-sync serve`，同一个终端查看接收与处理日志。另开终端发送请求，替换记录ID：

```bash
uv run python - <<'PYTHON'
import httpx
from stocking_sheet_sync.settings import load_config

config = load_config()
response = httpx.post(
    "http://127.0.0.1:5000/webhooks/base-record",
    headers={"Authorization": f"Bearer {config.webhook_secret}"},
    json={"record_id": "rec_测试记录ID"},
    timeout=30,
)
print(response.status_code, response.text)
PYTHON
```

202表示入队成功。任务实际执行复制、填充和配置中的通知；测试时使用测试目录和接收人。同单自动重触发会比较原始结构，未变时返回原链接。测试首次搬运需使用独立测试记录。按Ctrl+C停止服务，等待当前任务结束。

## 手动重搬

```bash
stock_sync_compose exec stocking-sheet-sync /app/.venv/bin/stocking-sheet-sync rerun --record-id rec_xxx
```

命令输出 `request_id`。同一次操作遇到中断或失败，用同一标识恢复：

```bash
stock_sync_compose exec stocking-sheet-sync /app/.venv/bin/stocking-sheet-sync rerun --record-id rec_xxx --request-id batch_xxx
```

手动 `rerun` 保留独立新建交付的语义，省略标识会创建新批次。日常同单结构更新用自动触发，手动强制重搬不走自动继承流程。

## 指定表格原地填充

```bash
# 只填历史
stock_sync_compose exec stocking-sheet-sync /app/.venv/bin/stocking-sheet-sync fill --url "https://kocotree.feishu.cn/sheets/表格token" --history
# 只填预测
stock_sync_compose exec stocking-sheet-sync /app/.venv/bin/stocking-sheet-sync fill --url "https://kocotree.feishu.cn/sheets/表格token" --forecast
# 同时填写
stock_sync_compose exec stocking-sheet-sync /app/.venv/bin/stocking-sheet-sync fill --url "https://kocotree.feishu.cn/sheets/表格token" --history --forecast
```

直接修改指定表格，不复制、不通知；只操作市场部字段，保留已有不同内容和公式。`--platform` 支持平台ID或完整中文名称，可重复指定；省略为全部平台。平台ID为 `jd_self`、`jd_pop`、`pdd`、`vip`、`tmall_supermarket`。`--overwrite` 允许覆盖所选历史/预测单元格已有值，原公式、人工需求和其他平台数据保持不变；来源不足时仍跳过，不以0覆盖。

```bash
stock_sync_compose exec stocking-sheet-sync /app/.venv/bin/stocking-sheet-sync fill --url "表格链接" --history --forecast --platform pdd --platform vip --overwrite
```

命令参数决定填充项目，不受自动流程的新老品开关影响；新品预测仍未支持。默认采用上海当天日期，可用 `--as-of YYYY-MM-DD` 指定基准日。通过链接的 `sheet` 参数或 `--sheet-id` 选择工作表，否则自动识别唯一的下单工作表。

同一页签混放新老款时按款处理。新品只补近 30 天历史，老款默认沿用季节规则。特殊单据使用 `--forecast-deadline YYYY-MM-DD` 指定已确认的截止日，包含当天；自动流程使用 `source.forecast_deadlines` 按源记录ID配置，并将日期冻结到FillState。补填旧单要沿用旧批次基准日。已有不同周期的历史保留原日期和数量，该周期及依赖预估阻断；`--overwrite` 不用于将不同周期混为一列。

明细表某平台无出库记录日目前仍保留待核对。DWD整表刷新成功不能证明其上游API已完整取数；未取得上游完成凭据前，不自动把缺记录日认定为零。排查应由数据链路的实际加载证据完成，不能让业务人员批准统一补零。

飞书批量写入API不提供请求版本条件，当前写前回读与POST之间仍有并发窗口。自动流程仅填写处理备份，再生成交付副本；不要与人工同时编辑处理备份。对已有协作表执行手动fill时，应先安排停止并行编辑。应用状态库锁只能协调本程序，不能锁住人的浏览器编辑；不能宣称完全防止并发人工覆盖。

已明确的目标页签可按源记录配置 `source.sheet_ids`，同样随批次冻结；未配置且存在多个合格页签时仍停止选择。原表中“下单数量”主页面的明确ID可用于该单据，不能推广为所有表默认选择第一个页签。

与后台任务共用运行锁，忙碌时退出码为3；完成为0，部分完成或待核对为2，执行异常为1。成功回读后清理临时文件，未完成报告按容量上限保留。来源缺少所需日期时对应平台保持待核对，不替换统计日期。

CLI包含 `serve`、`rerun`、`fill` 三个入口；`serve`用于容器启动服务，日常手动操作使用后两者。通过 `命令 --help` 查看参数。

## 常见结果

- 已完成：交付填写后的处理备份。
- 填充降级：交付原始备份，处理备份保留现场，查看原因和阶段状态。
- 已搬运：同一任务恢复时复用该批次交付链接。
- 忙碌：等待运行中的任务结束；重搬使用相同请求标识。
- 结果未确认：先核对实际文件与应用状态库阶段占位，不直接删除状态重试。
- 新品预测规则未实现：不套用老品公式，按新品历史开关处理。

## 权限与排查

数据应用需要读取多维表、源表、复制目录，并具备电子表格读取、编辑和导出权限。通知接收人的open_id必须属于消息应用身份，且在可用范围内。

INFO日志显示任务开始、复制结果、填充失败原因和最终交付链接；填充失败时明确标记交付未填充原表。`runtime.log_level = "DEBUG"` 可查看队列、锁续期、规则加载和阶段状态等排查细节。验证通过且交付完成后删除本次临时目录；失败或降级的现场按100个文件和1 GiB上限保留。日志独立保留，长期证据以飞书原始/处理备份为准。

后台串行执行，运行锁默认300秒，每100秒自动续期。后台连接异常自动重试；容器进程退出后由Docker重启，未确认任务优先恢复。容器停止时后台线程最多等待300秒完成当前任务，Compose停止宽限期为330秒；超时终止留下的未确认任务在启动后恢复，结果未知的写入仍按原有占位规则核验。

执行失败默认最多3次、间隔10秒，锁忙等待不消耗次数。终态任务结果保留7天，业务去重永久保存。定期备份状态库，禁止清空未完成队列。手动 `rerun` 仍直接执行并等待结果，与后台线程共享业务运行锁。


## 日志保留

控制台和 `logs/app.log` 同步输出日志。每个任务用开始、结束分隔，记录批次标识和总耗时；INFO保留业务进度及异常，DEBUG提供逐SKU、字段映射和接口细节。

每个日志文件达到10 MiB后滚动，保留5份旧文件（`app.log.1` 至 `app.log.5`）。服务器目录映射为 `./logs:/app/logs`，容器重建后仍可查看。

```bash
tail -f logs/app.log
```


## 结果通知

卡片保留原始记录链接、历史与预测状态，以及一个结果表格按钮；正文各行连续排列。原始记录、历史数据和预测各占一行，标题加粗；未完成原因在状态下方以灰色小字显示，按钮位于卡片最底部，每个平台原因单独一行，不展示备份和文件夹链接。

- 全部完成：历史显示已填充、预测显示已计算。
- 部分完成：显示全部完成的平台数；同一平台包含多个款式时，所有款式完成才计入该数。
- 预测留空：去年同期近30天销量低于配置阈值或公司近30天销量不可用时，保留原内容，并说明对应平台和款式。
- 开关关闭：显示未开启；新品预测不支持时明确说明。
- 填充降级：显示仅搬运完成，说明交付的是未填充原表。
- 搬运失败：显示失败原因；没有结果链接时按钮指向原始记录。
- 手动通知未提供填充结果：显示未核验，不推断填写成功。

已交付的结果和部分完成通知发给 `notifications.open_ids`。未能填充、仍交付原表时同时通知常规名单和 `notifications.failure_open_ids`，相同接收标识只发一次。无法交付的失败发给异常名单。接收人须在消息应用的可用范围内。

平台摘要随批次和填充状态保存，恢复任务不依赖本地临时报告。自动填充和手动fill按款式、平台及历史指标隔离：某款某个历史周期来源不可用时，该指标留空，可用历史和其他款继续填写；已有历史冲突时保护该款该平台对应指标并跳过预测。预测依赖完整历史，单独判断是否填写。合计按实际保留和写入的数量核验，卡片显示部分完成及具体原因。部分平台异常的临时报告按容量上限保留。商品身份、共享表格结构异常或写入核验失败时，整份表降级为仅搬运；全部平台不可用时同样降级。

### 通知原因展示

通知按平台分行，同类原因合并，说明未填历史、未预测或来源兜底等结果。涉及少量款式时显示款号，款式较多时显示数量。全公司出库问题单独展示。通知原因使用小字，结果按钮置于底部；SKU、日期、单元格和外部接口异常明细保留在日志及核对报告中。

只读数据库查询遇到1064、1205、1213、2006、2013错误时，关闭连接后等待0.2秒并重连重试一次；其他错误直接返回。两次均失败时保留错误码并隔离受影响数据，权限类错误不重试。通知只有明确权限错误才显示“没有访问权限”，通用检查建议不视为权限不足。

## 专供表筛选

`config/rules.toml` 的 `[source_filter].exclusive_title_keywords` 配置其他平台专供标题关键词，默认包含“抖音专供”“天猫专供”“淘宝专供”“渠道专供”。每项按平台名与“专供”分别匹配，标题同时包含两者即命中，位置和顺序不限，例如“抖音27年速干t专供款备料需求”和“专供款-淘宝”。标题命中时，自动搬运和手动 `rerun` 在复制前跳过，不创建备份、不交付、不发送搬运通知，日志记录原因。表内是否保留市场部表头不影响标题筛选。`fill` 对用户指定的表格仍按原有规则执行。

### 布局核验范围

布局核验覆盖原内容、公式、单元格样式、合并区域、隐藏状态和冻结设置。列宽及默认列宽属性不参与核验。

### 商品款号识别

销量按商品编码（69码）精确查询。规范KQ款号须与商品主数据一致；款号为空或不规范时，程序通过69开头的13位商品编码查询唯一主数据，核对商品名称、规格后取得真实KQ款号，用于新老款判断、季节和预测分组。无法唯一匹配或身份冲突时停止该商品的填充。自动搬运和 `fill` 共用规则，表内运营填写的款号原样保留。
