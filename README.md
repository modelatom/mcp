# ModelAtom MCP 使用说明（v1.9.1）

> 最后更新：2026-12-26  
> 适用：`mid_mcp/server.py` v1.9.1、MCP 协议 `2024-11-05`、stdio JSON-RPC。  
> 本目录是中间服务对外 MCP 的**唯一入口**；新增中间服务能力统一加到 `server.py`，不要另起新的 MCP。

> **阅读建议**：
> - 只想 SSH 连节点：第 1、4、7、8.5 节。
> - 单独连接 NODE-A：[NODE-A_SSH_ZT_GUIDE.md](NODE-A_SSH_ZT_GUIDE.md)。
> - 要传文件：第 8.6、9 节（先确认节点 HTTP 文件服务 `file_token` 或 SFTP 是否可用）。
> - 要用夸克网盘传输：第 8.9、19 节（需要中间服务下发的节点 token；下载走 B，需管理员批准 1 天）。
> - 要用项目协作板：第 8.7、11 节。
> - 要新增机器：第 12 节。
> - 遇到报错：第 14、15 节。

## 1. 快速开始

### 1.1 安装 ZeroTier 并加入网络

1. 安装 **ZeroTier One**（目录里带 `zerotier-one.msi`，也可从 zerotier.com 下载）。
2. 加入网络：`<你的ZT网络ID>`。
3. 首次加入后，在 ZeroTier 控制台 **Networks → 对应网络 → Members** 对该设备点一次 **Authorized**。

管理员方式加入/查看：

```powershell
zerotier-cli join <你的ZT网络ID>
zerotier-cli listnetworks
```

MCP 初始化时也会尝试自动 `join`；但 ZeroTier 控制台的 Authorized 必须人工点一次（当前没有自动授权 API Token）。

### 1.2 准备 Python 运行环境

MCP 服务端依赖 `paramiko`（SSH/SFTP）。MCP 客户端使用的 Python 必须能导入它：

```powershell
python -c "import paramiko; print(paramiko.__version__)"
```

未安装时：

```powershell
python -m pip install paramiko
```

Windows 上建议直接使用配好 paramiko 的 Python 解释器的完整路径。

### 1.3 在 MCP 客户端里加一条配置

Codex / WorkBuddy 的 `mcpServers` 示例：

```json
{
  "mcpServers": {
    "bib": {
      "command": "python",
      "args": ["<你的仓库路径>/third_modula/mcp/mid_mcp/server.py"]
    }
  }
}
```

使用 `mid_mcp` 目录时，`server.py` 默认读取同目录的 `config.json`、同目录的 `keys/mcp_id_ed25519`，不需要额外环境变量。

可选环境变量：

| 变量 | 作用 |
|---|---|
| `MODELATOM_MCP_CONFIG` | 指定另一份 `config.json` 的绝对路径；不设置则用同目录 `config.json` |
| `MODELATOM_MCP_OWNER` | `project_submit` 的默认 author；不设置则退回本机用户名 |

### 1.4 重启客户端并自检

先调用 `status`，再调用 `list_hosts`、`route_probe`、`ssh_exec`。

路由探测（`route_probe`）：

```json
{"host": "NODE-A"}
```

执行命令（`ssh_exec`）：

```json
{"host": "NODE-A", "command": "hostname & whoami & echo MCP_OK", "timeout_s": 40}
```

预期 `route_probe` 返回 `route=zt`，`ssh_exec` 返回 `exit_code=0`。

> **需要 SSH 账号/密码吗？** 不需要单独申请。MCP 使用随包 MCP 密钥认证；账号见第 7 节主机表（`NODE-A` 为 `atomops`），节点没有固定明文密码。Windows 本地管理员密码/RDP 密码不归本 MCP 管理。

## 2. 运行前提

- 客户端机器与目标节点在同一个 ZeroTier 网络 `<你的ZT网络ID>`，且本机 ZT 已授权、链路可用。
- 目标节点 SSH 服务/账号可用，且 MCP 公钥已写入该账号的 `authorized_keys`。
- MCP 客户端 Python 已安装 `paramiko`。
- 如需文件服务/项目协作板，目标节点 `18488` 文件服务可用，并且 `config.json` 配置了对应 `file_token`。
- 如需临时 SSH 通道，`temp_api` 的中间服务地址与 token 有效。

MCP 服务是**客户端本地的 stdio 进程**，不监听端口；不要把它当 HTTP 服务运行。

## 3. 目录结构

```text
mid_mcp/
├─ server.py                  MCP 服务（stdio / JSON-RPC 2.0）
├─ config.json                配置（密钥、主机表、路由/文件/临时通道）
├─ README.md                  本说明
├─ test_client.py             自测客户端（会启动 server.py 走完整 MCP 流程）
├─ keys/mcp_id_ed25519        MCP 专用私钥（敏感凭据）
├─ keys/mcp_id_ed25519.pub    对应公钥
├─ zerotier-one.msi           ZeroTier 安装包（可选离线安装）
└─ dist/bib-mcp-*.zip         历史/当前发布包
```

## 4. MCP 客户端配置

### 4.1 使用默认配置

```json
{
  "mcpServers": {
    "bib": {
      "command": "python",
      "args": ["<你的仓库路径>/third_modula/mcp/mid_mcp/server.py"]
    }
  }
}
```

### 4.2 指定解释器、配置文件和操作者

```json
{
  "mcpServers": {
    "bib": {
      "command": "D:/Python/Python312/python.exe",
      "args": ["<你的仓库路径>/mid_mcp/server.py"],
      "env": {
        "MODELATOM_MCP_CONFIG": "<你的仓库路径>/mid_mcp/config.json",
        "MODELATOM_MCP_OWNER": "<你的用户名>"
      }
    }
  }
}
```

注意：

- `key_file` / `zerotier.cli` 的相对路径相对于 **`server.py` 所在目录**解析，不是相对于 `config.json` 所在目录；如果配置文件放到别处，建议把密钥路径写成绝对路径。
- 工具里的 `local` 参数如果不写绝对路径，相对于 MCP 服务进程的当前目录解析；建议写绝对路径。
- 修改 `config.json` 后重启 MCP 客户端/服务。服务每次工具调用都会重新读取配置，但 ZeroTier 自检、路由缓存、临时通道缓存是进程内状态。
- 首次连接建议调用 `route_probe` 清除该主机的路由缓存后再测试。

## 5. `config.json` 配置说明

### 5.1 顶层字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `default_user` | string | 主机未写 `user` 时使用的默认 SSH 用户 |
| `connect_timeout_s` | number | SSH 连接超时，默认 12 秒 |
| `allow_agent` | boolean | 是否允许使用本机 ssh-agent，默认 `false` |
| `key_file` | string | MCP 私钥路径，默认 `keys/mcp_id_ed25519` |
| `default_password` | string | 可选；无密钥时的密码兜底；**不推荐使用** |
| `zerotier.network_id` | string | 已加入的 ZeroTier 网络 ID，应为 `<你的ZT网络ID>` |
| `zerotier.cli` | string | `zerotier-cli`/`.bat` 路径；默认 `C:\Program Files (x86)\ZeroTier\One\zerotier-cli.bat` |
| `file_port` | integer | 节点 HTTP 文件服务端口，默认 18488 |
| `file_token` | string | 节点文件服务 token；可被主机级 `file_token` 覆盖 |
| `temp_api.base` | string | 临时通道中间服务地址；当前部署端口为 18095，地址以 `config.json` 为准 |
| `temp_api.token` | string | 临时通道 Bearer token；**敏感凭据** |
| `temp_api.requester` | string | 申请临时通道时传给中间服务的申请者标识 |
| `temp_api.ttl_s` | integer | 临时通道有效期，默认 300 秒 |
| `temp_api.bytes_limit` | integer | 临时通道传输字节限制，默认 500MB |
| `temp_api.insecure_tls` | boolean | 是否跳过中间服务 TLS 证书校验；默认 `true` |
| `cos_svc.url` | string | COS 预签名服务地址，可选 |
| `cos_svc.token` | string | COS 服务 token，可选/敏感 |
| `cos_svc.insecure_tls` | boolean | 是否跳过 COS 服务 TLS 校验，默认 `true` |
| `quark_api.base` | string | 中间服务平台地址，默认 `https://console.modelatom.cn` |
| `quark_api.node_id` | string | 管理员在中间服务创建的节点 ID（`qn_...`）；用于审计/标识 |
| `quark_api.node_token` | string | 节点 token（`qnt_...`，**敏感凭据**）；只用来向中间服务申请链接 |
| `quark_api.insecure_tls` | boolean | 是否跳过中间服务 TLS 证书校验，默认 `true`（内网自签证书） |
| `hosts` | object | 主机表，键名是工具里使用的 `host`（大小写敏感） |

