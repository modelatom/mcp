# 夸克网盘集成功能完整说明（mid_mcp）

> 适用范围：中间服务（平台）+ MCP 节点（本目录 `quark_transfer.py` / `quark_client.py` / `server.py`）+ console-next 管理页/项目页。
> 详细开发记录见仓库 `quark/README.md`；本篇是**使用与运维的权威说明**，重点是避免误操作。

---

## ⚠️ 0. 第一条红线：云端这些目录/文件不要删

**2026-12-18 10:57 曾发生误删**：`_staging`、`_待删` 和 6 个测试目录被删进了夸克回收站，
导致当轮上传中止。虽然已恢复，但请先读懂下表再动手：

| 云端路径 | 谁创建 | 里面是什么 | 能不能删 |
|---|---|---|---|
| `project_bck/` | 系统/你 | **项目备份正本**（如 `project_bck/<项目目录>` = P7） | ❌ 除非确定不要这个项目了 |
| `_待删/<项目>/<run>/` | 同步系统 | **被替换下来的旧版本**（单向增量的“后悔药”，按 run 分目录） | ❌ **绝不能随手删**。系统永不自动删除；要清理先跟使用方确认，确认后在夸克里删（进回收站可反悔） |
| `_staging/<项目>/<run>/` | 同步系统 | 上传中转站：新文件先传这里，再“旧移 `_待删`、新进正本” | ⚠️ **上传进行中不要删**（会中断当轮，虽然新代码会自动重建）。平时删了也只是浪费一次重传 |
| `_待删/qk_test_cleanup_20261218/` | 清理脚本 | 本轮测试产物的收纳处（从 `project_bck` 移入，不是删除） | 同 `_待删`，确认后再清 |
| `夸克上传文件/`、`来自：分享/` | 夸克自动生成 | App 上传/转存的默认位置 | ✅ 与本系统无关 |
| 夸克**回收站** | 删除动作产生 | 被删文件的 30 天缓冲 | 恢复入口，见 §9 |

**本地（各电脑）不要删的文件：**

| 本地文件 | 作用 |
|---|---|
| `<项目本地目录>\.quark_sync.json` | 同步清单（哪些文件已传过、大小/时间/哈希）。删了=下次全量重比对重传；**永远不要上传到网盘** |
| `<本地同步目录>\quark_transfer_fix9.py`、`quark_client.py` | 同步引擎（当前标准入口是 fix9） |
| `<本地同步目录>\config.json` | 节点身份（`node_token` 属敏感凭据） |
| `mid_mcp\quark_sync_<项目>.cmd / .log` | 定时同步的 Windows 任务包装与日志（由 `quark_schedule` 自动创建/删除） |
| `<平台部署目录>\quark\web_session.json`（云主机） | 夸克网页会话 Cookie，>50MiB 下载依赖它，等同账号登录态 |

### 误删了怎么恢复
1. **优先用回收站**：夸克 App / 网页版 → 回收站 → 找到 `_待删`、`_staging` → 还原到根目录。
2. 平台侧有恢复接口（实测可用）：`POST https://drive-pc.quark.cn/1/clouddrive/file/recycle/recover`
   body `{"select_mode": 1, "record_list": ["<record_id>"]}`，record_id 从 `GET .../file/recycle/list` 取。
   ⚠️ **坑：`select_mode: 1` 实测是“全部恢复”**，会把回收站所有东西一起放回去——恢复后要检查根目录，
   多余恢复的项（历史误删文件等）可再用 `POST .../file/delete {action_type:2, filelist:[fid]}` 放回回收站（可逆）。
3. 恢复后重跑一次 `sync_project.py --run`（或 MCP `quark_upload`）即可补齐差额；单向增量语义保证不会产生重名。

---

## 1. 系统架构（简图）

