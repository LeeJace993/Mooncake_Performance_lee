# VSegment ReadCache Service v3

## NoF VSegment v3

rank 每卷 7 个成员，recall 每卷 4 个成员。两套默认使用 2 MiB stripe、120022106112 字节的 member extent。每个 partition/profile 默认预建一个卷。使用含 `--vsegment_initial_count` 的 master 构建后，可通过对应 service.json 的 `VSEGMENT_INITIAL_COUNT` 配置预建数。使用小 extent 可单独验证动态扩容。活跃 master 管理端口 17702 的 `GET /vsegment/layouts` 返回本机当前 ACTIVE 卷的有序成员，供 mp-yh 在测量边界取样。


v3 使用包含随机 psegment 选择改动的 NoF master 镜像。构建时需把已修改的
`mooncake-vesegment` 源码同步到编译容器，并重新编译、打包及分发 runtime 镜像。
随机选择在 master 创建 vsegment 时执行，无需额外启动开关。

rank 和 recall 的 `service.json` 均提供 `VSEGMENT_MEMBER_EXTENT_SIZE`，
默认 `120022106112` 字节，约 111.78 GiB。计算基于本轮小盘实际容量
`3840755982336 / 32`，向下按 2 MiB stripe 对齐。
参数经 start.sh、master YAML 环境变量传入 master。
rank 的 SSD_COUNT/member_count 为 7/7，recall 为 4/4，每节点两个 recall target 各导出两盘。
member_count 可通过现有 `VSEGMENT_MEMBER_COUNT` 调整。

两组服务的远端部署 workspace 使用 vsegment-readcache-v3 后缀。
已有 WebUI 实例可能保留旧变量，需要核对实例中的 extent 和镜像版本。
已发布的 etcd quota 与已创建的 vsegment 保存原有 extent 和成员布局。
新配置对照应使用按实验清理流程重新规划的 quota，并确认实际 profile 值。

Service 的显式 `MOONCAKE_IMAGE` 或 `TAG` 可用于指定新镜像。
镜像选择、分发方式沿用 v2。Service 按原有 MOONCAKE_IMAGE/TAG
及最新 tar 发现逻辑选择镜像，配套 MP 的 NoF cluster 配置通过
`k8s.image` 显式指定完整镜像 tag。

Store Pod 按每个导出 namespace 的 `block_size × num_blocks` 注册完整容量。0826 的 6 节点快照中，rank 每 Pod 7 块 SSD，合计 24.45～31.44 TiB；recall 每 Pod 2 块 SSD，合计 6.99 TiB。每个 partition 在每块小盘上的配额可提供一个当前大小的 extent。每卷从不同 SSD 各取一个 extent，逻辑容量为 rank 782.46 GiB、recall 447.12 GiB。32 个 partition、一个 NoF profile 且 initial count 为 1 时，每套服务预建 32 个卷，后续按需建卷。

以下为继承的使用说明与历史记录。

# Services-Deployment

## ReadCache v2：Store / client CPU 互不重叠

v2 从同目录两套 ReadCache v1 复制，保留原 YAML 配额和 C++ 负载参数，只调整业务进程绑核。
历史 outputs、进程状态账本、运行目录和 Python 缓存未复制。v1 保持原样。

| 每节点业务 Pod | 数量 | 每 Pod 逻辑 CPU | 普通内存 | 执行方式 |
| --- | ---: | ---: | ---: | --- |
| rank Store | 1 | 8 | 16 GiB | 6 个 reactor 在自己的 8 CPU 内运行 |
| recall Store | 2 | 8 | 24 GiB | 每个 Store 各有 6 个 reactor |
| rank client | 2 | 16 | 64 GiB | 同 Pod 的 writer / reader 共用 16 CPU |
| recall client | 6 | 16 | 64 GiB | 同 Pod 的 writer / reader 共用 16 CPU |