### 5.2 主机条目字段

```json
"NODE-A": {
  "zt": "<zt-ip>",
  "port": 22,
  "user": "atomops",
  "file_token": "<可选，节点文件服务 token>"
}
```

| 字段 | 说明 |
|---|---|
| `lan` | 局域网地址，可选；优先探测 |
| `zt` | ZeroTier 地址，可选 |
| `public` | 公网地址，可选；最后探测 |
| `port` | SSH 端口，默认 22 |
| `user` | SSH 用户；不写用 `default_user` |
| `key_file` | 该主机专用私钥，优先于全局 `key_file` |
| `password` | 该主机密码兜底，不推荐；与密钥同时配置时也可作为备用 |
| `file_port` | 该主机的 HTTP 文件服务端口，覆盖全局 `file_port` |
| `file_token` | 该主机的文件服务 token，覆盖全局 `file_token` |

密钥查找顺序：`host.key_file` → 全局 `key_file` → 随包 `keys/mcp_id_ed25519`。

### 5.3 最小配置示例

```json
{
  "default_user": "atomops",
  "connect_timeout_s": 12,
  "allow_agent": false,
  "key_file": "keys/mcp_id_ed25519",
  "zerotier": {
    "network_id": "<你的ZT网络ID>",
    "cli": "C:\\Program Files (x86)\\ZeroTier\\One\\zerotier-cli.bat"
  },
  "file_port": 18488,
  "hosts": {
    "NODE-A": {
      "zt": "<zt-ip>",
      "port": 22,
      "user": "atomops"
    }
  }
}
```

### 5.4 文件服务、临时通道、COS 配置（可选）

以下为可选字段片段，合并进现有 `config.json`，不要整体覆盖 `hosts` 等已有配置：

```json
{
  "file_port": 18488,
  "file_token": "<NODE_FILE_TOKEN>",
  "temp_api": {
    "base": "https://<中间服务地址>:18095",
    "token": "<TEMP_API_TOKEN>",
    "requester": "my-mcp-client",
    "ttl_s": 300,
    "bytes_limit": 524288000,
    "insecure_tls": true
  },
  "cos_svc": {
    "url": "https://<COS 预签名服务>",
    "token": "<COS_SVC_TOKEN>",
    "insecure_tls": true
  }
}
```

当前本目录 `config.json` 已填有 `temp_api`（**包含真实 token，勿外传/勿贴到聊天或文档**）；未配置 `file_token` 和 `cos_svc`。没有 `file_token` 时，MCP 不会走 18488 HTTP 文件服务，文件工具会回落到 SSH/SFTP。
> **凭据收敛（2026-12-19）**：中间服务 MCP 网关下发的 `mid_mcp` 源码包**不含** `config.json` 与 `keys/`（只有 `config.example.json` 字段说明）；目标机部署时把本机真实配置与密钥放到同目录（本地注入）再启动，见 `QUARK.md` 末节。

## 6. ZeroTier 与路由

### 6.1 路由顺序

对每个主机，`_connect` 按以下顺序探测：

1. `lan`（如果有配置）
2. `zt`（如果有配置）
3. `public`（如果有配置）

探测超时：LAN 300ms、ZT 1000ms、public 1500ms。第一个 TCP 可连接的地址胜出；成功结果缓存 300 秒。

直连全部失败（TCP 层面）时，才会向中间服务申请“临时 SSH 通道”作为兜底。**认证失败（如密钥未授权、用户错误）不会自动降级到临时通道**，需要先解决密钥/账号问题。

临时通道不是 FRPS 直连：客户端不会自己拼 FRPS 地址，由中间服务发放 5 分钟 / 500MB 的临时会话。常规工具不能指定路线，只有直连全部失败才会自动降级；`temp_channel` 工具可以单独查看/申请。

### 6.2 ZeroTier 自检

- `initialize` 时调用 `ensure_ready`：检测 ZeroTier 客户端、尝试入网、确认密钥存在。
- 有管理员权限时，`zerotier-cli info/listnetworks` 能读到网络状态。
- 非管理员读不到 ZeroTier 令牌时，会用“是否能 TCP 连上任意主机 ZT 地址”来近似判断网络可用性。
- 本机 ZeroTier 若整体掉线，MCP 直连会失败；这属于客户端网络问题，不是节点问题。重启本机 ZeroTier 服务后，再用 `route_probe` 复测。

### 6.3 首次授权

首次把一台设备加入网络后，仍需在 ZeroTier 控制台手动点 Authorized；MCP 目前不实现 ZeroTier Central API 自动授权。

## 7. 主机配置

本机与远端主机在 `config.json` 的 `hosts` 表中配置（键名为工具里使用的 `host`，大小写敏感）；示例见 `config.example.json`。新增 / 重装节点时确认 MCP 公钥已写入目标机 `authorized_keys`。

## 8. 工具参考

所有工具都通过 MCP `tools/call` 调用。返回值在 `result.content[0].text` 里，是一段 JSON 文本；`result.isError=true` 通常表示 `ok=false`。客户端应解析这段 JSON，不要只取首行。

下面各工具给出的 JSON 片段都是 `tools/call` 的 `arguments`，不是完整的 JSON-RPC 请求；完整请求由 MCP 客户端封装（或参考 `test_client.py`）。

### 8.1 `status`

```json
{}
```

返回：ZeroTier 自检结果、密钥路径/是否存在、主机列表、临时通道是否配置。用于确认 MCP 启动环境和本机 ZT 状态。

### 8.2 `list_hosts`

```json
{}
```

返回：主机名、`lan/zt/public` 候选地址、SSH 用户、临时通道配置。只列配置，不探测网络。

### 8.3 `route_probe`

```json
{"host": "NODE-A"}
```

只探测直连路线（LAN → ZT → public），会清掉该主机的路由缓存。返回：

```json
{
  "ok": true,
  "host": "NODE-A",
  "route": "zt",
  "addr": "<zt-ip>:22"
}
```

三个直连都失败时返回 `ok:false`、`route:"none"`、`temp_channel_configured`；它**不会**主动申请临时通道。

### 8.4 `temp_channel`

```json
{"host": "NODE-A", "reason": "manual check"}
```

查看当前临时通道；没有有效会话时向中间服务申请一个。默认 5 分钟 / 500MB；同一主机两次申请至少间隔 10 分钟（客户端限制）。正常直连可用时不需要调用它。

> 临时通道是 SSH 兜底，不是大文件传输的首选；文件优先用 18488 HTTP 文件服务。

### 8.5 `ssh_exec`

```json
{
  "host": "NODE-A",
  "command": "hostname & whoami & echo MCP_OK",
  "timeout_s": 40
}
```

参数：

- `host`：主机名，必须与 `config.json` 的键一致
- `command`：在目标机默认 shell 中执行的命令
- `timeout_s`：命令超时，默认 60

返回：

```json
{
  "ok": true,
  "route": "zt",
  "addr": "<zt-ip>:22",
  "exit_code": 0,
  "stdout": "NODE-A\r\n...",
  "stderr": ""
}
```

注意：

- 每次调用是一条新的 SSH 会话，**不是交互式 shell**；`cd`、环境变量等不会跨调用保留。
- Windows 节点使用远程默认 shell，通常是 `cmd.exe`；`hostname & whoami` 是 cmd 语法。要运行 PowerShell，请显式调用：
  ```text
  powershell -NoProfile -Command "Get-Process | Select -First 3"
  ```
- 不要运行等待输入的交互式命令（编辑器、`more`、交互式 Python 等）。
- `stdout` 只保留最后约 20000 字符，`stderr` 约 8000 字符；长输出请写到文件再传回。
- `ok` 表示退出码为 0；命令本身失败时 `ok=false`，但通常仍可看 `stdout/stderr`。

### 8.6 文件工具：`put_file` / `get_file` / `ls`

`put_file`：

```json
{
  "host": "NODE-A",
  "local": "C:/Temp/a.bin",
  "remote": "C:/Temp/a.bin"
}
```

`get_file`：

```json
{
  "host": "NODE-A",
  "remote": "C:/Temp/a.bin",
  "local": "C:/Temp/a.bin"
}
```

`ls`：

```json
{"host": "NODE-A", "path": "C:/Temp"}
```

行为（重要）：