```
管理页/项目页 (ops.js / app.js)
        │ HTTPS 8453 /plat
中间服务（云主机 15500） ──────────────── 夸克 open API + 网页 API + CDN
  quark_ext / quark_project_ext / quark_hash_ext / quark_web / quark_client
  PostgreSQL: nodes · projects · leases · links · schedules · hashes · audit
        ▲ 节点 token(qnt_) + 短时链接(bearer)
MCP 节点（每台电脑）
  server.py(工具入口) → quark_transfer.py(业务) → quark_client.py(协议)
  字节直连夸克：节点 ⇄ 夸克（不经过阿里云）
```

- **权限流**：节点拿 `qnt_` → 申请链接 → 平台签发 bearer 链接（redeem 出账号 open token + 项目目录 fid）→ 节点直连夸克传文件。
- **敏感面全部收敛在平台**：open token、网页会话 Cookie、入网密钥 hash；节点只拿短时链接和单次大文件下载用的 `__puus`。

## 2. 名词速查

| 名词 | 说明 |
|---|---|
| 入网密钥 `qek_...` | 管理页生成的共享密钥（明文只显示一次，平台存 SHA256），新电脑用它自助换本机独立节点身份 |
| 节点 `qn_...` / `node_token qnt_...` | 每台电脑一份，写在本机 `config.json`，可单独撤销 |
| 项目绑定 | `project_key` ↔ 夸克目录（`folder_path`），含本地源、自动放行规则、来源、二维码状态 |
| 租约 lease / 链接 link | 租约=权限范围与时长（P7 为所有已入网节点 read/write 7 天）；链接=一次性 bearer 凭证 |
| 网页会话 | 平台扫码登录夸克网页版的 Cookie（含 `__puus`），供 >50MiB 下载与分享转存使用 |
| manifest | 本地 `.quark_sync.json`，记录已同步文件的 fid/size/mtime/sha1 |

## 3. 新电脑（B 机）自助接入 —— 全流程无需管理员

```jsonc
// config.json 增加（不需要 node_token）
"quark_api": { "base": "https://console.modelatom.cn",
               "enroll_key": "qek_...", "insecure_tls": true }
```

1. **入网**：调 `quark_enroll`（或直接 `quark_request_link`，缺 token 会自动入网）→ 本机得到独立 `node_id/node_token` 并写回 config。
2. **发现项目**：`quark_projects` → 列出所有已绑定项目（目录、自动放行规则、二维码状态）。
3. **拿链接**：`quark_request_link(project=..., action=read|write)`；P7 对所有已入网节点自动放行，普通项目返回 `pending` 等管理员批。
4. **恢复数据**：`quark_download(link, local_dir, dry_run=true)` 先看计划 → `dry_run=false` 执行；换电脑想以云端为准加 `overwrite=true`。
5. **回传数据**：`quark_request_link(action=write)` → `quark_upload(link, local_dir, dry_run…)`。
6. **挂定时**：`quark_schedule(action=set, project, local_dir, direction, interval_s|daily_time)`（见 §7）。

## 4. 工具完整参考

### 4.1 `quark_enroll`
自助入网。参数：`enroll_key?`（不传则读 config）、`name?`、`host?`、`force?`。
返回 `{ok, node_id, note}`——**不含 token**，token 自动写入本机 config。

### 4.2 `quark_projects`
列出本节点可用的项目绑定（安全字段：项目键/目录/本地源/自动规则/来源/二维码状态）。无参数。

### 4.3 `quark_project_bind`
绑定/换绑项目。参数：
- `project`（必填）
- `mode=existing|share|create`（缺省按已给字段自动判断）
  - `folder_path` 或 `folder_fid`：复用已有目录
  - `share_url`（+`share_passcode?`）：平台服务端转存进当前账号；**异步**，返回 `source_status=importing` 时再次调用本工具查询，`ready` 生效、`failed` 看 `source_error`；自家分享会被夸克 41017 拒绝
  - `create_path?`：新建（默认 `project_bck/<project>`，目标必须为空）
- `local_host?/local_root?`：本地源标注
- `auto_node_id?`（默认 `*`=所有已入网节点）、`auto_action?`（默认 read,write）、`auto_lease_s?`（默认 604800）、`auto_enabled?`（默认 true；false=转为需管理员审批）
- `reimport?`：同分享强制重导