以上是 formal rank + recall 同时运行的配置，合计每节点 **152 个逻辑 CPU**。
脚本读取节点 `/sys/devices/system/cpu/online` 和 `thread_siblings_list` 生成一致的分配；
CPU 0、1 及其 SMT 同核线程预留。不同业务 Pod 的 CPU 集合不相交，SMT 同核线程也不会分给不同 Pod。
节点在线 CPU 不足，或 Kubernetes cpuset 不包含完整分配时，启动明确失败；不会退回共享 CPU。
这里使用进程/线程 affinity，不修改 kubelet CPU Manager、cgroup 配额或宿主机隔离配置。

例如，无 SMT、在线 CPU 为 `0-191` 时（实际以节点拓扑和报告为准）：

| CPU 组 | 逻辑 CPU | reactor CPU |
| --- | --- | --- |
| store-rank-0 | 2-9 | 2-7 |
| store-recall-0 | 10-17 | 10-15 |
| store-recall-1 | 18-25 | 18-23 |
| client-rank-0 / 1 | 26-41 / 42-57 | — |
| client-recall-0 / 1 / 2 | 58-73 / 74-89 / 90-105 | — |
| client-recall-3 / 4 / 5 | 106-121 / 122-137 / 138-153 | — |

client 编号根据 **实际宿主节点上的 Pod 名排序**确定，不依赖打乱的实例序号。
启动 shell 在 SDK / SPDK 初始化前设置 affinity，子进程和新线程继承；client 实例 JSON 的
`cpu_affinity` 同时填入完整 16 CPU。SPDK daemon 的 PID 会单独记录，校验覆盖其全部 reactor 线程。

### 执行这轮对照

管理端先将原 v1 运行目录中的真实 `cluster.json` **原样复制**到 v2 根目录。
该文件被 `.gitignore` 忽略，git 拉取不会包含它；不要用 `cluster.example.json` 覆盖原有连接配置。
在 v2 根目录执行（目录名按实际路径调整）：

```bash
# Linux
cp ../Services-Deployment-main-bare_nof_add_readcache_v1/cluster.json ./cluster.json
```

```powershell
# Windows PowerShell
Copy-Item ..\Services-Deployment-main-bare_nof_add_readcache_v1\cluster.json .\cluster.json
```

1. 先在原管理端停止 v1 测试及整个 `k8s-3-pressure` 服务，再停止旧 rank / recall Services。
   v1 / v2 使用相同 namespace 和服务名，必须先后运行；不要同时运行两套管理端任务。
2. 使用 **v2 Service 目录**重新部署并启动 rank、recall 两个服务（包括新的 `scripts/` ConfigMap）。
   `STORE_PER_NODE` 保持 rank=1、recall=2，`TARGET_CPU_MASK=auto`。
3. 缓存参数照上一轮手动填写，CPU 绑核不会启用缓存。默认仍是 `NOF_READ_CACHE_MIB=0`。
   要做同条件 R0，应原样带入上一轮的 `NOF_READ_CACHE_MIB`、`NOF_READ_CACHE_ENABLED`、
   `NOF_READ_CACHE_POPULATE_ON_WRITE`、写 ACK 等设置；无 wrapper 对照仍用 `MIB=0`。
4. 若上一轮带 CPU / 内存压力，使用 **v2 的 `k8s-3-pressure`**恢复相同压力参数。
   CPU 仍为 4 workers、50% load，但通过 `taskset` 限制在各 Store 自己的 8 CPU 内。
   内存压力的 Pod、CPU / 内存配额与 v1 一致；master、etcd、内存压力及系统进程未做独立绑核。
5. 使用 **v2 MP 目录**，选择原先的 NoF rank / recall kvtest 并行实验及对应
   `cluster.{2node,16node}-nof-{rank,recall}.json`，负载、时长和 QPS 保持上一轮值。
   这四个 profile 已启用 `k8s.cpu_isolation=disjoint-v2`。