1. 如果该主机配置了 `file_port` + `file_token`，优先走节点 **HTTP 18488 文件服务**，返回 `route: "http-zt"`、字节数、耗时、Mbps。
2. HTTP 未配置或失败时，回落 **SSH SFTP**，返回 `route`（lan/zt/temp/public）和速度。
3. 当前 `NODE-A` 的 SFTP 子系统协商失败（`EOF during negotiation`），且 `config.json` 没有它的 `file_token`，因此 **MCP 的 `put_file/get_file/ls` 目前对该节点不可用**。详见故障排查。
4. 大文件优先配置 HTTP 文件服务；HTTP 连接超时约 120 秒，超大文件还要考虑 MCP 客户端自身调用超时。

### 8.7 项目工具：`project_submit` / `project_pull` / `project_view`

见第 11 节。

### 8.8 COS 工具：`cos_upload` / `cos_download` / `cos_list`

需要 `config.json` 配置 `cos_svc`（url + token），否则工具返回“未配置 cos_svc”。

```json
{"local": "C:/Temp/a.bin", "key": "upload/a.bin"}
```

```json
{"key": "upload/a.bin", "local": "C:/Temp/a.bin"}
```

```json
{"prefix": "upload/"}
```

`cos_upload` 默认 key 为 `upload/<文件名>`；预签名上传有效期 900 秒，下载 600 秒。走 COS 直连，不经过阿里云；当前目录未配置 `cos_svc`。

### 8.9 工具清单

| 工具 | 作用 |
|---|---|
| `status` | ZeroTier/密钥/主机/临时通道自检 |
| `list_hosts` | 列出主机候选路径 |
| `route_probe` | 探测当前直连路线 |
| `temp_channel` | 查看/申请临时 SSH 通道 |
| `ssh_exec` | 远程执行命令 |
| `put_file` | 上传文件（ZT HTTP 文件服务 → 直连 SSH 回落）；**>100MB 禁止走中继/临时通道（含 MIO）**，直连不可用时报 `FILE_TOO_LARGE_FOR_RELAY` |
| `get_file` | 下载文件（ZT HTTP 文件服务 → 直连 SSH 回落）；**>100MB 同上禁走中继** |
| `ls` | 列目录（HTTP 文件服务 → SFTP 回落） |
| `project_submit` | 提交项目记录 |
| `project_pull` | 拉取项目记录 |
| `project_view` | 查看项目记录全文 |
| `cos_upload` | 直传 COS |
| `cos_download` | 从 COS 下载 |
| `cos_list` | 列出 COS 对象 |
| `quark_enroll` | 用共享入网密钥向中间服务自助申请本机独立节点 token（自动写入本机 config） |
| `quark_projects` | 列出本节点可用的夸克项目绑定（目录/自动规则/二维码状态），新电脑入网后自助发现项目 |
| `quark_project_bind` | 把平台项目绑定到夸克目录：已有路径/FID、公开分享链接（服务端转存）或新建；新绑定默认所有已入网节点 read/write 7 天 |
| `quark_schedule` | 注册/删除/查询/立即执行本机定时同步（Windows 任务计划，upload/download/both，按分钟或每天定时） |
| `quark_request_link` | 向中间服务申请项目夸克传输链接（普通项目需管理员批准；P7 对已入网节点自动放行） |
| `quark_download` | 用链接直连夸克下载项目文件（默认 dry-run，跳过相同文件；>50MiB 自动走网页会话直链）；**真实执行默认异步**，返回 task_id 后用 `quark_task` 轮询 |
| `quark_upload` | 用 write 链接直连夸克上传/覆盖项目文件（不出现同名两份）；**真实执行默认异步**，返回 task_id 后用 `quark_task` 轮询；同步传 async=false |
| `quark_task` | 轮询异步夸克传输任务：status（带时间戳的阶段日志 upload_pre→sha1_states→get_upload_urls→parts→finish + 最终计数）/ list |

## 9. 文件传输与 `file_token`

### 9.1 节点 HTTP 文件服务

节点端由 AtomNode sidecar 提供，端口默认 18488，接口：

```text
GET  /health
GET  /ls?path=<远程路径>
GET  /file?path=<远程路径>
PUT  /file?path=<远程路径>
```

鉴权头：`X-Atom-Token: <file_token>`。

- token 存放在节点 `C:\ProgramData\AtomNode\file_token.txt`；这个文件默认只有 SYSTEM/Administrators 能读。
- 需要节点管理员读取后，填到 MCP 的 `config.json`：全局 `file_token` 或某个 host 条目下的 `file_token`。
- 只走节点 ZT/内网地址；不要在公网暴露 18488。
- 一个节点的 token 只对其自己的文件服务有效，不能跨节点复用。

### 9.2 当前节点状态（2026-12-16）

- `NODE-A`：`/health` 从云主机可返回 200；但 `atomops` 读不到本机 `file_token.txt`，当前 `config.json` 也没有该节点的 `file_token`，所以 MCP 的 HTTP 文件服务路径没有启用。
- 该节点 SFTP 子系统当前返回 `EOF during negotiation`（`sftp-server.exe` 存在；sshd 由自定义服务安装，`sshd_config_default` 中是相对路径 `Subsystem sftp sftp-server.exe`，疑似工作目录/相对路径问题）。
- 结论：该节点现在 **SSH 命令执行可用，MCP 文件传输工具尚未打通**。

修复方向（需节点管理员）：

1. 在节点 `sshd_config` 中把 SFTP 子系统改成绝对路径，例如：
   ```text
   Subsystem sftp "C:\Program Files\OpenSSH\sftp-server.exe"
   ```
   然后重启 `sshd`，让 `put_file/get_file/ls` 的 SFTP 回落恢复。
2. 或者读取节点 `file_token` 并配置到 MCP，让文件传输走 18488 HTTP 文件服务（推荐，速度更快且不依赖 SSH/SFTP）。

### 9.3 性能参考（历史）

2026-12-13 在配置了节点 `file_token` 的环境下实测（HTTP 18488）：

| 主机 | 上传 | 下载 |
|---|---|---|
| NODE-A | 74.1 Mbps | 69.9 Mbps |
| NODE-B | 37.9 Mbps | 74.7 Mbps |

2026-12-16 在 `NODE-A` 上，通过直连 ZT 的原始 SSH 流（不是 MCP `put_file`）传输 515.59MB 文件耗时 773.99 秒，约 0.70 MB/s，SHA256 一致。这说明大文件应优先使用 HTTP 文件服务；SFTP/原始 SSH 流不是首选。

## 10. 临时 SSH 通道

配置字段见第 5 节。行为：

- 仅在 LAN/ZT/public 全部 TCP 失败时自动申请。
- 默认 TTL 300 秒、字节上限 500MB；同一主机 10 分钟内最多申请一次（MCP 客户端限制，中间服务也可能有限制）。
- 返回的是 SSH 会话，不是文件 HTTP 服务；文件传输仍优先尝试 18488。
- 临时通道的密码/密钥由中间服务下发，工具不会把密码返回给调用者。
- 若直连路径存在但 SSH 认证失败，不会自动走临时通道；请先检查密钥/账号。
- 客户端不会直接连接 FRPS，FRPS 只由中间服务在临时通道内部使用。
- 2026-12-17：云端临时 SSH 网关的 target 已增加 `NODE-A`（node `nd-9352eb18ad7eb42d`，FRP 远端 10034），可用临时会话访问 WIN。注意中间服务在会话创建/关闭时会 `ssh_enable/ssh_disable`；多个临时会话同时存在且交错关闭会互相打断 SSH，实际测试时一次只保留一个活动会话。WIN 的 ZT SSH 仍会抖动，临时通道是兜底。

## 11. 项目协作板

项目记录直接写在**项目机器上的项目目录**里，不走中间服务数据库：

```text
<root>/_collab/entries/<YYYYMMDD-HHMMSS>-<6位hex>.md
```

- 一条记录一个文件，避免多人同时写互相覆盖。
- 文件格式：第 1 行 JSON 元数据，空一行，后面是 Markdown 正文。
- 只通过节点 HTTP 文件服务（18488）读写；**不走 SSH 回落**，所以必须配置可用的 `file_token`。
- 当前 `config.json` 没有 `file_token` 时，`project_*` 工具会返回“host 未配置文件服务”。

### 11.1 `project_submit`

必填：`host`、`root`、`title`、`body`。可选：`author`、`kind`、`status`、`paths`、`tags`、`owner`、`phase`、`progress`、`tech`、`tech_stack`、`next_steps`、`milestones`、`metrics`、`participants`、`risks`。

```json
{
  "host": "NODE-A",
  "root": "/path/to/project",
  "title": "200组本机计算跑完",
  "author": "ww",
  "kind": "progress",
  "status": "进行中",
  "paths": "NODE-A: /path/to/results - 200组结果\nBIB: /path/to/project/... - 输入包",
  "body": "## 做了什么\n- ...\n\n## 下一步\n- ..."
}
```