### 4.4 `quark_request_link`
参数：`project`、`action=read|write`、`agent?`、`reason?`。
返回 `{ok, link, folder_fid, folder_path, expires_at, ...}`；`pending` = 等审批。
⚠️ **`link` 是 bearer 凭证**，谁拿到谁就能用，不要外传/写日志。

### 4.5 `quark_download`
参数：`link`、`local_dir`、`paths?`（相对路径/前缀/通配）、`dry_run?`（默认 true）、`overwrite?`（默认 false，本地不同内容列 conflict 不覆盖）、`async?`（真实执行**默认异步**）。
- **异步/轮询（2026-12-18 起）**：`dry_run=false` 时立即返回 `{async:true, task_id}`，用 **`quark_task(action=status, task_id=…)`** 轮询进展——同步多 GB 会阻塞调用直至超时，禁止再这么用；需要同步（计划任务内部）传 `async=false`。
- **>50MiB 自动走网页会话临时直链**（平台按相对路径换 URL + `__puus`，节点直连 CDN，不经平台代理）。
- `paths` 为精确文件时只解析父目录，不整项目遍历。
- **健壮性**：执行中打印逐文件进度（`download N/M <rel> (x.x MB)`）与大文件字节心跳（每 15s）；**单个文件失败只记 `failed` 不中断整轮**（结果含 `failed` 计数，`ok=false` 时直接重跑即可补齐，已下好的会 skip）；每 10 个文件写一次 manifest checkpoint，中断不丢进度。

### 4.6 `quark_upload`
参数：`link`、`local_dir`、`paths?`、`dry_run?`、`allow_unverified?`、`async?`（真实执行**默认异步**）。
- **异步/轮询**：`dry_run=false` 立即返回 `{async:true, task_id}`，用 `quark_task(action=status, task_id=…)` 轮询（返回带时间戳的阶段日志与最终计数）；同步执行传 `async=false`（计划任务/CLI 内部即同步）。
- 覆盖流程：新文件 → `_staging/<项目>/<run>/…` → 旧文件移 `_待删/<项目>/<run>/…` → 新文件进正本；**项目目录永不出现同名两份**。
- 无法证明变化的旧文件默认 `skip/unverified` 不动（A 语义）；`allow_unverified=true` 才强制替换（B 语义，仅首次基线用）。
- 全量调用会先向平台申请内容哈希索引（日志 `hash index running/ready`；首次会耗时较久，属正常）。
- **健壮性**：>8MB 文件打印传输心跳（每 15s 的 `x.x/y.y MB`），长传不再“看似卡死”；单文件失败只记 `failed` 不中断整轮，重跑自动跳过已传文件；路径解析带 FID 轮换重试（6 次退避），`_staging`/`_待删` 中途消失自动重建。

### 4.7 `quark_schedule`
- `action=set`：`project`、`local_dir` 必填；`direction=upload|download|both`（默认 upload）；周期 `interval_s`（秒，≥300）**或** `daily_time=HH:MM`；`paths?`、`overwrite?`（仅下载方向用云端覆盖本地）、`enabled?`。set 同时创建本机 Windows 任务 `QuarkSync_<project>`（包装 `quark_sync_<project>.cmd`，日志 `quark_sync_<project>.log`）。
- `action=run`：立即执行一次并把结果回报平台。
- `action=list`：查平台记录（含 `last_status/last_error/last_run_at`）。
- `action=remove`：同时删除平台记录与本机任务。
- **自带瞬态重试**：链接申请失败自动重试 1 次（`pending` 等审批除外）；某方向 `ok=false`（夸克 53000/21000 等瞬态错误）自动重跑 1 次——上传/下载都是幂等的（manifest + staging + overwrite），重跑安全；单文件失败不中断，明细回报 `last_status/last_error`。
- 执行体：`python quark_transfer.py --sync-schedule <project> --config <config>`，由任务计划到点触发，全程无人工干预（已实测）。