v2 支持现有 NoF kvtest 的 split-pod / dual 模式；使用这四个隔离 profile 运行 basic / pipeline
会明确拒绝。两套 Store Service 都应已启动。MP 在健康检查通过、`/start` 前检查实际线程的
CPU 集合、每 Pod 8/16 CPU 数量、节点拓扑指纹和交集，将证据保存为各场景日志目录的
`cpu_affinity_v2.json`；任何校验失败都会终止该场景。

本次无需因绑核重编 SPDK / C++ 镜像；继续使用与上一轮相同的镜像。
普通内存、大页、iobuf、缓存默认值、C++ worker / qpair / 并发及 workload JSON 均保持原值。

继承的 IO slot、stripe 与自动大页预算见 [IOBUF-V4](IOBUF-V4.md)。

集群服务部署管理工具：Windows/Linux 管理端 + openEuler aarch64 节点集群。

通过 WebUI 或 REST API（供 AI Agent 调用）在集群节点上远程**部署 / 启动 / 停止 / 重启**服务，
日志始终保存在节点侧并按启动时间归档，支持从管理端**实时查看**。

```
┌───────────────┐   HTTP/WS    ┌─────────────────────┐    SSH/SFTP    ┌──────────────────┐
│  管理端 PC     │ ───────────► │  Backend (本项目)    │ ─────────────► │  集群节点          │
│  • 浏览器WebUI │              │  FastAPI + asyncssh │                │  openEuler aarch64│
│  • Agent      │              │  REST API + WS      │                │  零依赖：仅 bash   │
└───────────────┘              └─────────────────────┘                └──────────────────┘
```

节点侧**无需安装任何 agent**，所有操作经 SSH 完成（要求已配置免密登录）。

## 快速开始

### 1. 安装依赖（管理端，Python ≥ 3.10）

```bash
pip install -r requirements.txt
```

### 2. 配置集群

从 v1 迁移时，按上面的步骤原样复制现有真实 `cluster.json`。只有首次配置、没有旧配置时，才复制样例并按实际环境修改：

```bash
cp cluster.example.json cluster.json   # Windows: copy cluster.example.json cluster.json
```

`cluster.json` 内容：

```json
{
  "defaults": {
    "username": "root",
    "port": 22,
    "private_key": "~/.ssh/id_rsa",
    "connect_timeout": 10
  },
  "nodes": [
    { "name": "node1", "ip": "198.51.100.18" },
    { "name": "node2", "ip": "198.51.100.19", "port": 2222, "username": "openeuler" }
  ]
}
```

- `defaults` 提供全局默认值，节点内同名字段可覆盖（`name` / `ip` 必填）
- `private_key` 指向管理端私钥文件；若不存在则回退到 ssh-agent / 默认密钥
- `sudo`（默认 false）：普通用户部署时，端口监控等特权操作经 `sudo -n` 提权；节点级可覆盖

### 3. 启动后端

```bash
python -m webui.backend.main --host 127.0.0.1 --port 8310
```

- 打开 `http://127.0.0.1:8310`（WebUI）或 `http://127.0.0.1:8310/docs`（OpenAPI 文档）
- 需要局域网其他机器（如 Windows PC 的浏览器 / Agent）访问时，改用 `--host 0.0.0.0`
- `--host` / `--port` 也可经环境变量 `HOST` / `PORT` 指定（命令行参数优先）
- 已内置优雅关闭超时（5s）：开着日志/监控页面时 Ctrl+C 也能可靠退出
- 仓库已附带构建好的 WebUI（`webui/backend/static/`）；如需修改前端：`cd webui/web && npm install && npm run build`

## 服务定义：`services/<服务名>/`

每个服务一个目录，包含 `service.json` + 启动脚本（+ 可选停止脚本/配置文件）：