- `root` 必须是目标机绝对路径，形如 `E:/projects/demo`。
- `kind`：`progress`（默认）/ `plan` / `profile` / `file` / `handoff` / `decision` / `issue` / `deliverable`。
- `author` 不传时：`MODELATOM_MCP_OWNER` → `USERNAME`/`USER` → `unknown`。建议传 `人名/工具名`。
- `paths` 每行一条“机器: 路径 - 说明”；大文件只写路径。
- **图片附件（2026-12-17）**：走 HTTPS 网关（用 `project=slug` 或 `project_id=16位`，不传 `host`/`root`）提交时，`paths` 里的本机图片文件（png/jpg/jpeg/gif/webp/bmp/svg）会先上传到项目板主机的 `<project root>/_collab/attachments/<YYYYMMDD>/`，记录里改存远端路径；项目页“项目进展板”的“图示”列显示缩略图，点击看大图。图片必须能在调用 MCP 的机器本地找到；非图片路径仍按文本保存。走 `host+root` 直连的提交暂不自动上传图片。
- 限制：title ≤ 200 字、body ≤ 200KB、paths ≤ 100 行；`tech` ≤ 20000 字；结构化列表最多 60 行，每行 500 字。

### 11.2 `project_pull` / `project_view`

```json
{"host": "NODE-A", "root": "/path/to/project", "limit": 10}
```

```json
{"host": "NODE-A", "root": "/path/to/project", "since": "20261215-184012-a1b2c3"}
```

```json
{"host": "NODE-A", "root": "/path/to/project", "id": "20261215-184012-a1b2c3"}
```

- `project_pull` 按文件时间倒序，默认 10 条，最多 50 条；`since` 取比该 ID 更新的记录；默认带正文。
- 返回 `entries`、`count`、`newer`、`more`、`latest_id`，可做增量。
- `project_view` 看单条完整 Markdown。

### 11.3 结构化字段（v1.5）

`project_submit` 除基础字段外都可选；建议先提交一条 `kind=profile` 项目档案，之后用 `kind=progress` 增量更新。

| 字段 | 格式 | 说明 |
|---|---|---|
| `owner` / `phase` / `progress` | 文本 / 文本 / 0–100 整数 | 负责人 / 当前阶段 / 整体进度 |
| `tech` | Markdown（≤20000 字） | 核心技术、方法、计算口径 |
| `next_steps` | 每行 `任务\|负责人\|期限\|状态\|依赖`（后四项可省；状态 done/doing/todo 或中文；`[x] ` 也表示完成） | 下一步规划 |
| `milestones` | 每行 `名称\|状态\|日期\|说明`（状态 done/doing/blocked/todo 或中文） | 里程碑 |
| `metrics` | 每行 `指标\|值\|单位\|说明` | 数量指标 |
| `participants` | 每行 `名字\|角色\|类型`（human/agent/worker，可省，按角色推断） | 参与人与分工 |
| `risks` | 每行 `风险\|等级\|应对\|状态`（open/mitigated/done，可省） | 风险与阻塞 |
| `tech_stack` | 逗号或换行分隔 | 技术栈标签（最多 20 个） |

示例（项目档案）：

```json
{
  "host": "NODE-A",
  "root": "/path/to/project",
  "kind": "profile",
  "title": "项目档案：核心技术、团队与里程碑",
  "owner": "ww",
  "phase": "本机全量计算",
  "progress": 40,
  "tech": "## 方法\n- Amesim 制动模型 + 参数化 DOE 输入矩阵\n- 8 组本机验证后全量并行",
  "tech_stack": "Amesim, DOE, Python, PowerShell, ZeroTier, MCP, Excel, SVG",
  "next_steps": "[x] 输入简化包|ww|2026-12-15|done\n[x] 8 组本机验证|DSH|2026-12-15|done\n- 等待全量计算完成|DSH|2026-12-15 23:30|doing",
  "milestones": "输入包 | done | 2026-12-15 | ...\n全量计算 | doing | 2026-12-15 | ...\n结果汇总 | todo | 2026-12-16 | ...",
  "metrics": "DOE 组数|200|组|CAR_01_0001–0200\n工况|7|个|4 类",
  "participants": "ww|项目负责人|human\nDSH|执行 Agent|agent",
  "risks": "本机内存偏紧|中|必要时改单 worker|open",
  "body": "## 说明\n..."
}
```

控制台入口（历史）：`https://console.modelatom.cn/console.html` → 左侧“项目空间”。控制台读取节点上的 `_collab/entries`，同样依赖节点文件服务 token。

## 12. 新增主机

### 12.1 节点侧

1. 安装 ZeroTier 并加入 `<你的ZT网络ID>`；在 ZeroTier 控制台授权该设备。
2. 确认 SSH 服务/账号可用、防火墙从 ZT 网段可访问 22。
3. 把 MCP 公钥（`keys/mcp_id_ed25519.pub`）加入目标用户对应的 `authorized_keys`；`NODE-A` 这类新节点使用中央 `C:\ProgramData\AtomNode\ssh_authorized_keys\atomops`。
4. 如需文件传输/项目协作板，确认 18488 文件服务与防火墙，并把节点 `file_token` 发给 MCP 配置维护者（不要贴到群里/文档里）。

### 12.2 MCP 客户端侧

在 `config.json` 的 `hosts` 增加条目：

```json
"NEW-NODE": {
  "zt": "10.252.14.x",
  "port": 22,
  "user": "atomops",
  "file_token": "<NODE_FILE_TOKEN>"
}
```

重启 MCP 客户端，然后依次验证：

```json
{"host": "NEW-NODE"}
```

```json
{"host": "NEW-NODE", "command": "hostname & whoami", "timeout_s": 30}
```

如果本机直连失败但临时通道已配置，`ssh_exec` 会自动尝试临时通道；认证失败不会触发降级。2026-12-17 起降级范围扩展到“ZT 端口能连但 SSH 握手超时/重置/异常”（不再只认 TCP 失败）。主机可配置 `prefer_temp=true`（优先进临时通道，失败再直连）或 `temp_only=true`；临时通道仍受 5 分钟/500MB 和 10 分钟申请间隔限制。中间服务 temp-gate 现在按节点统计活动会话，只有最后一个会话关闭才下发 `ssh_disable`，避免多个 MCP 会话交错关闭互相打断。

## 13. 安全与分发

**敏感文件**：

- `keys/mcp_id_ed25519`：SSH 私钥；同时是 NODE-A/NODE-B/NODE-C 等多台节点的登录凭据。只给可信成员，单独保管。
- `config.json`：包含 `temp_api.token`（当前这份是真实 token），以及可能的 `file_token`、`cos_svc.token`、主机密码。发布或截图前脱敏。
- `dist/*.zip`：发布包可能包含 `config.json` 和 `keys/`；对外分发前确认。
- 节点 `C:\ProgramData\AtomNode\file_token.txt`：节点文件服务凭据；不要复制到公开目录。

**实现特点与风险**：

- 当前 SSH 连接使用 Paramiko `AutoAddPolicy`，不校验 `known_hosts`；链路安全依赖 ZeroTier/内网。需要严格主机指纹校验时应修改代码。
- `temp_api.insecure_tls`、`cos_svc.insecure_tls` 默认 `true`，会跳过 HTTPS 证书校验；用于内部自签证书环境。
- MCP 私钥等同于目标机 shell 访问权；临时通道 token 等同于申请临时 SSH 会话的权限；都不要写进代码仓库、日志或公开文档。
- 本 MCP 不提供固定 SSH 密码。`atomops` 的密码由节点侧随机设置/轮换；临时授权密码短时有效、用后撤销。不要向其他人索要密码，应使用密钥。
- Windows 本地管理员密码、RDP 密码不归本 MCP 管理，也不在本目录中。

