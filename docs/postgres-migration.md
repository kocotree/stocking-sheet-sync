# 下单需求状态迁移与回退

本版本兼容 12 月 12 日的生产基线 `16fd078` 及其通知修复版 `170728b`。运行时只使用现有的 psycopg 驱动。导出脚本只在旧镜像中执行。新版本保留离线导入与核验入口供切换和回退演练使用，常驻服务不加载迁移工具。旧镜像用于只读导出，旧服务继续运行期间只可演练。本文的切换步骤留给正式迁移窗口。

## 平台切换

平台目录为 `/opt/apps/stock-sync`。使用 `compose.platform.yaml`，原机仍用原 Compose。平台管理 `.env.platform`，不要编辑。应用 `.env` 仅含飞书、Webhook、数仓和填充开关，使用原值，每行一个键值对。两者均以 raw 模式读取。业务容器不使用迁移凭据。状态库和京东库经 6432 事务池访问，每次用事务级超时，禁止会话级设置。京东查询事务首先设为只读。仅迁移工具能用 5432 直连应用库。

1. 核实 `release.env` 锁定已验证的镜像、配置摘要正确、报告和目录权限完整。所有服务都需要显式选择。下面是新机命令，使用 Bash。在旧机在线期间，只能将在线演练快照传给 rehearse。不要在新机启动业务或巡检。
2. 和平台约定只切该子域名。记录停写前飞书待处理记录，暂停入口和人工触发，核实旧队列为空且无搬运锁。旧机执行 `docker compose --profile monitoring stop stocking-sheet-monitor stocking-sheet-sync`，确认旧机停写，再按后文正式导出。增量核对 `artifacts/fill`、配置及 `monitor/alerts.json`。原有 Redis 和回退镜像保留。
3. 受控传输并核对正式快照摘要。在新机执行以下各步，每步检查返回值、批次和通知数量。已撤销记录应原样导入并排除补发。不要用 init-empty。遇到 superseded 时按后文核对，不自动放行。

```bash
set -euo pipefail
cd /opt/apps/stock-sync
dc=(docker compose --env-file release.env -f compose.platform.yaml)
"${dc[@]}" --profile '*' config -q
"${dc[@]}" run --rm --no-deps -T migrate rehearse < "$PRIVATE_DIR/cutover.json"
"${dc[@]}" run --rm --no-deps -T migrate apply < "$PRIVATE_DIR/cutover.json"
"${dc[@]}" run --rm --no-deps -T check -m stocking_sheet_sync.entrypoints.migrate verify < "$PRIVATE_DIR/cutover.json"
```

4. 通过验收且确认只有新机可写后，执行 `"${dc[@]}" --profile live up -d --wait --pull never`。主服务健康后才启动巡检。检查公共证书、指定新 IP 的 /healthz、消费锁、待发状态、原表绑定与巡检。再通知平台仅修改本服务 A 记录，等待解析生效。恢复入口，逐条核对窗口内飞书变更和回执。不要重放已完成的单。
5. 若回退，先执行 `"${dc[@]}" --profile live stop`。按后文判断有无新写入，必要时同步回退域名。停写后的快照仅按受控备份流程保管。
6. 本分支发布流程仅用于切换后的升级。通过平台的部署密钥及主机指纹将候选配置放入 `.candidate`，按 GHCR 摘要拉取镜像，检查应用已运行、状态库已安装且空闲，默认手动运行仅预检，显式选择发布或推送新版标签才更新两项服务。服务器需有镜像拉取权限。前一版本清单存放在 `.previous`。CD 不执行正式迁移，也不清理其他项目的镜像。旧工作流可能触发旧服务器部署，切换前不要发布标签。

## 非平台环境准备

- 使用 UTF8 编码的独立库 `stocking_sheet_sync`，从部署环境注入 `STATE_DATABASE_URL`，包含明确库名和连接凭证。京东的 `PG_*` 和 `RPA_PG_DB_NAME` 继续只读，数仓连接不变。应用库使用受控的专用 schema 和一致的 search_path。导入角色需要建表权限，运行角色需要表的读写和自增序列权限。建议使用直接连接，支持设置语句和锁等待超时。连接池代理需先验证启动参数兼容性。
- 沿用原配置的 `key_prefix`。新模板使用 `[state]`，现有 `[redis]` 可沿用其前缀，应用不读取旧连接。离线工具只读取当前目录的 `config/config.toml` 和进程环境变量，凭证请通过环境注入。启动时只校验已安装版本及命名空间，不自动建表。仅全新空白开发环境可执行 `python -m stocking_sheet_sync.entrypoints.migrate init-empty --new-environment`。生产升级严禁以空库接单。
- 保留正在运行的旧镜像摘要、旧配置、Redis 备份、报告与巡检卷。为新环境固定审核通过的镜像摘要，沿用原配置、规则、报告、日志和巡检文件路径，确保应用用户可访问。旧分支发布会更新 latest 并触发旧机部署，切换前不要发版或触发 CD。
- 快照含业务链接及消息正文。仅在受控目录用 `umask 077` 生成，传输后核对 SHA-256，禁止提交仓库、分享或输出正文。演练与正式导出均须检查退出码。