```json
{
  "name": "etcd",                             // 必须与目录名一致
  "description": "etcd 集群",
  "nodes": ["node4"],                         // 目标节点白名单：空/缺省 = 全部节点；配置后仅允许列出的节点
  "allow_duplicate_start": false,             // 重复启动保护（默认开启）：同节点已有运行实例时拒绝启动
  "workspace": "/data/services/etcd",         // 必填：该服务在各节点上的部署根目录（所有节点同一路径）
  "start": {
    "script": "start.sh",                     // 服务目录内相对路径
    "args": [],
    "log": "etcd.log"                         // 日志文件名（存入 logs/<run_id>/ 下）
  },
  "stop": { "script": "stop.sh", "timeout": 10 },  // script 可省略 → 默认按 PID kill
  "deploy": { "files": ["start.sh", "stop.sh"] },  // 可省略 → 下发全部文件（service.json 除外）
  "variables": { "ETCD_PORT": "2379" }        // 默认环境变量，启动任务时可覆盖
}
```

- 模板：`services/example/` 含全部字段示例与逐字段说明（README.md），不出现在服务列表、不可启动
- 新建服务：WebUI「服务管理 → 新建服务」输入名称即可（自动克隆 example 模板），或手动复制 example 目录
- 隐藏标记：`"hidden": true` 的服务仅作模板，列表不显示、接口拒绝启动

**服务与实例**：服务是模板（配置+脚本）；**创建实例**（仅服务级，可选"立即启动"）后，每个 (服务, 节点) 成为一个**实例**，并拥有固定的 run_id 与日志目录。实例是操作单位：

**变量冻结**：创建实例时，service.json 的 `variables` 默认值与任务覆盖值合并为**完整变量快照**，保存在实例记录中（`GET /api/instances` 可查看）；该实例后续**启动、重启原样沿用**快照——此后修改 service.json 默认变量不影响已建实例。启动任务显式携带 `variables` 时会合并生成新快照并更新实例记录。升级前创建的旧实例无快照，沿用当前默认变量，直至某次显式携带变量的启动后冻结。WebUI「变量覆盖」表单按服务保存在浏览器本地（localStorage），跨访问保留上次填写值。

**启动参数冻结**：同理，创建实例时把 service.json 的 `start.args` 静态参数与你填写的追加参数合并为**完整参数快照**，后续启动 / 重启原样沿用；启动任务显式携带 `args` 时会**替换**快照（需传完整参数表）。启动时日志会写入实际启动命令提示行（含参数与变量个数，不含变量值）。WebUI「启动参数」输入框同样本地记忆。

**服务删除后的实例**：实例在创建 / 每次启动成功时会把停止所需配置（workspace、`stop.script`、`stop.timeout`、日志文件名）冻结到实例记录。**服务配置被删除后，其实例仍可正常「停止」「删除」**（按当时配置走完整组杀 + stop.sh 管线），但**不可再启动 / 重启**（`start` / `restart` 返回错误）；实例列表中以「配置缺失」标签提示。服务存在时，旧实例会在探活时自动补齐该快照。服务级「清理」需要当前服务配置，服务删除后不可用，请手动清理节点目录。

## 实例状态机（严格状态流转）

| 状态 | 含义 | 允许操作 |
|---|---|---|
| 未部署 | workspace 缺失 | 启动（重新部署）、删除 |
| 未启动 | 已创建未运行 | 启动、删除 |
| 启动中（瞬态） | 部署+启动执行中 | 无（等待；超 600s 卡死自动收敛，或手动「解除」） |
| 运行中 | 进程（组）存活 | 停止、重启（链接停止→启动）、删除（链接停止→删除） |
| 停止中（瞬态） | 组杀 + stop.sh 清理执行中 | 无（等待；超 600s 卡死自动收敛，或手动「解除」） |
| 已停止 | 停止流程完成的干净态 | 启动、删除 |
| 删除中（瞬态） | 注销执行中 | 无（等待；超 600s 卡死自动**补完删除**，或手动「解除」） |
| 已完成(0) | start.sh 自然退出且退出码 0（自动清理已执行） | 启动、删除、停止（重跑清理） |
| 异常态(码=N/无码) | 进程自行退出（非零）或被外部杀死；**不自动清理** | **仅停止**（归一后才能启动/删除） |
| 部署中（心跳派生） | 进程存活且 `run/deploy.status=STARTING` | 同运行中（停止/重启/删除；不可启动） |
| 异常中（心跳派生） | 进程存活且 `run/deploy.status=DEGRADED`（启动超时或持续异常，脚本仍在监测） | 同运行中（停止/重启/删除；不可启动）；工作负载恢复后自动回到运行中 |