## 14. 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `status` 显示 ZT 未加入/未授权 | 首次加入后未在 ZeroTier 控制台点 Authorized | 控制台授权；管理员运行 `zerotier-cli join`/`listnetworks` |
| `route_probe` 返回 `ok:false` | 本机 ZeroTier 掉线、目标未开机、地址/端口错误 | 检查本机 ZT；对目标主机 ZT 地址做 TCP 22 探测；必要时重启 ZeroTier 服务 |
| `ssh_exec` 认证失败 | 目标用户/密钥不匹配，或公钥未写入 | 检查 `host.user`、密钥路径；确认目标 `authorized_keys` 含 MCP 公钥；用本机 `ssh -i` 复测 |
| `ssh_exec` 超时 | 命令交互等待、网络慢、输出太大 | 不要用交互命令；长输出落文件；调大 `timeout_s` |
| `ssh_exec` 输出被截断 | 服务端只返回最后 20k/8k 字符 | 命令输出重定向到文件，再用 `get_file` |
| `put_file`/`get_file` 报 `EOF during negotiation` | 目标 SFTP 子系统不可用 | 管理员把 `sshd_config` 的 `Subsystem sftp` 改为绝对路径并重启 sshd；或改走文件服务 token |
| `put_file` HTTP 401/403 | `file_token` 未配置/错误/不是该节点的 token | 管理员读取节点 `file_token.txt` 并配置到 `config.json`；重启客户端 |
| `project_*` 报“host 未配置文件服务” | 没有 `file_port`+`file_token` | 配置文件服务 token；项目协作板不走 SSH 回落 |
| `temp_channel` 提示 10 分钟内只能申请一次 | 客户端限流 | 等待或修好直连；不要反复点 `temp_channel` |
| 文件传输走临时通道而不是 HTTP | 未配置 `file_token` 或 HTTP 不可达 | 配置 file_token，检查 18488/防火墙；临时通道不是文件首选 |
| MCP 服务起不来/无响应 | Python 没装 paramiko、配置 JSON 错、路径错 | 看客户端 stderr 的 `[bib-mcp]` 日志；`python -c "import paramiko"`；检查 `MODELATOM_MCP_CONFIG` |
| ZeroTier 自检 `installed=true` 但无详情 | 非管理员读不到 CLI token | 属正常降级；用 `route_probe` 或 `ssh_exec` 实际验证 |
| `cos_*` 报未配置 | 没有 `cos_svc` | 按第 8.8 节配置 COS 服务；当前目录未配置 |

## 15. 当前状态与已知限制（2026-12-16）

**已验证**：

- 本机 ZeroTier 恢复后，MCP `route_probe` 对 `NODE-A` 返回 `route=zt`、`<zt-ip>:22`。
- MCP `ssh_exec` 以 `atomops` 通过 ZT 登录成功，返回 `exit_code=0`。
- 该节点为服务模式（CLAtomNode/atom/sidecar/frpc/sshd 在 Session 0）；无固定 SSH 密码，使用 MCP key。

**当前限制**：

- `NODE-A` 的 MCP 文件传输尚未打通：SFTP 子系统 EOF；18488 文件服务 token 未配置且 `atomops` 无法读取。
- 当前 `config.json` 没有 `file_token` 和 `cos_svc`；历史 HTTP 文件服务性能数据来自配置了 token 的环境。
- 本机 ZeroTier 若掉线，LAN/ZT/public 直连都会失败；临时通道依赖云上中间服务 18095，且 10 分钟限流。
- MCP 文件工具优先 HTTP 文件服务、回落 SFTP；若两者都不可用，请先按第 9.2 节修复，不要假定会自动降级到其他文件通道。
- MCP 的 SSH 连接不校验主机密钥/指纹（`AutoAddPolicy`）；仅用于可信网络。
- `dist/*.zip` 是发布副本；如果只改动了本 README 而没有重新打包，zip 内的说明可能仍是旧版。需要分发 zip 时请重新打包（这属于打包内容变更，应先明确确认）。

## 16. 自测客户端

`test_client.py` 会启动 `server.py` 并走完整的 MCP 流程（initialize → tools/list → tools/call）：

```powershell
python test_client.py
```

注意：默认测试对象是 **NODE-A**，会以 NODE-A 的 `ww` 用户写入 `D:/mcp_test_10m.bin`，再读取并删除；不要在未确认的生产 NODE-A 上随意执行。默认还会按配置尝试文件传输，所以需要可用的节点文件服务或 SFTP。

可选：

```powershell
$env:MODELATOM_MCP_TEST_BOARD='1'
$env:MODELATOM_MCP_TEST_ROOT='C:/Temp/mcp_selftest'
python test_client.py
```

自测脚本通过 `MODELATOM_MCP_CONFIG` 使用同目录 `config.json`；不会打印私钥内容。

## 17. 版本与维护

- 当前 `server.py` 版本：**1.6.0**。
- MCP 协议：`2024-11-05`；传输：stdio；每行一条 JSON-RPC。
- 日志写入 stderr（`[bib-mcp]`）；stdout 只输出 JSON-RPC；MCP 客户端应正确收集 stderr 便于排障。
- 新增工具请直接加在 `server.py` 的 `TOOLS` 表，并同步更新本 README 的工具表和说明。
- 本说明最后更新：2026-12-17。

## 18. 常见问题（FAQ）

**Q1：使用这个 MCP 需要自己申请 SSH 账号和密码吗？**

不需要。MCP 用随包 MCP 私钥认证，SSH 账号是主机表里的 `user`（`NODE-A` 为 `atomops`，NODE-A 为 `ww`）。节点没有固定明文密码；临时授权密码是另一条可选路径，日常 MCP 不需要。Windows 本地管理员/RDP 密码不归本 MCP 管理。

手动验证（绕过 MCP，直接用同一把密钥）：

```powershell
ssh -i "<MCP_DIR>\keys\mcp_id_ed25519" atomops@<zt-ip>
```

`MCP_DIR` 指本 `mid_mcp` 目录。

**Q2：为什么 SSH 能连上，但 `put_file` / `get_file` 不行？**

`put_file`/`get_file`/`ls` 先走 18488 HTTP 文件服务，未配置 `file_token` 时回落 SFTP。`NODE-A` 当前同时遇到两个问题：SFTP 子系统协商 EOF；`file_token` 未配置且 `atomops` 读不到本机 token 文件。先按第 9.2 节修复其中一种即可。

**Q3：`route_probe` 显示直连失败怎么办？**

先确认本机 ZeroTier 在运行、已加入 `<你的ZT网络ID>`、设备已授权，目标节点在线；再检查主机表 IP/端口。临时通道自动申请的范围包括 LAN/ZT/public 全部 TCP 失败，以及 TCP 能通但 SSH 握手超时/重置/异常；如果 SSH 认证失败，不会自动走临时通道，需要先解决密钥/用户问题。

**Q4：临时通道是不是就是直接连 FRPS？**

不是。MCP 客户端不直接拼 FRPS 地址；只有中间服务发放临时会话时才由中间服务控制 FRPS。默认 5 分钟 / 500MB，客户端 10 分钟内最多申请一次。文件传输仍优先尝试 18488 HTTP 文件服务。

**Q5：怎么确认 MCP 能操作一台机器？**

依次调用 `status`（环境自检）、`list_hosts`（主机表）、`route_probe`（路线）、`ssh_exec`（执行 `hostname & whoami`）。四步都通过即可；如果 `route_probe` 返回 `route=zt` 且 `ssh_exec` 退出码为 0，说明 SSH 链路正常。

## 19. 夸克网盘传输（v1.6）

> **📖 完整使用/运维说明（含云端目录红线、误删恢复、全部工具参数、错误码排查）见本目录 [`QUARK.md`](QUARK.md)。
> 特别提醒：云端 `_待删/`（被替换的旧版本）和 `_staging/`（上传中转）不要随手删除——2026-12-18 曾因此中断上传。**

### 19.1 配置

在 `config.json` 增加（`node_token` 由管理员在中间服务「夸克授权」页面创建节点时一次性显示，写入本机配置；这是敏感凭据）：

```json
"quark_api": {
  "base": "https://console.modelatom.cn",
  "enroll_key": "qek_xxxxxxxxxxxxxxxx",
  "node_id": "qn_xxxxxxxx",
  "node_token": "qnt_xxxxxxxxxxxxxxxx",
  "insecure_tls": true
}
```

- 节点级：一个 `mid_mcp` 安装对应一个节点；`node_token` 只用于向中间服务申请权限/链接，不是夸克账号 token。
- **新电脑自助入网（2026-12-18）**：管理员在「治理 → 夸克授权 → SELF ENROLL」生成共享入网密钥（明文只显示一次，平台只存 hash）。新电脑只需在 config 写入 `quark_api.enroll_key`，不写 `node_token`；调用 `quark_enroll`，或直接调用 `quark_request_link`（缺少 node_token 时会自动入网），MCP 会换取本机独立节点 token 并写回本机 `config.json` 的 `node_id`/`node_token`。之后该电脑是独立节点，可单独撤销；入网密钥可轮换，已入网节点不受影响。入网成功后 `enroll_key` 可以保留（方便重新入网）或移除，长期凭据是 `node_token`。
- 夸克账号 token 只存在中间服务；链接被消费时，中间服务才把它（B 方案）临时交给下载/上传端。工具不会把 token 打印出来。
- 管理员在中间服务「治理 → 夸克授权」里批准，普通项目默认 1 天；到点后需要重新申请。
- 项目级自动签发：管理员可在 `platform.quark_projects` 绑定指定项目→已有夸克目录，并配置 `auto_node_id`、`auto_action`、`auto_lease_s`（最长 7 天）。`auto_node_id` 可为指定节点，或 `*` 表示**所有已入网节点**；只有指定项目的指定动作会自动签发，不需要管理员点批准；全局 `auto_approve` 仍保持关闭。试点项目已绑定 `your_project` → `project_bck/<项目目录>`，2026-12-18 起范围是 `*`（所有已入网节点），`read,write`，7 天。