### 4.8 `quark_task`（异步任务轮询）
- `action=status`（默认，需 `task_id`）：返回 `status(running/ok/failed)`、`elapsed_s`、`log_tail`（**带时间戳**：`upload_pre → sha1_states → get_upload_urls → parts → finish` 各阶段 + 传输心跳 + 单文件失败行），`ok/failed` 时附最终 `result`（uploaded/replaced/skip/failed 计数）。
- `action=list`：最近 20 个任务。
- 任务运行在 **MCP 进程内**：进程重启会丢失任务（传输也随之停止），重跑即可（幂等）。
- **为什么异步**：多 GB 同步调用会把调用方（Agent/MCP 会话）卡住直到超时，2026-12-18 的 2GB “卡死”即此类问题；阶段日志让每一步可见，sha1 阶段（纯 Python，约 1MB/s 量级）对 2GB 文件需要数分钟，日志里能看到 `sha1_states start: … offsets, … MB` 在跑，不再静默。

### 4.9 文件工具通道策略（>100MB 不走中继）
- `put_file` / `get_file` 选路顺序：**① ZT 节点文件服务（18488，`http-zt`）→ ② 直连 SSH（LAN/ZT/public）→ ③ 中间服务临时通道（中继）**。
- **超过 100MB 一律禁止走中继/临时通道（含 MIO）**：直连两条路都不可用时返回 `FILE_TOO_LARGE_FOR_RELAY`，请修复该节点 `file_port/file_token`（ZT 文件服务）或直连 SSH。MQTT/MIO 通道在平台侧保留（小文件/消息用途），大文件不走。

## 5. 上传/下载语义图解

```
本地新增/变更文件
   │ ① 传到 _staging/<项目>/<run>/<相对路径>
   ▼
云端已有同名旧版本 ──② 移到 _待删/<项目>/<run>/<相对路径>   ← 只在这里，永不自动删
   ▼
③ 新文件移入 project_bck/…/原路径        ← 任何时刻都没有同名两份

本地删除 ≠ 云端删除（单向增量，不镜像删除）
同内容 → skip（manifest/哈希比对）
```

- 首次基线用 `--allow-unverified`（B：旧文件也替换，进 `_待删`）；日常增量不带（A：无证据不动）。
- 云目录 FID 会异步轮换：所有路径解析失败自动从根重走、每文件重试 6 次退避，**单文件失败只记 failed 不中止整轮**；`_staging`/`_待删` 中途消失会自动重建。

## 6. 大文件（>50MiB）与二维码授权

- open API 单文件 50MiB 硬限（`23018`/`size limit`）。>50MiB 时节点把**相对路径**交平台 → 平台用网页会话 + PC 客户端 UA 换临时直链 → 只返回 `url + __puus + user_agent` → 节点直连 CDN（支持 Range）。
- 依赖平台网页会话：过期时错误码 `WEB_SESSION_*`，管理员在云主机执行
  `python <平台部署目录>\platform\quark_web.py login --timeout 600` 扫码重登；**更简单：任意项目页点「二维码授权」扫一次**（共用账号，扫码同时刷新会话，授权记录到该项目约 7 天）。
- 二维码 5 分钟有效，过期未扫面板自动换新码；状态在项目卡 `QR ...` 与治理页项目行可见。

## 7. 常见错误与排查