| 操作 | 语义 |
|---|---|
| 创建（服务级） | 生成实例与固定 run_id、日志目录；可选立即启动；已存在则拒绝；默认+覆盖变量、静态+追加参数合并冻结为实例快照 |
| 启动 | 部署 + 续写启动（API 直接 start 不存在的实例会自动创建） |
| 停止 | 走「停止中」：系统先整组终止进程（指纹校验+组杀，无需也不应在 stop.sh 里 kill），成功后执行 stop.sh 应用清理 → 已停止；异常态/已完成停止时 kill 幂等空跑、stop.sh 照常执行 |
| 重启（仅运行中） | 链接「停止→启动」：完整停止管线 → 同 run_id 续写启动；停止失败中止并如实报错，等待用户排查后重新操作 |
| 删除 | 未启动/已停止/已完成/未部署：直接注销（节点文件保留）；**运行中：链接「停止→删除」**（走完整停止管线，停止正常完成后才注销；停止失败则删除中止、实例保留可重试）；异常态须先停止归一 |
| 解除（瞬态卡死） | 实例卡在启动中/停止中/删除中超过 600s（通常是后端中断/崩溃遗留）时，按节点实际状态收敛：进程存活→运行中、已退出→已停止/异常、删除中→补完删除；也可等待 600s 自动收敛 |
| 清理（服务级） | **仅当节点上不存在实例时允许**（请先删除实例）：整目录删除该服务在各节点部署过的全部 workspace（含历史目录与日志），恢复节点至部署前。每目录三重防护：无 `logs//run/` 系统标记 → `SKIP` 拒删；残留 pid 且进程存活 → `REFUSE`；不存在 → `MISSING` 视为已清理。命令与结果记录于任务详情（即清理日志），支持补录部署历史之外的旧目录 |

## 清理状态列（与主状态解耦）

实例表新增「清理状态」列，仅描述 **kill + stop.sh 管线**的最近一次执行结果：`— / 执行中 / 正常 / 清理失败(N) / 停止失败 / 未清理`。数据源为节点 `cleanup_code`（最近一次 stop.sh 退出码，自动与手动路径双写）+ `cleanup_codes.log`（历史）+ 手动停止结果。**仅展示，不影响任何操作门禁**——清理失败时可对已完成实例执行「停止」重跑清理。

- **stop.sh 只做应用层清理**（如拆除集群）：手动停止时在进程终止后执行；start.sh **自然退出（含非零退出）后自动执行**完成清理（被停止/杀死的路径不触发自动执行）。两条路径执行 stop.sh 时均**注入该实例的环境变量快照**（手动停止用实例快照，旧实例回退 service.json 默认值；自动清理继承启动时注入的环境），行为一致
- 异常态不自动清理；必须先「停止」进入已停止（期间执行清理），才能启动或删除
- **部署历史**：系统记录每个 (服务, 节点) 部署过的全部 workspace（`data/deploy_history.json`），更换目录后旧目录仍会被「清理」覆盖——`GET /api/services/<名称>/history` 可查
- 停止与自动清理的过程全部写入实例日志（`停止实例` / `自动清理 (stop.sh)` 分隔符 + `$ kill` / `$ bash stop.sh` 执行提示行 + 输出）