## 在线只读演练

旧机项目目录可访问导出脚本时运行以下命令。脚本从旧容器读取配置，要求 Redis 7 及以上。遇到活动搬运、两次读取结果不同或异常过期记录时停止。仅排除临时锁和单独的 acceptance 验收子空间。

```bash
umask 077
docker exec -i stocking-sheet-sync /app/.venv/bin/python -B - --rehearse \
  < scripts/export_redis.py > "$PRIVATE_DIR/rehearsal.json"
```

在新版本的隔离环境运行，指定空的测试库。演练在同一事务内建表、导入、逐条比对并检查收据，结束时回滚。演练快照禁止正式导入。

```bash
python -m stocking_sheet_sync.entrypoints.migrate rehearse < "$PRIVATE_DIR/rehearsal.json"
```

核对批次、绑定、通知、排队和历史结果数量。copying 表示旧占位，禁止自动清除。superseded 表示未发卡片包含已由工作表绑定替换的旧链接。默认阻止正式导入。先核对旧卡片及接收人，确认需暂缓这类卡片后才在演练、apply 和 verify 中都加 `--hold-superseded`。该选项保留正文、原状态、身份和回执信息，标记 held，不自动发旧链接。其他待发卡片按原定时间恢复。接收人权限需另行处理。

演练结果中的 `superseded_keys` 用于定位卡片，`held` 是本次明确暂缓的数量。导入前由获授权人员在受控终端按编号核对快照，导入后可用以下参数化查询复核，避免把收件人或正文发到公共日志。

```sql
SELECT body::jsonb->>'recipient' AS recipient, body::jsonb->>'status' AS status
FROM ss_records WHERE key = $1 AND key LIKE '%:notifications:outbox:%';
```

暂缓的卡片用于留档，巡检不把它计入待发积压。核对当前工作表、收件人和消息回执后，如确需通知，经确认后只向未收到消息的人单独发送有效链接并记录处理结果。不要把旧卡片直接改回待发，也不要触发整单重搬。

## 正式停写与验收

1. 暂停 Webhook 入口并记录期间的变更，停止手动任务。等待当前任务完成，停止旧服务及巡检，确认没有其他写入端。保留原 Redis 不变。使用此前固定的旧镜像临时运行导出，不启动服务。下例要求原 Compose 仍指向已核实的旧镜像。
2. 将正式快照安全传到目标环境，核对校验值。在新容器中使用已配置的应用库，先演练，再导入并用运行账号执行 verify。该命令先比对快照，再对锁、收据和队列执行临时写入、更新与删除，最后回滚整个验收事务。不会留下任务，自增序号可能跳号。若权限不足，请先核实运行账号的授权再重新验收。重复 apply 会拒绝覆盖，若导入时连接中断先用 verify 判断提交情况。失败时保持停写，禁止清表绕过校验。

```bash
umask 077
docker compose run --rm --no-deps -T --entrypoint /app/.venv/bin/python \
  stocking-sheet-sync -B - < scripts/export_redis.py > "$PRIVATE_DIR/cutover.json"
# 在新环境中执行
python -m stocking_sheet_sync.entrypoints.migrate rehearse < "$PRIVATE_DIR/cutover.json"
python -m stocking_sheet_sync.entrypoints.migrate apply < "$PRIVATE_DIR/cutover.json"
python -m stocking_sheet_sync.entrypoints.migrate verify < "$PRIVATE_DIR/cutover.json"
```

3. 核对所有任务 ID、原始入队时间、剩余重试、原过期时间、交付步骤、工作表绑定和消息状态。确认雨具单绑定仍指向原工作表。若有未完成任务或待发通知，启动消费者会自动恢复。正式启动前完成回退决策。
4. 先开新服务再开巡检，检查 /healthz、消费锁、队列进度和独立巡检日志。确认旧机停写后恢复入口，逐笔核对停写期间的需求。健康接口仅表示 HTTP 进程可达。旧机保持可回退且不运行。

## 回退

新环境未发生业务写入、通知或接单时，停止新服务和巡检，核实旧机状态未变化后恢复旧机与入口。新环境接单或执行任务后先停写，保全新库和飞书回执，逐笔核对增量、原表与消息，再决定恢复新库或人工对账回退。禁止直接重启旧消费者或同时运行两端。脚本不反向覆盖旧 Redis。

## 验证和容量

使用专用临时 PostgreSQL 库设置 `STOCKING_TEST_DSN`，执行 `uv run pytest` 和 `uv run --group lint ruff check src tests scripts`。若未设置测试库，PostgreSQL 集成用例会跳过。测试只用本地飞书替身。切换前需在目标网络复验数据库权限、飞书可用性和挂载。

串行消费者常驻一个应用库连接，续期复用该连接。Webhook 每次短连，至多受 Waitress 四个线程限制。巡检每 5 分钟短连一次，手动命令按需连接。空闲时每 30 秒查询待发记录和待处理任务，消费锁默认每 100 秒续期。任务结果默认 7 天过期，物理清理最多滞后一轮。永久收据及去重标记随业务增长，纳入平台备份。