### 19.2 标准流程

1. 新电脑首次先配置共享入网密钥，再调用 `quark_enroll`（或直接 `quark_request_link` 自动入网）拿到本机自己的节点 token；本地 `config.json` 会写入 `node_id`/`node_token`，后续不用再入网。
2. `quark_request_link(project="项目名", action="read", agent="...")` 申请链接。
   - `project` 对应中间服务里的夸克目录 `project_bck/<project>`；不存在会自动创建。
   - 普通项目第一次通常返回 `status: pending`（等待管理员批准，默认 1 天）；P7 对所有已入网节点自动签发 read/write 7 天租约。
   - 管理员批准后（或 P7 自动放行时）返回带权限链接（`link`）。
3. 下载：`quark_download(link=..., local_dir="D:\\...\\项目目录", dry_run=true)` 先看计划；确认后 `dry_run=false` 执行。换电脑恢复时用 `overwrite=true` 让云端最新文件覆盖本地旧文件。
4. 上传：`quark_request_link(project="项目名", action="write")` 拿到 write 链接；`quark_upload(link=..., local_dir="D:\\...\\项目目录", dry_run=true)` 先看计划；确认后 `dry_run=false` 执行。
5. 链接是 **bearer 凭证**：有效期内谁拿到都能用，可以直接交给另一台电脑的 `mid_mcp` 调用 `quark_download` / `quark_upload`；不要外传、不要写进日志。
6. 链接过期/被撤销后，重新申请；租约过期同理。

### 19.3 文件语义

- 下载默认只下“云端有、本地没有”的文件；本地已有且内容相同跳过；本地已有但内容不同列为 `conflict`，**不覆盖**，除非 `overwrite=true`。
- 上传：新文件新增；同名同内容跳过；同名不同内容先传到临时 staging，再把旧文件移到统一的 `_待删/<项目>/<run>/...`，最后把新文件移到原路径。项目目录中不会出现同名两份，也不会出现 `(1)`/`_1` 自动改名。
- 首次全量/旧备份没有 manifest 时：先向中间服务申请项目内容哈希索引（平台下载小文件算 SHA1/MD5 并缓存，`GET /plat/quark/hash/index?project=...`）。无法证明内容变化的旧文件（无 hash、无 l_shot_at、无 manifest，且 size 相同）默认记为 `skip / unverified`，**不替换**；只有显式 `allow_unverified=true` 才按旧语义替换并移入 `_待删`。size 不同可直接判定变化。夸克 open API 单文件下载上限 50MiB，超过的文件索引跳过；**下载不受这个限制**，见 19.6。
- 下载 `paths` 为精确文件路径（无通配符/目录）时，MCP 只解析并列出这些父目录，不再整项目递归 `file/list`；全项目下载仍走递归清单。
- `_待删` 不是夸克回收站：请用户以后在夸克客户端统一删除 `_待删`（会进夸克回收站），再清空回收站；系统不做自动删除。
- `.quark_sync.json` 是本地同步清单（隐藏文件，不上传）；用于跳过已同步的相同文件。`paths` 参数可按相对路径/前缀/通配符限定本次下载或上传范围。
- 下载/上传都默认 `dry_run=true`，只返回计划；确认无误后用 `dry_run=false` 执行。下载/上传字节直接连夸克，不经过阿里云。
- 夸克文件列表/上传存在秒级最终一致性；如刚上传后立即列举看不到，稍后重试。

### 19.4 边界

- 项目备份（项目备份试点）：`sync_project.py` 位于 WIN 节点 `<本地同步目录>`，默认 dry-run、`--run` 实际上传；它调用 `quark_request_link(project="your_project", action="write")` 后 `quark_upload(local_dir="<项目本地目录>")`。单向增量，不镜像本地删除；旧文件进 `_待删`。管理页入口：治理 → 夸克授权 → 项目备份。
- 2026-12-17 P7 实盘：`README_CFD.md`（30,922 bytes）已真实上传并写入 `.quark_sync.json`，二次定向 dry-run 返回 `skip (manifest)`，链接/租约为 7 天。
- 2026-12-17 夜首次全量暴露三个真实问题并已修：①夸克 `file/list` 不返回 `content_hash`，旧备份没有 `l_shot_at`，首轮 plan `replace=5635` 会把旧备份全部替换；②平台侧用 open API 下载旧文件算哈希时，超过 50MiB 返回 `download file size limit[52428800]`；③多个临时 SSH 会话交错关闭会互相关掉 `sshd`。对应修复：平台 `quark_hash_ext.py` 项目哈希索引（小文件 SHA1/MD5 缓存、大文件跳过、`POST/GET /api/platform/quark/hash/index`）；MCP `quark_transfer.py` 使用哈希索引、没有证据时 `skip/unverified` 默认不替换、size 不同才 replace、`allow_unverified` 显式强制；中间服务 temp-gate 按节点引用计数，最后一个会话关闭才 `ssh_disable`。
- 首轮全量在 upload 370 暂停后，已替换旧版本在 `_待删`；用目标项 `l_shot_at`+大小匹配本地 mtime 恢复 369 项 manifest。之后恢复的目标端状态为 370 项已处理，旧版本保留在 `_待删`。2026-12-18 起 WIN 使用 `quark_transfer_fix9.py`（标准 `sync_project.py` 已切换；原 `quark_transfer.py` 为 0 字节）；fix9 增加 FID 自动重解析/重试，续传从 manifest 850 起。
- 哈希索引实测性能：平台下载夸克 CDN 约 15KB/s（33MB 的 `CAD5450002ED1_02.stp` 4 分钟只下 3.6MB），全量 5,000+ 旧文件逐一下载不可行；因此首次基线改用 `sync_project.py --run --allow-unverified` 显式 B 语义（跳过慢哈希索引，现有备份目录不搬迁，被覆盖旧文件进 `_待删`）。2026-12-17 23:59 基线 plan `new=1100, replace=5246, skip=410, unverified=0`，run `20261217-235946-a63cc0`；上传在 850 附近因 `file/list` HTTP 400 中止，2026-12-18 用 fix9 从 manifest 850 续传，08:22 run `20261218-082204-5a8e7e` plan `new=1106, replace=4803, skip=853, unverified=0`，已开始上传。后续增量不再传 `--allow-unverified` 时回到默认 A（无法证明变化的旧文件 `skip/unverified`）。最终上传完成、无重名、`_待删` 全量核对尚未完成，因此**不把“全量上传完成”当已验证**。
- 临时通道与 Atom：中间服务 temp-gate 已修复引用计数并重启；MCP 直连失败（含 SSH 握手失败）会降级到临时通道，主机可用 `prefer_temp`/`temp_only` 控制。Atom 侧只改了 AtomRepo 源码/技能（`quark-p7-backup` skill），**未部署 Atom**；AtomNode 源码已有的 `PERSISTENT_MODE`/`_SSH_EPOCH` 逻辑与本次中间服务修复配合。
- 这一期只做夸克传输授权；SSH/ZT/FRPS/MQTT/MIO/CA 仍按现有方式，未接入本授权链。
- 下载 B 方案下节点最终会持有夸克 access token（账号级）；租约/链接期限是管理边界，不能阻止拿到 token 的节点继续调用，直到 token 失效或轮换。不要把这个链接/token 给不可信节点。
- 同名文件的分享链接/旧版本清理由用户手动处理；`_待删` 会持续占用夸克 6TB 空间，需定期清理。

### 19.5 内容哈希索引（2026-12-17）