**日志续写**：同一实例多次启动共用 `logs/<run_id>/<日志文件>`，每次启动前写入分隔符行 `===== [时间] 实例启动 =====`；退出码记录于 `exit_code`（最近一次）与 `exit_codes.log`（历史，时间+码）。适合运行至完成的任务（如编译）：实例状态直接给出退出码。

**节点目录布局**（`workspace` 即服务根目录）：

```
<data/services/etcd>/
├── start.sh ...            # 下发的服务文件
├── logs/
│   ├── 20261025-153045/master.log    # 每次启动独立归档，永不覆盖/续写
│   └── 20261025-161230/master.log
└── run/
    └── etcd.pid                           # 最近一次启动的 PID
```

启动机制：`cd <workspace> && nohup env K=V bash start.sh > logs/<run_id>/<log> 2>&1 &`。
工具不做成功性判定——只要 nohup 派发成功、拿到 PID 即任务成功。

**启动脚本失败语义约定**（适用于自管理的常驻脚本，如 k8s 部署类服务）：

- **阶段 1（本地校验 / apply 失败）**：脚本非零退出 → 实例进入异常态 → 工具自动执行 stop.sh 清场；修复后直接「启动」重试
- **阶段 2（集群侧就绪/健康）**：脚本**持续监测**，短暂异常（镜像缺失待修复、k8s 自动重启 Pod）被容忍；持续超阈值（`STARTUP_TIMEOUT` / `MONITOR_TOLERANCE`）转「异常中」并输出诊断，**工作负载恢复后自动回到运行中**；只有通过工具「停止」才会退出
- 脚本可写 `run/deploy.status` 心跳（`STARTING` / `READY` / `DEGRADED|原因`），工具探活会读取并在实例表展示「部署中 / 异常中」；不写该文件的服务行为与旧版一致

## WebUI 使用

| 页面 | 功能 |
|---|---|
| 集群节点 | 节点列表、SSH 连通性测试（结果保留；全部测试并发上限 5、结果聚合反馈）、每节点端口监控（抽屉：监听端口/占用进程/过滤）、端口查询（多节点占用对照，占用/空闲标签）、配置热重载（需确认） |
| 服务管理 | 列表（新建=克隆 example 模板、全量刷新、卡片可键盘进入）→ 每个服务子页面：配置编辑（含目标节点白名单，保存写回 service.json，编辑中禁止操作）、创建实例（仅白名单节点可选、可选立即启动，变量覆盖表单按服务本地记忆）、实例表（行内菜单启动/重启/停止/删除 + 日志、批量操作） |
| 运行实例 | 全部服务实例总表：多选批量 **启动 / 重启 / 停止 / 删除**（服务配置已删除的实例标注「配置缺失」，仍可停止/删除），状态含退出码，10s 静默自动刷新 |
| 日志查看 | 多标签实时日志：每个标签独立会话（服务+节点+批次），WebSocket `tail -F`、多节点合并下载快照；标签内搜索（防抖/高亮/上下跳转/首尾/仅显示匹配行）、意外断开自动重连（3s 退避，可关）；标签配置本地持久化（刷新恢复）；从服务页/任务页跳转自动连接 |
| 监控指令 | watch 式指标监视：输入命令（可保存为命名监控项，含命令/间隔/节点，所有浏览器共享）+ 间隔 + 多节点，输出整屏替换刷新并保留最近 500 帧历史，可逐帧回看（历史帧有明确标识）；断线自动重连（可关，连续失败暂停） |
| 任务历史 | 任务列表支持按服务/动作/状态筛选（条件写入 URL）+ 分页，展开查看每个节点的结果（PID / run_id / 错误 / 耗时），展开时懒加载详情；任务结束成功/失败均发通知（刷新页面不丢失） |

页面切换保留状态（测试结果、日志流缓冲等）；编辑服务配置保存前禁止启动/停止/重启操作。