| 现象 | 原因/处理 |
|---|---|
| `43001 ccp error`（get_upload_urls） | 多分片上传缺 `parallel_sha1_ctx`；`quark_client.py ≥ 2026-12-18` 已修复（纯 Python SHA1 状态注入）。升级客户端即可 |
| `21001 文件找不到` / `53000 服务器内部` / `20001` | 夸克 FID 轮换或瞬态；引擎会自动重试（路径从根重解析、6 次退避）。持续失败才需人工看 |
| `41017 用户禁止转存自己的分享` | 分享转存只能转**别人的**公开链接；自家目录请用 existing/create |
| `WEB_SESSION_*` / 大文件取链失败 | 网页会话过期 → 项目页扫码（§6） |
| `11001 无效 Access Token（失败后刷新）` | 已内置自愈：客户端收到 11001 会**强制走 refresh_token 刷新并原样重试一次**（`tokens.json` 会被更新）。若仍持续失败才需要人工检查 `tokens.json` 的 `refresh_token` 是否失效 |
| 链接返回 `pending` | 该项目未开自动放行，等管理员在治理页批准 |
| 上传整轮中止 | 旧版已修：现在单文件失败只记 `failed`，下轮自动补 |
| 定时任务日志长时间没动静 | 现有 >8MB 传输心跳与大文件下载进度（每 15s）；若仍无输出，看任务是否触发（`schtasks /query /tn QuarkSync_<项目>`）与日志文件时间 |
| 下载/上传部分文件失败 | 结果里看 `failed` 计数与日志 `download failed/upload body failed <rel>`；直接重跑同一命令即可补齐（幂等，已成功的会 skip） |
| 下载列一堆 `conflict` | 本地与云端不同且未开 `overwrite`（安全默认）；确认要以云端为准再加 `overwrite=true` |
| 清单异常/大量重传 | 检查 `.quark_sync.json` 是否被删或被改动（见 §0 本地红线） |
| 云端目录突然少了 | 先查回收站（§0 恢复步骤），别急着重传 |

## 8. 安全须知

1. `link`、`node_token`、`enroll_key`、网页会话 Cookie 都是**凭据**：不进 git、不打日志、不截图。
2. 链接是 bearer：持有者可直接读写该项目，租约到期是唯一自然边界；不需要时可在管理页撤销。
3. 共用账号模式：所有项目二维码扫的是**同一个夸克账号**；账号 token/网页会话永不出平台。
4. 撤销节点：治理页 NODES 表 → 撤销；只影响该电脑，其他节点不受影响。
5. 全部关键动作（绑定/入网/二维码/租约/链接/定时）都写 `platform.audit_log`。

## 9. 部署清单与版本

| 组件 | 位置 | 说明 |
|---|---|---|
| 平台模块 | 云主机 `<平台部署目录>\platform\`（`quark_ext.py`、`quark_project_ext.py`、`quark_hash_ext.py`、`quark_web.py`、`quark_client.py`） | 改动后重启 15500 生效 |
| 前端 | `<平台部署目录>\site\cases\console-next\p0\`（`ops.js`、`app.js`、`index.html` 版本号） | 治理页+项目页 |
| MCP | 本目录 `server.py`、`quark_transfer.py`、`quark_client.py`；WIN 侧 `<本地同步目录>\quark_transfer_fix9.py` + `quark_client.py` | 新工具需 MCP 服务重启后出现在工具列表 |
| 发布包 | `quark/release_20261218.zip`（platform / mcp / ui / docs） | 与线上 sha 对齐 |

### 凭据不随网关源码包分发（2026-12-19 收敛）
- 中间服务 MCP 网关（`/api/mcp/exec` 下发的 `mcp_repo/mid_mcp/` 包）**只含代码与文档 + `config.example.json` 字段说明**，**不含 `config.json`（node_token）与 `keys/`（SSH 私钥）**。
- 目标机部署方式：解包后把**本机自己的** `config.json`（含 `quark_api.node_token`）和 `keys/` 放到同目录（或用 `MODELATOM_MCP_CONFIG` 指向外部路径）再启动 `server.py`；凭据由本地注入，bootstrap_token 持有者拉到的包里没有任何节点凭据。
- 本地开发目录（本仓库 `mid_mcp/`）保留真实 `config.json`，这就是“本地注入”的那份。

**验收状态（2026-12-18）**：P7 基线 6782=6782、缺失/重名/真实大小差异全 0、`_待删` 9 run/5986 文件完整、抽样恢复 SHA1 一致；绑定三来源、真人扫码授权、定时三方向+自动触发、>50MiB 真下载全部实测通过。Atom 未部署；`_待删` 从未被本系统删除。