- 平台模块 `<平台部署目录>\platform\quark_hash_ext.py`（源码副本 `quark/middle/quark_hash_ext.py`）挂在 `quark_ext.handle_get/handle_post` 前；表 `platform.quark_file_hashes`、`platform.quark_hash_jobs`。
- 节点面接口（需节点 token + 项目活动 link/lease）：`POST /api/platform/quark/hash/index {"project":"..."}` 启动/等待全量索引；`GET /api/platform/quark/hash/index?project=...` 返回 `status/partial/total/done/failed`，完成时附 `hashes`（按项目相对路径）。`paths` 可只索引指定路径（`partial=true`，节点全量不会拿它当完整索引）。
- MCP `quark_upload` 在非 `paths` 的全量调用前自动申请索引；日志为 `hash index running/ready`。平台下载小文件、算 SHA1/MD5、按 `size+updated_at` 缓存；缓存不命中才下载。夸克 open API 单文件 50MiB 上限，超过的文件计入 done 但无 hash（`failed` 不增加）。
- 平台下载索引是中间服务开销最大的一步；首次全量会读取旧备份，后续命中缓存。节点仍然只在本地上传/覆盖，字节不经过阿里云。

### 19.6 自助入网与 >50MiB 直连下载（2026-12-18）

- 新电脑配置：`quark_api.enroll_key` + `quark_api.base`，不写 `node_token`。首次 `quark_enroll` 或 `quark_request_link` 会自动向平台 `/plat/quark/enroll` 换本机独立节点 token，并写入本机 `config.json`；`quark_enroll` 返回不含 token。管理页「SELF ENROLL」可生成/停用共享密钥；平台只存 `enroll_key_hash`。P7 的自动范围为所有已入网节点（`auto_node_id='*'`），`read,write` 7 天；`auto_approve` 仍关闭。
- 大文件原因：夸克 open API 对 >50MiB 文件返回 `download file size limit[52428800]`；PC 网页浏览器 UA 的 `file/download` 返回 `23018 download file size limit`；使用 PC 客户端 UA（`quark-cloud-drive/2.5.56 ... Electron/18.3.5.12 ...`）可拿直链。网页 FID（32 位）与 open API FID（`~...|...` 或 100 位）不同，不能用 open FID 直接换网页直链。
- 节点面接口：`POST /api/platform/quark/web/download-url`，body 含 `link`、`rel_path`、`size`。平台按项目 `folder_path + rel_path` 在夸克网页目录树解析 32 位 FID，使用客户端 UA 取临时下载 URL，并只返回 `url`、`cookie: __puus=...`、`user_agent`。平台保存完整网页会话；节点不接触完整网页 Cookie，`__puus` 只用于该次 CDN 下载，不写入节点配置。
- 网页会话：`<平台部署目录>\platform\quark_web.py`；重新登录命令（云主机）`python quark_web.py login --timeout 600`，输出 QR 到 `web_login_qr.png`，状态 `web_login_status.json`，Cookie 到 `<平台部署目录>\quark\web_session.json`。登录后必须补 `__puus`（`file/sort` 会下发）；无 `__puus` 时 `quark_download` 报 `WEB_SESSION_INCOMPLETE`。CDN 无 Cookie 返回 412，带 `__puus` 返回 206。
- 实测：P7 `cabin_cad/p7_fill/CAD5450004ED1_02.stp` 55,377,533 字节，MCP 真实下载 20.0s，SHA1 `a1d160daa0593f4f42ea3e92305bcbfc0c43569c` 与 WIN 本地源文件一致；小文件 `cabin_cad/_verify_fill.log`（86 字节）走 open API 4.1s 回归通过。测试用节点/临时目录不属于生产备份，最终清理；未删除 `_待删`。
- `quark_download` 的 `paths` 为精确文件路径时只解析父目录；全项目下载仍递归列目录。

### 19.7 所有项目的绑定 / 二维码授权 / 定时同步（2026-12-18）

- **绑定**：`quark_project_bind(project, mode, ...)`；`mode=existing` 传 `folder_path`（或 `folder_fid`）复用已有目录；`mode=share` 传 `share_url`（可选 `share_passcode`），平台用网页会话取 stoken 后走 open API `/open/v1/share/saveas` 服务端转存进当前账号，异步返回 `source_status=importing`，再调一次查 `ready/failed`（失败看 `source_error`；**自家分享会被41017 拒绝**）；`mode=create` 传 `create_path`（默认 `project_bck/<project>`）新建。新绑定默认 `auto_node_id='*'`（所有已入网节点）、`read,write`、7 天；可用 `auto_node_id`/`auto_enabled` 覆盖。管理页 PROJECT BINDINGS 表单、项目页「绑定夸克网盘」卡与本工具是同一接口；节点面用节点 token 调 `/plat/quark/projects/bind`，`bound_by` 记 `node:<id>` 并写审计。
- **二维码授权（共用一个夸克账号）**：项目页「二维码授权」或管理页项目行「二维码」→ 平台生成二维码并轮询扫码；成功后刷新平台网页会话（大文件下载依赖它），授权状态写到项目行 `qr_status/qr_account/qr_expires_at`（约 7 天）。二维码过期未扫会自动换新码（面板续码），`ok/canceled` 才停。**真人扫码端到端已验证（2026-12-18 10:46）**：`qr_status=ok`、账号昵称落库、网页会话同刻刷新（`__puus` 保留）、审计 `quark.project.qr_login` 写入。节点侧不需要也不接触网页 Cookie；`quark_download` 的 >50MiB 通道照旧只拿 `__puus`。
- **定时同步**：`quark_schedule action=set`（`project`、`local_dir` 必填；`direction=upload|download|both` 默认 upload；`interval_s` 秒（≥300）或 `daily_time=HH:MM`；`paths`、`overwrite`、`enabled` 可选）→ 平台落 `platform.quark_schedules` + 本机创建 Windows 任务 `QuarkSync_<project>`（包装 `quark_sync_<project>.cmd`，日志 `quark_sync_<project>.log`）。任务执行 `python quark_transfer.py --sync-schedule <project> --config <config>`：读平台记录 → 按方向自动申请链接 → 执行 `quark_upload`/`quark_download` → 回报 `last_status/last_error/last_counts`。`action=run` 立即跑一次，`action=list` 查询，`action=remove` 同时删平台记录与本机任务。管理页 SCHEDULES 表展示节点/方向/周期/最近运行。
- 实测（2026-12-18）：create/existing/share 三种绑定、外部公开分享转存（3.67MB xlsx，ready 后文件名+大小核对一致）、二维码 start→waiting→PNG→cancel、MCP set→run 上传 2 文件（20.1s）与下载 2 文件（4.7s）、list `last_status=ok`、remove 任务删除成功；**周期任务无人工触发实测**：`/sc minute /mo 5` 注册后到点自动执行并回报 `last_status=ok`（Next Run 正常滚动）；管理页/项目页浏览器测试 `quark/test_project_bind_ui.js` 全过（0 异常）。


## 在线平台接入（Token/CA 线上下发，可随时吊销）

本地 `config.json` **只放启动 Token**（`platform.startup_token`）；
所有**授权 Token 与 CA 由平台在线 HTTP 下发**，平台侧可一键断供：

```
启动Token(config) --POST /plat/console/mcp/token--> 授权Token(1小时, 平台签名)
授权Token --> GET  /plat/console/mcp/catalog   线上MCP目录(Adams/Abaqus/StarCCM/Ansys…21个511工具)
           --> POST /plat/console/mcp/exec     执行线上工具(策略+审计)
           --> GET  /plat/console/mcp/approvals 待审批(只读——MCP只能申请/查看,不能审批)
           --> GET  /plat/console/mcp/kg       知识图谱(经中间服务 /api/knowledge/graph)
```

- 401/403 自动重换一次 Token（过期/被吊销场景）；
- **断供方式**（平台任一即可，秒级生效）：
  1. 轮换 `platform.settings.mcp_startup_hash` → 拒发新 Token（工具立即 `token_failed`）；
  2. 吊销 `platform.sessions` 中对应 jti → 当前 Token 立即失效；
  3. 提升 `session_epoch` → 全部已发 Token 失效。
- CA：平台配置 `platform.settings.mcp_ca_pem` 后随 Token 响应下发；`config.platform.ca`
  填 PEM 内容或文件路径即启用证书校验（当前 `insecure_tls=true` 与既有部署一致）。

新增工具：`mid_mcp_catalog` / `mid_mcp_exec` / `mid_approvals` / `mid_kg`（v1.7.0）。


---

## 登录与夸克用户权限（v1.8.0，2026-12-24）

> 本版**只改 MCP 源码**（server.py / quark_transfer.py / config.example.json）；中间服务、平台、官网等线上部署未动。

### 1. 登录（强制，没有账号不能用）

- 除 `login` / `register` / `logout` 外，**所有工具必须先登录**；未登录调用直接返回 `isError`：
  `未登录：MCP 必须先用 login 工具提供用户名和密码才能使用…`