## Agent / REST API

WebUI 与 Agent 使用**同一套 REST API**，FastAPI 自动生成 OpenAPI 文档（`/docs`），
Agent 可据此自主发现接口。常用调用示例（`BASE=http://<管理端>:8310`）：

```bash
# 列出集群节点
curl -s $BASE/api/cluster/nodes
# 测试某节点连通性
curl -s -X POST $BASE/api/cluster/nodes/node1/test

# 列出服务定义（模板服务 example 不显示）
curl -s $BASE/api/services

# 新建服务（克隆 services/example 模板）
curl -s -X POST $BASE/api/services -H 'Content-Type: application/json' -d '{"name":"etcd"}'

# 全量重扫 services/ 目录（新增/删除/外部修改服务后调用）
curl -s -X POST $BASE/api/services/reload

# 修改服务配置（写回 service.json；此处未提供的字段保持原值）
curl -s -X PUT $BASE/api/services/etcd -H 'Content-Type: application/json' \
  -d '{"nodes":["node4"],"workspace":"/data/services/etcd"}'
# 重新从磁盘读取某服务的 service.json
curl -s -X POST $BASE/api/services/etcd/reload

# 查询某节点监听端口及占用进程（ss -tulnpH）
curl -s $BASE/api/cluster/nodes/node1/ports

# 创建实例并立即启动（先自动下发文件），覆盖变量；不启动则 "auto_start": false
curl -s -X POST $BASE/api/tasks -H 'Content-Type: application/json' \
  -d '{"service":"etcd","action":"create","nodes":["node4"],"variables":{"ETCD_PORT":"2379"},"auto_start":true}'
# → {"id":"<task_id>","run_id":"20261025-153045",...}

# 查询任务结果（每个节点子任务的 PID / 日志路径 / 错误）
curl -s $BASE/api/tasks/<task_id>

# 实例级操作：启动 / 停止（走停止中，组杀后执行 stop.sh）/ 重启（仅运行中：链接停止→启动）
# 删除（未启动/已停止/已完成/未部署直接注销；运行中链接停止→删除）；状态机门禁不满足时子任务失败并给出引导
curl -s -X POST $BASE/api/tasks -H 'Content-Type: application/json' \
  -d '{"service":"etcd","action":"stop","nodes":["node4"]}'

# 清理（服务级，需先删除实例）：整目录删除全部部署目录（含历史），可补录旧路径
curl -s $BASE/api/services/etcd/history
curl -s -X POST $BASE/api/tasks -H 'Content-Type: application/json' \
  -d '{"service":"etcd","action":"clean","nodes":["node4"],"paths":["/data/old-workspace"]}'

# 运行实例与探活状态
curl -s $BASE/api/instances

# 读取最新一批日志（尾部 200 行）；run_id 可指定历史批次
curl -s "$BASE/api/logs/services/etcd/nodes/node4/content?run_id=latest&tail=200"
# 列出节点上的全部日志归档批次
curl -s "$BASE/api/logs/services/etcd/nodes/node4/archives"

# 实时日志流（WebSocket，多节点逗号分隔合并视图）
websocat "$BASE/api/logs/ws/logs?service=etcd&nodes=node4&run_id=latest&tail=100"

# 监控：周期执行命令（watch 语义）；命名监控项 CRUD
curl -s $BASE/api/monitors
curl -s -X POST $BASE/api/monitors -H 'Content-Type: application/json' \
  -d '{"name":"磁盘使用率","cmd":"df -h","interval":5}'
websocat "$BASE/api/monitors/ws/monitor?nodes=node1,node2&interval=2&cmd=df%20-h"
# 帧格式: {"type":"output","node":"node1","stdout":"...","stderr":"","exit_code":0,"ts":...}
# 说明: 命令以 sudo 开头自动改写为 sudo -n；单次执行超时为 max(间隔,5s)（上限 30s）
```

任务动作：`deploy`（仅下发文件）、`create`（创建实例，`auto_start` 默认 true）、`start`（实例不存在时自动创建；仅未启动/已停止/已完成/未部署）、`stop`（走停止中：组杀+stop.sh；仅运行中/异常态/已完成）、`restart`（链接停止→启动，仅运行中；停止失败中止）、`delete`（未启动/已停止/已完成/未部署直接注销；运行中链接停止→删除，停止异常则中止）、`clean`（服务级清理）。
服务的 `nodes` 白名单会限制可用节点，越界请求返回 400。依赖地址通过 variables 传入实际值：创建实例时的变量与追加参数会冻结到实例记录，后续启动 / 重启原样沿用（实例表「启动/重启」不再需要重复填写）；显式携带 `variables` 的启动会合并更新变量快照，显式携带 `args` 的启动会替换参数快照（每条 ≤512 字符、最多 32 条）。

## 项目结构

```
├── cluster.json          # 集群配置（唯一真源）
├── services/             # 服务定义（service.json + 脚本）
├── webui/                # WebUI 全部内容
│   ├── backend/          # FastAPI 后端（api / ssh / deployer / executor / tasks / logs）
│   │   └── static/       # 构建产物（后端直接托管）
│   ├── web/              # Vue3 + Element Plus 前端源码
│   └── tests/            # 单元测试（pytest）
└── data/                 # 运行时状态（tasks.json / instances.json，自动生成）
```

## 注意事项

- 前提：管理端可 SSH 免密登录所有节点（密钥无口令，或使用 ssh-agent）
- `workspace` 支持绝对路径（推荐）或 `~/` 开头（会在节点上展开）
- WebUI/API 当前无鉴权，仅适用于可信局域网；请勿暴露到公网
- 服务以 nohup + `setsid` 独立进程组运行：停止时**整组终止**（脚本及其全部子进程），脚本内不 exec 真实服务也能可靠停止；节点重启后不会自动拉起
- 停止采用严格验证：pid 文件含进程启动指纹（防 PID 复用误杀），组杀后确认进程退出，未退出则任务如实报 `STOPFAIL` 失败；指纹不匹配报 `PIDREUSED`（拒绝误杀）、旧格式 pid 文件报 `LEGACY`（升级前启动的实例，需按提示在节点上手动清理）
- 探活基于同一指纹：`运行中 / 已退出 / 旧实例(需手动处理) / PID复用`，避免 PID 复用误判
- 日志流使用**独立 SSH 专用连接**（与连接池隔离，池连接重建/异常不会中断日志流），并启用 keepalive（15s）检测死链；WebUI 意外断开时自动重连
- 端口监控基于 `ss -tulnp`：SSH 用户为 root 时可见全部占用进程；普通用户仅能看到自己进程——为节点配置 `sudo: true` 后经 `sudo -n ss` 提权获取完整信息
- 从 root 切换到普通用户（具备免密 sudo）的操作清单：
  1. 节点上为普通用户配置 sudoers（推荐最小化放行）：`echo 'openeuler ALL=(root) NOPASSWD: /usr/sbin/ss' > /etc/sudoers.d/sd-ports && chmod 440 /etc/sudoers.d/sd-ports`（ss 路径以 `which ss` 为准；全量免密也可用）
  2. 存量 workspace 变更归属：`chown -R openeuler: /data/services/xxx`
  3. 旧的 root 实例按停止失败提示（LEGACY）在节点上手动清理后重新启动
  4. `cluster.json` 修改 `username` 并按需启用 `sudo`，重新加载配置
- 日志按启动时间归档永久保留在节点上，如需清理请自行删除 `logs/` 下的历史批次目录
- 开发调试前端：`cd webui/web && npm run dev`（Vite 代理到 `localhost:8310`）

## 测试

```bash
python -m pytest webui/tests -q
```