- `login {username, password}`
  - 中间服务 `POST {auth.mid_base}/api/login`（默认 `https://ai.modelatom.cn`）→ 身份/分组（JWT 7 天）
  - 同名账号登平台 `POST {platform.base}/plat/auth/login` → 平台会话（**夸克权限需要**）
  - 会话写 `config 同目录/auth_session.json`（chmod 600；过期自动要求重新登录）
- `register {username, password, display_name?}`
  - 中间服务 `/api/register` 必建（账号在中间服务注册）；随后**尽力**创建同名平台账号
  - **平台注册要求邮箱格式**：非邮箱用户名会失败并返回 warning——此时中间服务登录可用，但夸克文件夹功能不可用（用邮箱格式注册即可）
  - 已有同名同密账号 → 直接登录、不重复创建（缓解中间服务 register 缺少用户名唯一校验的问题；该唯一性问题属中间服务侧，建议专家补）
- `logout` → 删除本机会话
- **无人值守**（定时任务 / agent 自动化）：`config.json` 增加
  `"auth": {"username": "...", "password": "..."}` → 缺会话时自动登录；不配则必须先人工 login
  （⚠ 部署注意：这会改变旧的“免登录调用”行为，已有自动化需配 auth 或先 login）

### 2. 夸克：只能拉取/上传自己有权限的文件夹

- 权限来源：平台 `GET /plat/console/quark/projects`（按登录账号的分组授权，
  返回含 `group_id`/`folder_path`）——管理员=全部项目；普通账号=其所属组的项目，无组=空。
- `quark_my_folders {}` → 列出**当前登录账号有权限的夸克文件夹**（project_key/name/folder_path/group_id…）
- `quark_ls {project, path?, recursive?, size?}` → 列有权限项目里的目录内容
  - path 相对项目根（如 `sub/dir`）；recursive 默认 false；size 默认单层 200 / 递归 500，上限 1000，
    超限 `truncated=true`；单页请求上限 100/次（自动翻页）
  - 内部走 read 链接（自动放行项目即签发；需审批项目返回 pending）
- **强校验点**（登录态下，项目不在权限集 → `QUARK_NO_PERMISSION`）：
  `quark_request_link`、`quark_download`（redeem 后按 meta.project）、`quark_upload`；
  `quark_projects` 登录态下也只返回有权限项目（与 quark_my_folders 同源）
- `quark_upload` 的 `local_dir` **支持单文件**（传文件路径；以父目录为根、paths=文件名，
  manifest 记在同目录 `.quark_sync.json`）与文件夹（原行为）
- 权限查询结果缓存 60 秒/账号
- **定时同步 / CLI 独立调用**（无登录会话）沿用原节点级权限，行为不变

### 3. 版本与自检

- `initialize.serverInfo.version = 1.8.0`；启动日志 `started v1.8.0 (auth+quark-user-scope)`
- 自检：`e2e` 覆盖未登录拒绝 / login / register（已存在与新建）/ quark_my_folders /
  quark_ls 真实列目录 / 无权限拒绝（非授权账号）/ logout 后再拒绝

### 4. 已知边界（诚实记录）

- 中间服务 `/api/register` 无用户名唯一校验（实测可建重复 admin）——MCP 侧做了
  “同名同密不重复创建”缓解；唯一性修复需中间服务侧（不在本包范围）
- 平台账号与中间服务账号是两套存储，靠“同名同密”打通；仅中间服务账号存在时夸克不可用
- 告警/审批等中间服务侧数据不随本 MCP 变化

## 项目协作与控制台工具（v1.9.1，2026-12-26）

### 1. 登录：账号密码同时拿两套会话

- login {username, password, platform_email?}：中间服务 /api/login（username+password）+ 平台 /plat/auth/login（email+password）。平台登录默认用 username 当邮箱；不一致时传 platform_email。
- 平台会话用于：quark_*（夸克权限）、collab_*（项目协作）、console_*（网页控制台动作）。若 platform_session=false 或带 warning：平台账号不存在/密码不一致，这些工具不可用，请用注册邮箱登录。
- 仍要求先登录才能调用其他工具；logout 清本地 uth_session.json。写入类工具必须带 confirm=true。

### 2. collab_* 项目协作（41 个）

= 专家 collab_tools.py 的 37 个（平台 v1.4 新增 plan / create_stage / approve_stage / plan_task / close_project / resources / compute_result 共 7 个）+ 我们补充 4 个（算力审批、设备授权）：

- 身份：collab_me、collab_agent_list、collab_agent_revoke（设备清单/撤销；账号登录不依赖设备授权）
- 组/项目：collab_groups、collab_create_group（自助协作组 team_xxx）、collab_create_project、collab_projects（旧登记项目）、collab_open
- 阶段/排期/结题（平台 v1.4 新增）：collab_plan（阶段顺序与验收/结题状态）、collab_create_stage、collab_approve_stage（阶段验收，不可撤销）、collab_plan_task（改截止日/优先级/阶段）、collab_close_project（结题，不可撤销）
- 邀请/成员：collab_inbox、collab_invite（email 或 account_id 二选一，role=engineer|reviewer）、collab_respond、collab_members、collab_remove
- 任务/评审：collab_tasks、collab_task、collab_create_task（engineer_id 用成员编号；省略 reviewer_id 由经理验收）、collab_transition、collab_submit、collab_review、collab_file、collab_events、collab_access
- 算力：collab_compute_request、collab_compute_status、collab_compute_requests（资源组负责人查看待批）、collab_compute_decide（批准/拒绝）、collab_compute_revoke、collab_enqueue
- 资源/温升（平台 v1.4 新增）：collab_resources（本项目接入的工作站/核数/单次时限）、collab_compute_result（取回温升曲线/工况/日志/摘要）
- 维护/归属：collab_maintenance、collab_ownership_catalog|groups|proposals|propose|resolve

说明：协作组（team_xxx）只做分工、不带资源；有资源的是资源组（g-xxx，console_groups 申请/管理员批准）。所有写操作由平台按登录账号和项目角色校验，MCP 只转发。

### 3. console_* 网页控制台动作（10 个）

| 工具 | 覆盖的网页动作 |
|---|---|
| console_me | 控制台会话 + 资料/所在组/功能权限 |
| console_approvals | 申请单列表 + 审批（id/approve/comment） |
| console_access | 权限与治理：me / request / cancel / requests / decide / accounts / grant |
| console_groups | 我的组 / 申请新组 / 全部组 / 中间服务分组 / 建资源组 / 停用 / 组 ZT-ET 网络读与写 |
| console_nodes | 实时与中间服务节点 / Agent 接单开关 / SSH 申请·查看·批准·拒绝·断开 |
| console_tasks | 实时任务 / 排队 / 详情 / 预检 / 派发 / 取消 / 重试 |
| console_sessions | 登录会话 list / revoke_one / cleanup / revoke_all |
| console_live | 总览 summary / keys / mcp / usage / alerts / metrics / fleet / resources / project / audit |
| console_catalog | 网页接口清单（分组+方法+用途），可按 category 过滤 |
| console_api | 通用：/plat/*（平台会话）或 /mid/api/*（旧运维控制台，中间服务会话）；GET 直调、POST 需 confirm=true；登录/注册/退出/mcp token/事件流已禁止 |

说明：console-next 网页用户态接口是 /plat/*；旧 console.html 运维控制台是 /mid/api/*（如 /mid/api/alert/list、/mid/api/registry/hosts）。MCP 用登录人身份转发，权限=该账号在网页上的权限（管理员接口非管理员会 403）。

### 4. 版本与自检（2026-12-26）

- initialize.serverInfo.version = 1.9.1；工具总数 **86**（旧 35 + collab_* 41 + console_* 10），启动日志 started v1.9.1 (...)。
- v1.9.1（2026-12-26）：collab_tools.py 升级为专家 2026-12-26 合并版（37 个工具，跟随平台协作 v1.4）；新增 7 个工具见第 2 节；其余不变。线上 v1.9.0 未包含这 7 个工具。
- 	ool_specs() 修复：schema 值可为对象（如 quark_task 的带 description 字段）也生成合法 JSON Schema。
- 本地实测 2026-12-26（admin 会话、只读）：	ools/list 79 个且 schema 全部合法；collab_me/groups/inbox/compute_requests/agent_list、console_me/live/nodes/tasks(preflight,queue)/groups(mid,netcfg)/access(me)/approvals(list)、console_api GET /plat/groups、/plat/access/me、/mid/api/alert/list、/mid/api/registry/hosts 均成功；写工具缺 confirm 被拒（未发起写请求）。
- 未验证：正式写操作（建组/邀请/派任务/审批等）未在正式库执行；按账号角色与网页相同的服务端权限校验，建议先用测试账号走一遍。
