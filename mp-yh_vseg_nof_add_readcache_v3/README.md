# VSegment ReadCache MP v3

## NoF VSegment 实验结果

客户端遇到动态建段状态时，以 5～100 ms 退避重新发起尚未成功的 PutStart/UpsertStart，默认等待预算为 5000 ms，可在 `env.mooncake.sh` 调整 `MC_VSEGMENT_CREATE_RETRY_TIMEOUT_MS`。预算耗尽继续返回建段状态。统计包含这段等待，日志报告保留 `vsegment_start_retry` 的次数、耗时和结果。


两套 NoF global 配置默认留空 `store_total_size`，设置 `store_capacity_source=vsegment`。单 master 的 `17702/metrics` 提供 `mooncake_vsegment_total_capacity_bytes`，即各 partition 在已发布 quota 下理论可组卷的总字节数。自动 key 池默认取该容量的 90%，再按 writer 数、对象大小和副本数分摊，并按线程数与 batch 向下对齐。它是可循环使用的 key 数上限，实际写入量取决于时长和吞吐。要复现 0826 的工作集，可分别将 rank、recall 的 `store_total_size` 填回 `100GB`、`400GB`；有实测容量时取两者较小值。用启动日志的 `effective` 和每个 writer 的 key 数核对实际预算。

本目录的 rank/recall 配置使用 `k8s.log_collection=summary`。每个 kvtest Pod 在测量结束后就地处理 CSV，回传压缩的成功时延、正式期成功字节和每秒统计。跨实例 P99 使用合并样本计算，样本缺失时 TOTAL 分位列留空。默认按秒出均值和峰值图。需要每次请求的时间点和原始日志时，可在该轮 cluster.json 设置 `k8s.log_collection=full`。

用浏览器打开场景目录下的 `log-report.html`，或在 mp-yh 结果页打开对应报告。每个数据大小的 `target_windows/<size>/compare.html` 包含底层 SSD 的写入覆盖、逐盘 I/O、缓存计数，以及测量前后的入选卷数和首条带数。完整有序成员保存在同目录的 `before.json`、`after.json` 的 `layout.views` 中。未采集到布局的旧版本可以回放逐盘 I/O，相应的布局列显示为缺失。


配套 `Services-Deployment-main-vseg_nof_add_readcache_v3` 使用。
镜像选择沿用 v2。NoF 的 2node/16node、rank/recall 四份 cluster 配置通过
`k8s.image` 显式指定完整镜像 tag，启动时使用该配置值。
本副本的初始镜像引用与对应 v2 配置一致；构建、分发新镜像后，
按原流程选择本轮使用的镜像版本。

随机 psegment 选择需要 Service master 镜像包含本次源码改动。
Service v3 默认 member extent 为 `120022106112` 字节，可在其 WebUI
通过 `VSEGMENT_MEMBER_EXTENT_SIZE` 设置。
旧 quota 和已存在的 vsegment 仍使用发布时的布局，实验需核对重新规划后的 profile。
MP 的 controller workspace 已改为 `Mooncake-Performance-vsegment-readcache-v3`。

以下为继承的使用说明与历史记录。

# ReadCache MP v2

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

# Mooncake 基准测试用例迁移方案

针对 `yuanrong-datasystem` KV 性能用例向 **Mooncake Store** 的迁移实现。本目录包含：
本地编排脚本、服务器端测试进程（Python/Shell 脚本）、场景配置文件与结果汇总工具。

## 1. 迁移背景

原 `yuanrong-datasystem` 将测试区分为 `set_local` / `set_remote` / `get_local` / `get_cross_node` /
`get_remote_direct` / `get_remote_cross` 等十余种 test_mode。迁移到 Mooncake 后，`mooncake_master`
统一负责元数据与数据放置，客户端（real client）固定先访问 Master 获取元数据，再从目标 store
segment 拉取/写入数据，因此**原多套拓扑语义可收敛为两种**：测试进程与 store 同节点
（local_node）或不同节点（remote_node）。

## 2. 测试维度

### 2.1 操作类型（5 种）

- `put`：单 key 写入
- `get`：单 key 读取（校验返回值前 64 字节与预期一致）
- `put_batch`：批量写入（一次 `put_batch` 调用写 `batch_size` 个 key，记录为一次 batch 操作的时延）
- `get_batch`：批量读取（同上）
- `mixed`：读写混合，`put_ratio` 比例的执行 put，其余执行 get

### 2.2 拓扑（2 种）

- `local_node`：测试进程（client）与 mooncake store 部署在同一节点
- `remote_node`：测试进程（client）与 mooncake store 部署在不同节点

**拓扑实现说明**：测试进程内置 Mooncake real client，无论数据实际存储在哪个节点，client 均先
访问 `mooncake_master` 获取元数据，再向目标 store 发起传输。因此测试时只需保证：
1）client 与 store 同节点（local_node）；2）client 与 store 不同节点（remote_node）。
拓扑判定基于 global.json 的 `mooncake_store_nodes`（store 节点名列表）：client 节点 ∈ 列表即
local_node，否则 remote_node。

### 2.3 传输协议

- `tcp`：TCP 传输
- `ub`：URMA/UB 传输（使用 `/dev/uburma` 设备，设备名在 global.json 的 `protocol.ub.device` 中配置）
- `rdma`：RDMA 传输（设备名不配置时自动发现）

CLI 的 `--protocol` 可选值为 `tcp / rdma / ub`，优先级最高、可覆盖配置文件的协议值。
（测试重点为 ub 与原生 tcp 的性能差异。）

## 3. 场景分类与配置

测试用例按类别放在 `configs/` 子目录中；仓库只提交**两个模板**（`cluster.example.json`、
`global.example.json`）与 **basic/pipeline 两个目录的全部场景配置**，工作副本
`cluster.json` / `global.json` 为本地文件（不入库）：

| 目录 | 说明 |
| --- | --- |
| `configs/basic/` | 接口级 benchmark（put/put_batch/put_from/upsert_from、get/get_batch/get_into/get_buffer、mixed `put_iface/get_iface`，各 × local/remote） |
| `configs/basic/demo/` | basic 冒烟用例（simple-*，非主测试，用于打通验证） |
| `configs/pipeline/` | 精排/召排 pipeline 场景（rank 42 + recall 6 + smoke 2；另 demo 2） |
| `configs/pipeline/demo/` | pipeline 冒烟用例 |
| `configs/cluster.example.json` | 集群基础设施模板（复制为 cluster.json 后修改） |
| `configs/global.example.json` | 全局超参模板（复制为 global.json 后修改） |

接口清单、签名与梯队分类详见 **`Mooncake-api.md`**。

### 3.1 并发维度（params 组合）

并发维度由场景配置中的 `params` 数组显式指定，每个元素为一个
`{"num_clients": N, "num_threads": T}` 组合，逐组顺序执行。basic 场景的
运行矩阵为 **params × data_size 的笛卡尔积**（外层 data_size、内层 params，
CSV 行序与执行顺序一致）：

- `num_clients`：独立测试进程数（basic 场景，单节点多 client）
- `num_threads`：单进程内工作线程数

默认场景扫描 22 组组合：
`1×1, 1×4, 1×8, 1×16, 1×32, 2×1, 2×4, 2×8, 2×16, 2×32, 4×1, 4×4, 4×8, 4×16, 4×32, 8×1, 8×4, 8×8, 8×16, 16×1, 16×4, 16×8`。
demo 冒烟用例（simple-*）均仅包含 `1×1` 一组。

### 3.2 参数配置

**分层公共默认（`_configs.json`）**：每个目录层级可放一个 `_configs.json`，
加载用例时从场景根目录（如 `configs/pipeline/`）沿目录链逐层读取并合并——
下层补充/覆盖上层（dict 递归深合并、其余类型整体替换），用例文件最后合并、
永远最优先。`_configs.json` 本身不作为场景运行（收集时自动跳过 `_` 前缀文件）。
basic 根基座 `configs/basic/_configs.json` 存放 20 个正式场景共用字段
（`scenario/protocol/key_prefix/key_count/data_size/target_qps/duration/warmup`，`duration` 显式默认 0 = 不启用压测模式；`numa_bind` 已移交 global.json）。

| 参数 | 说明 | 测试场景使用值 |
| --- | --- | --- |
| `operation` | 使用的 store 接口：`put / put_batch / put_from / upsert_from`（写）或 `get / get_batch / get_into / get_buffer`（读）；mixed 场景为 `"<写接口>/<读接口>"`（如 `put/get`、`put_batch/get_batch`、`put_from/get_buffer`） | 见各场景 |
| `data_size` | **必填，数组形式**（如 `["8MB"]` 或 `["128KB", "1MB", "4MB", "8MB"]`）：数组内逐个 size 循环运行（basic 按 params × size 笛卡尔积；pipeline 每个 size 完整跑一轮写读流水）。不同尺寸间自动重建 `value.bin` 并（get 家族）重新预填充 store；运行日志/CSV 行以 size 后缀区分 | basic 默认 `["128KB", "1MB", "4MB", "8MB"]`；pipeline 默认按 work_mode 层供给：rank `["8MB"]`、recall `["3.5MB"]`（rank|recall 层 `_configs.json`，用例可覆盖）；预热 1MB |
| `key_count` | key 数量 | 正式测量 1000（数据总量 8GB，适配单 store ~12GB 内存限制）；预热场景 100 |
| `batch_size` | 单个 batch 操作包含的 key 数 | put_batch / get_batch 场景 16；mixed_batch 8 |
| `put_ratio` | mixed 场景中 put 操作占比 | mixed 场景 0.5 |
| `duration` | 压测时长（秒，可选） | 未配置：跑完 key_count 一遍即结束；配置：循环访问全部 key 直到到达时长（仅 get 家族：get / get_batch / get_into / get_buffer） |
| `target_qps` | 总限速 QPS（可选）：按该总 QPS 对操作均匀限速（跨 client×thread 均分，绝对时间表自纠偏） | 空/0：计数模式极速连发（现行为）；设置后用于低压时延对比 |
| `numa_bind` | 客户端 NUMA 绑定：为 true 时每个 client 进程绑定到本节点的一个 NUMA 节点（CPU 亲和，round-robin 轮询分配）。解析优先级：用例/层级显式值 > global.json（默认 true）> 代码缺省 true | `true` |

- **限速说明**：`target_qps` 为**整个场景的总 QPS**——编排器按组合拆给各 client 进程，客户端再按线程均分；与 `duration` 可组合（限速 + 定时循环）。注意：低压限速会显著拉长计数扫描耗时（如 1000 keys ÷ 100qps ≈ 10s/组合，22 组合 ≈ 220s），做低压对比时建议配精简 `params`。
- **核分片（cpu_shard）**：`"cpu_shard": N`（basic/pipeline 根基座或用例，缺省 null 关闭）时每个 client 绑
  **互不重叠的 N 个连续核**：client 按 NUMA 轮询分配（i→numa (i-1)%K），NUMA 内按启动序取
  连续 N 核切片（池 = 该 NUMA 核集 − exclude_cpus）；池不足时切片回绕复用（同 NUMA 后到的
  client 复用前面的片）。设置后优先于 numa_bind 轮询。每个 client 的实际绑定打印到 client 日志
  `cpu binding:` 行并回显到编排器输出，META 行含结构化 bound_cpus。
- **NUMA 绑定（numactl CPU+内存）**：`numa_bind` **默认开启**（解析优先级：用例/层级显式值 > global.json `numa_bind`（默认 true）> 代码缺省 true；仅显式 false 关闭）。开启时每个 client 进程由**编排器统一计算**最终 (NUMA 节点, CPU 列表)（池 = 节点核集 − exclude_cpus），启动点用 `numactl --physcpubind=<list> --membind=<node>` 包装，**CPU 与内存同时绑定**；basic 多 client 按 `node (i-1)%K` 轮询、pipeline 该节点上所有 client 进程（reader 先、writer 后）round-robin，规格经 `--client-binds` 下发给 runner（runner 不再自行计算）。客户端同时收到 `--cpu-bind <list>` 做二次确认并输出 `cpu binding:` 行（回显到编排器输出，META 行含 bound_cpus）。内存策略 `numa_membind`：`membind`（默认，严格——仅从本节点分配，耗尽即失败）| `preferred`（软回退）| `off`（仅 CPU）；解析优先级同 numa_bind。节点缺失 numactl 时 `numa_strict=false`（默认）降级为仅 CPU 绑定（客户端 `os.sched_setaffinity`）并 `[WARN]`，`numa_strict=true` 则硬失败。手动独立运行客户端仍可用 `--numa-node N` / `--cpu-bind CPULIST`（仅 CPU 亲和）。真机核验：`numastat -p <pid>` 或 `/proc/<pid>/status` 的 `Mems_allowed_list`。
- **mixed 交替语义**：put 与 get **交替执行**（从 put 开始），`put k0, get k0, put k1, get k1, …`；
  每个 get 读取本次 put 刚写入的 key（保证可见性），一侧配额先尽则另一侧连续收尾；配额 =
  `put_ratio × key_count`（put）/ 余量（get）。
- 零拷贝接口（put_from / upsert_from / get_into / get_buffer）在场景进程内自动 `register_buffer` 并注销，
  无需额外配置。
- `upsert_from` 为插入或覆盖写：首轮创建 key，duration 模式后续轮次循环覆盖同一批 key，不执行轮间删除。
- **pipeline 同样由 operation 指定接口**：`writer.operation`（写接口，`put_batch` 等）与
  `reader.operation`（读接口，`get` 等）真实驱动调用（见 3.3）。

> 压测模式（duration）备注：**全部 basic 操作均支持**。get 家族循环读取预填数据；put 家族与
> mixed 以"完整 key 遍历"为一轮——put 跑满一轮后由客户端清除**自己的** key（`batch_remove`，
> 维护动作不计时、不产生 RESULT）再进入下一轮；mixed 按 put/get 交替，put 侧写满一轮后清空
> 本轮 put key 继续循环。多客户端/多线程按 key 分片各清各的，互不干扰。

### 3.3 pipeline（精排/召排）模式

精排/召排是**生产-消费（pipeline）**测试模式，与单接口 benchmark 并列。通过
`scenario: "pipeline"` 识别。

**配置组织**（平铺后）：`configs/pipeline/` 下为根基座 `_configs.json` + 四个平铺目录
`rank/`、`recall/`、`smoke/`、`demo/`。每层 `_configs.json` 逐层继承：根基座（scenario/
protocol/key_prefix/notify_pipeline/warmup/duration/batch_size）→ rank|recall 层基座
（work_mode、base_qps、data_size、writer/reader 骨架）→ 用例叶子（仅档位差异字段）。
**双角色用例**（smoke/）在叶子里写 `client` 块选择 dual 模式。numa_bind 属全局配置
（global.json，默认 true，用例/层级可覆盖）。字段语义详见 configs/pipeline/README.md。
`--config-dir` 恒递归：`--config-dir configs/pipeline/rank` 跑全部 rank 档，
`--config-dir configs/pipeline/smoke` 跑双角色最小集。

**配置命名**：`{work_mode}_{traffic_mode}_{w}w{notify}r_{倍数}x.json`
（名字里的 `{notify}r` 即 notify_count 扇出数；`1w` = writer.count_per_node=1，`2w` = 真双写
writer.count_per_node=2；历史文件名的 `_n{N}` 后缀已随档位目录废止一并去除——N 现为集群
节点数，与配置文件无关）

| 参数 | 说明 | rank 值 | recall 值 |
| --- | --- | --- | --- |
| `work_mode` | rank(精排) / recall(召排) | `rank` | `recall` |
| `traffic_mode` | `balanced`=均衡（按 QPS 均匀节流）/ `pulse`=脉冲（每秒窗口集中突发） | 两者皆测 | 两者皆测 |
| `base_qps` | 单节点基准写入 QPS（节点内全部 writer/client 均分） | 105 | 35 |
| `qps_multiple` | QPS 倍数（单节点写入 = base × 倍数；集群总写入再 × N） | 1 / 2 / 3 | 1 / 2 / 3 |
| `notify_count` | 每个 writer 每批写完后**随机选择**的 reader 数（业务模型"1写10读"中的 10 读；单 writer 家族 = 名字中的 r 数；须 ≤ reader 池 cpn×N） | 档位相关：10r 档=10，稀疏档=读者总数 | 1 |
| `client` | **双角色部署块（出现即选择 dual 模式）**：`{count_per_node, port_base}`——每节点 client 进程数（总数 = cpn×N，每个进程**同时是 writer+reader**，端口默认 9301，单端口四 endpoint）；出现该块时 writer/reader 块仅提供 operation/线程数等接口参数 | smoke 两用例必填 | 不使用 |
| `writer` | `{count_per_node, operation, notify_threads, port_base}`：每节点 writer 数（总数 = cpn×N）/ 写接口（`put_batch`/`put`/`put_from`/`upsert_from`，真实驱动调用）/ notify 发送线程池 / HTTP /start 端口段（默认 9101） | cpn=1（notify_threads=notify_count） | cpn=1 |
| `reader` | `{count_per_node, operation, num_threads, port_base}`：每节点 reader 数（池 = cpn×N，须 ≥ notify_count）/ 读接口（`get`/`get_batch`/`get_into`/`get_buffer`）/ 消费线程数 / HTTP /notify 端口段（默认 9201） | 见下方档位表 | 恒 1 |
| `store_count_per_node` | **记录性元数据**：每节点 mooncake store 数（store 由外部部署、master 发现，编排器不管理）；进 CSV `store_count` 列（值如 `N*1`） | 1 | 2 |
| `data_size` | **必填，数组形式**：逐个 size 循环，每个 size 完整跑一轮写读流水（value.bin 自动按尺寸重建）；单 size 写 `["8MB"]`，扫描写 `["512KB", "8MB"]` | `["8MB"]` | `["3.5MB"]` |
| `warmup` | `{duration}`：相同部署形态下的短暂运行（writer 同 pacing 写+notify、reader 真实读取），激活 writer→store、writer→reader、reader→store 链路；warmup 项带标记**不计入指标** | 5s | 5s |
| `duration` | 压测时长（秒） | 30 | 30 |
| `batch_size` | writer 每批写入的 key 数（reader 按 notify 批处理） | 1 | 1 |
| `key_count` | **pipeline 已移除**（残留字段 WARN+忽略）：key 空间由 store 容量自动推导（`floor(store × 0.9 / data_size / writers)`），先删后写回绕。basic 模式仍使用该参数（固定 key 空间模型） | — | — |

rank 档位矩阵（平铺于 `configs/pipeline/rank/`；每档均跑 pulse/balanced × 1x/2x/3x；canonical
cpn = 旧 2 节点参考值，2 节点集群上池恰等于扇出数即广播语义）：

| 档位（{w}w{notify}r） | notify_count | writer cpn | reader cpn |
| --- | --- | --- | --- |
| 1w1r / 1w2r | 1 / 2 | 1 | 1 |
| 1w4r / 1w8r | 4 / 8 | 1 | 2 / 4 |
| 1w10r / 1w16r | 10 / 16 | 1 | 5 / 4 |
| 2w10r（真双写） | 10 | **2**（每节点 2 writer，总 2N） | 5 |

recall（1w1r，notify=1，恒 cpn=1）平铺于 `configs/pipeline/recall/`。

**smoke/ 双角色最小场景集**（`client` 块选择 dual 模式，每个 client 进程同时是 writer+reader，
notify 抽样**排除自身**——校验条件 notify ≤ client 数-1）：

| 用例 | base_qps | 倍数 | 业务模型 | client 数 | store 数（记录） | 数据 |
| --- | --- | --- | --- | --- | --- | --- |
| rank_smoke | 105 | 1 | 1写10读（notify=10，**需 N≥6**） | N×2（cpn=2，端口 9301/9302） | N×1 | 8MB |
| recall_smoke | 35 | 1 | 1写1读（notify=1） | N×6（cpn=6，端口 9301..9306） | N×2 | 3.5MB |

store 节点由 **global.json 的 `mooncake_store_nodes`**（cluster.json 节点名列表，可多个）统一标识，
各场景配置**不再携带 store_node**；该列表仅用于指标行的 local/remote 拓扑标注（local = 该节点 ∈
store 节点列表），实际通信仍经 master 发现 store。

- **面向集群（N 语义）**：不再配置 writer/reader 的部署节点（`client_nodes` 字段已删除）。编排器按
  **整个集群**部署：writer 总数 = `writer.count_per_node × N`、reader 池 = `reader.count_per_node × N`，
  其中 **N = SSH 通道 cluster.json 全部 nodes / k8s 通道全部 Ready 节点**（master 也计入——该部署上
  master 参与压测）。配置文件名里的 `n{N}` 是历史归档语义（原 reader 侧节点数），现仅作档位标注。
  **端口段可配**：`writer.port_base`（默认 9101，writer HTTP /start 触发端口）与
  `reader.port_base`（默认 9201，reader HTTP /notify 端口）；端口按**节点内编号**分配——每节点
  第 i 个进程用 `port_base + i`（k8s 下每个 pod 独立网络命名空间，**全部 pod 用同一端口
  port_base**）；
- **etcd rendezvous 架构**（取代旧的 reader IP 手工注入）：① 各 reader 进程自选端口绑听
  HTTP `/notify` 服务并**自注册**到 etcd（`mcbench/<run_id>/readers/<index>` = host/port/node，
  host 优先 POD_IP、兜底 SETUP_FABRIC_IP）；② 编排器轮询 etcd 等**全部 reader 就绪**；③ 各
  writer 从 etcd **拉取全量 reader 列表**后注册自身（`writers/<gid>` = 其 /start 地址）；
  ④ 编排器等全部 writer 就绪后**逐个 POST HTTP `/start` 触发**（k8s 直连 pod IP / SSH 节点内
  回环 curl，秒级完成，对 30s+ 压测窗口无影响）；⑤ writer 统一起跑（先 warmup 后测量）。
  屏障超时 = global.json `rendezvous_timeout_s`（默认 120s）。键前缀无 TTL，靠清理保证：
  运行启动清整个 `mcbench/`、每 size/场景结束/失败/STOP 清 `run_id` 前缀；
- **双角色模式（`client` 块）**：每个 client 进程同时承载 writer+reader（`--role both`，单端口
  四 endpoint：/notify /start /shutdown /health，端口段默认 9301）；流程 = 注册 reader →
  发现全量 → 注册 writer → 等 /start → writer 相位线程 + reader 队列主循环并发 →
  /shutdown 后双份 SUMMARY；writer 的 notify 抽样**排除自身 reader**（校验
  notify ≤ client 数-1；如 rank_smoke 的 1写10读需 N≥6）；**writer 与 reader 输出严格分离**：
  `*.dual_<node>_c<id>_p<port>.writer.log` 与 `*.dual_<node>_c<id>_p<port>.reader.log` 两个日志，
  CSV 按后缀归组（writer 行 / reader 行含 queue_wait），**绘图天然按角色分开**
  （writer 仅 latency 图；reader 出 latency + queue-wait 图），历史混合日志仍兼容解析；
- **store 空间约束（唯一 key 空间来源）**：pipeline **没有 key_count 参数**——可写 key 空间完全由 store 容量决定：
  `per-writer 上限 = floor(effective × 0.9 / data_size / writers)`（每 size 重算）并经 `--key-count` **恒注入**。
  **容量解析（探测恒执行）**：A = global.json `store_total_size`（配置），B = master metrics 探测总量
  （`segment_total_capacity_bytes`）——**两者同时获得时 effective = min(A, B)**（A>B = 用满集群实际容量；
  A<B = 只允许使用部分容量），仅一方则直接采用；**双缺 → 场景在创建任何资源前秒级 FAIL**（零残留）。
  日志前置：启动摘要打印 `store capacity: configured=…, probed=…, effective=… (source)`；场景头
  （`=== scenario … ===` 之后、configmap/deployment/staging 之前）打印每 size 的预览块
  `8MB: 32 writers x 72 keys = 17.3 GiB (of 20 GiB effective, 0.9 headroom)`。writer 写满自己 key 段后回绕——
  put 家族**未计时 `batch_remove` 旧 key 再写**、`upsert_from` 直接覆盖写，性能样本始终是真实写入；CSV
  `key_count` 列记录实际生效的 per-writer 上限。basic 模式保留自身的 `key_count`，其 `key_count × data_size`
  校验同样使用 effective；
- **规模行为（32-client 实测）**：/start 触发、/shutdown 关闭、日志拉取均为**有界并行**
  （并发 8；单次失败自动重连重试一次），32 客户端下三段合计从 ~3 分钟降至 ~10 秒，同时消除
  writer 起跑的墙钟时延差；`/shutdown` 探测前先查 pid（marker 校验），已死客户端直接跳过
  （避免逐客户端 rc=7 超时与 WARN 刷屏）；store 预算缺失（自动发现被跳过）与无界 key 空间
  都会在日志中**显式 WARN**；
- **k8s 通道（pipeline 已支持）**：每角色一个 **Deployment**（`benchmark-deployment.yaml.tpl`
  渲染；pod=进程、replicas=count_per_node×N、`topologySpreadConstraints` maxSkew=1 软均匀
  分布、Recreate 不自动补副本）；pod 内仍 `sleep infinity` + `kubectl exec` 启动进程（脚本经
  ConfigMap 挂载，与 basic 同机制）；**注意 k8s 全部同角色 pod 监听同一端口**（每 pod 独立
  网络命名空间）；
- **负载语义（qps 为单节点语义）**：base_qps × qps_multiple = **单节点**写入 QPS，由该节点的
  全部 writer（cpn 个）均分（每 client = 节点速率 / cpn，如 105qps 双 client 各 52.5）；集群总
  写入 = 节点速率 × N（小数速率由窗口预算累积保证长期精确）；
- **扇出语义**：每批写入后从 reader 池随机选 notify_count 个 reader，单次 HTTP 请求携带整批 key
  （读总量 = 写入批数 × notify_count）；reader 侧**按 notify 批入队处理**（queue 深度单位 = 待处理
  notify 批数，`max_depth` 以此计）；
- **warmup 语义**：正式测量前以相同部署形态运行 warmup.duration 秒（notify 带 warmup=1 标记，writer
  不输出 RESULT、reader 照常读取但不记录，SUMMARY 计入 warmup_total）；
- **异步通知**：`writer.notify_async=true` 时，写入后提交 HTTP notify 即继续按目标 QPS 写入；
  `notify_queue_size` 控制每个 writer 的发送队列容量（按目标 HTTP 请求计，不含正在发送的请求），
  `notify_threads` 控制固定发送线程数。rank 配置使用 8192 条队列，队列满时才阻塞写入，不丢弃通知。
  未设置 `notify_queue_size` 时回退到旧字段 `notify_max_inflight`（默认 256），旧字段现作为队列容量别名。
  rank 已开启异步，其他配置默认 false（每批等待通知结束）。`notify_inflight_peak` 现在只统计正在发送的请求。
  HTTP 请求使用按目标地址分组的长连接池，每个连接同时只处理一个请求，每个目标最多保留两条空闲连接；
  接收端支持 HTTP/1.1、Content-Length，发送端完整读取响应后复用连接，连接异常后丢弃、不自动重试。
  warmup 的通知在测量前排空，正式通知在测量结束后排空再退出；排空时间不计入配置的测量时长。
  writer SUMMARY 和 CSV 记录 notify 提交/成功/失败、在途峰值、背压及排空耗时、平均/最大 HTTP 时延。
  另记录 `notify_queue_peak`、`notify_queue_wait_avg_ms/max_ms`（入发送队列到开始发送的等待时间），
  以及 `notify_connections_created/reused`（包含 warmup 的连接创建/复用次数）。TOTAL 行队列/在途峰值取各实例最大值。
  异步发送不会消除接收端瓶颈；队列满时仍会背压，HTTP 超时仍计为失败且不自动重试。
- **operation 角色化**：`writer.operation`（写接口）与 `reader.operation`（读接口）**真实驱动调用**
  ——writer 支持 `put_batch`（整批一次调用）/`put`、`put_from`、`upsert_from`（逐 key 调用），reader 支持
  `get`/`get_into`/`get_buffer`（逐 key）与 `get_batch`（整批一次调用）；时延样本 = 单次接口调用
  （逐 key 接口每 key 一条、批量接口每批一条，RESULT 行携带 key_count，total/qps 均按 key 计）；
- **RESULT 行首字段为本地墙钟时间戳**（`HH:MM:SS.micro`，tab 分隔第 2 列）：仅用于性能问题
  定位与跨日志关联（与客户端进度行 `[HH:MM:SS]` 同风格），不参与时延测量与 CSV 聚合；
  跨节点墙钟存在偏差，reader 时延始终以本地 `perf_counter` 计；CSV 解析器自动兼容
  新旧两种格式（旧日志无时间戳列）；
  `notify_pipeline` 收敛为预检步骤（`exist`），`get/getBuffer` 步骤名不再承担读数据职责；
- **指标输出**：每个 writer 一行、每 writer 聚合一行、每个 reader 一行、全 reader 聚合一行
  （instance=TOTAL），`role/node/instance/topology` 列区分；
- **FAIL 处理**：场景失败时先优雅 shutdown reader（使其落盘 SUMMARY/RESULT）→ kill 残留进程 → 
  拉取全部远程日志，再继续后续场景（端口随进程结束释放，避免级联失败）；k8s 通道失败保留
  pod/Deployment 与 namespace 供排查（打印 exec/describe 命令），STOP / `--clean-up` 收场；
- **运行**：

```
python benchmark.py --config configs/pipeline/rank/rank_pulse_2w10r_3x.json
python benchmark.py --config-dir configs/pipeline        # 递归跑全部 pipeline 场景（含 smoke/ demo/）
python benchmark.py --config-dir configs/pipeline/rank   # 跑 rank 全部档位（含子目录）
python benchmark.py --config-dir configs/pipeline/smoke  # 双角色最小场景集（rank_smoke + recall_smoke）
```

### 3.4 数据集

- **文件结构**：数据按场景持久化在 `remote_data_dir/<scenario>/` 下：
  - `value.bin`：value 内容，`data_size` 字节，固定随机种子 `data_seed=42` 生成；
  - `keys.txt`：全部 key 列表（每行一个），与正式测试的 key 集合一致；
- **共享 value**：全部 key 共享同一份 `value.bin` 内容（与原 datasystem 一致），get 场景通过校验
  返回数据前 64 字节是否与预期一致来判断成功；
- **可复现性**：固定种子保证数据文件被删除后重新生成的内容完全一致；`generate-data` 阶段自动检测
  `value.bin` 大小是否匹配当前 `data_size`，匹配则跳过生成，避免重复浪费；
- **预热数据隔离**：预热使用独立前缀 `mc_warmup*{scenario}*{pid}_*`，测试结束后即删除，不污染
  正式数据（`mc_bench_*`）与持久化数据集。

## 4. 用例矩阵

basic：10 种操作各一个场景（`configs/basic/` 顶层平铺，client 节点由
`_configs.json` 的 `client_node` 统一指定，改一处全部生效；CSV `topology`
列按 client 节点 IP 是否属于 store 节点自动判定 local/remote）：

| 操作族 | 配置 |
| --- | --- |
| 写 | put、put_batch、put_from、upsert_from |
| 读 | get、get_batch、get_into、get_buffer |
| 混合 | mixed（put/get）、mixed_batch（put_batch/get_batch） |

pipeline：正式配置平铺在 `configs/pipeline/rank/`（42 个）与 `configs/pipeline/recall/`
（6 个）下（见 3.3 档位矩阵表），`smoke/` 为当前主打的**双角色最小场景集**（2 个），
demo/ 另有 2 个传统分离角色冒烟配置。

## 5. 测试部署架构

```
+-----------------------------------------------------------+
| 编排机（Linux/WSL）                                        |
|   benchmark.py : 读配置 -> 生成 env.sh -> scp 上传(5文件)    |
|                  -> ssh 驱动阶段 -> scp 收集 -> 汇总整理      |
+----------------------------+------------------------------+
                            | ssh / scp（仅上传 5 个文件）
+----------------------------+------------------------------+
| 节点A：mooncake_master + mooncake_store（store 实例）        |
|                                                            |
|   local_node 场景: client 测试进程也运行在本节点              |
+----------------------------+------------------------------+
                            | tcp/ub/rdma
+----------------------------+------------------------------+
| 节点B：仅 client 测试进程                                    |
|                                                            |
|   remote_node 场景: client 测试进程运行在本节点               |
+-----------------------------------------------------------+
```

说明：

- `mooncake_master` 与 `mooncake_store` 由运维手动启动，本套件不管理其生命周期；
- store 实例部署在 `mooncake_store_nodes` 指定的节点上；local 场景 client 与 store 同节点，
  remote 场景 client 在不同节点；
- 每个 benchmark 运行由 `run_benchmark_basic.sh` 在本节点并行拉起 `num_clients` 个
  `mooncake_benchmark_client.py` 进程（basic），每个进程内再开启 `num_threads` 个工作线程；
- **不再上传 JSON 配置文件**：benchmark.py 读取 JSON 后生成 `env.sh`（环境变量形式），仅上传
  `env.sh` + `run_benchmark_basic.sh` + `run_benchmark_pipeline.sh` + `mooncake_benchmark_client.py`
  + `env.mooncake.sh` 五个文件到服务器。

## 6. 输出指标

| 指标 | 含义 | 单位 |
| --- | --- | --- |
| throughput_mb_s / throughput_gb_s | 吞吐量（1024 进制，1 MB/s = 1024² B/s），详见下方公式 | MB/s、GB/s |
| qps | 每秒操作数（total / wall_s） | ops/s |
| actual_qps | 真实成功 QPS（success/ok / wall_s）；实例行按本实例真实时长计算，TOTAL 行为并发实例成功 QPS 汇总 | ops/s |
| total | 总操作数；pipeline 场景按 key 数计（writer 为写入 key 数，reader 为读取 key 数） | ops |
| success / ok、fail、fail_rate | 成功数 / 失败数 / 失败率（fail / total） | ops、% |
| avg_ms / min_ms / max_ms / p99_ms / p999_ms / p9999_ms | 时延（平均 / 最小 / 最大 / P99 / P99.9 / P99.99），仅统计成功样本 | ms |
| queue_wait_avg_ms / queue_wait_max_ms / max_depth | reader 队列积压诊断：notify 到达→出队等待（平均/最大）与最大队列深度 | ms、ops |

- 时延基于全部 client 上报的成功操作样本精确统计（失败样本计入 fail/fail_rate，不计入时延百分位）；
- `total_bytes` 与吞吐量仅统计**成功操作**的传输字节数（失败操作未实际搬运数据）；
- 吞吐量公式（均为 1024 进制）：
  - basic：`吞吐 = 成功操作字节数 / 全局墙钟时间`；
  - pipeline 单实例行：`吞吐 = 成功接口调用字节数 / 成功接口调用耗时之和`（接口忙时，剔除
    脉冲定速下的空闲等待，衡量接口真实能力）；
  - pipeline TOTAL 行：`吞吐 = 各实例忙时吞吐之和`（保留多实例聚合视角）；
- 每条结果（CSV 行）同时打印本次运行配置的核心参数：`data_size`、`key_count`、
  `batch_size`（put_batch / get_batch 场景）、`put_ratio`（mixed 场景）、`duration`（仅配置时）；
- **basic 与 pipeline 使用不同 CSV Schema**：basic 30 列（`node` 列填 client 管理网 IP，
  含 `num_clients/key_count/put_ratio/target_qps/duration/warmup_duration/ok` 等；pipeline 专属
  列 role/instance/client_count/notify_*/base_qps/qps_multiple/notify_pipeline/
  traffic_mode 已移除）；pipeline 42 列（`node` 列同样统一为管理网 IP），
  每个 writer 与 reader 各一行 + 各聚合（TOTAL）一行。pipeline 的 `client_count` 为
  **本行角色对应的客户端进程总数**（dual 模式写/读两侧同为 N×count_per_node；分离模式
  写行取 writer 总数、读行取 reader 总数），已合并旧的 `writer_count`/`reader_count` 两列；
- **pipeline 多行输出**：每个 writer 一行（指标取 pipeline_write 时延）、全 writer 聚合一行、
  每个 reader 一行（指标取 pipeline_read 时延，含 node/instance/topology 列以区分不同节点与 store
  的通信路径差异）、全 reader 聚合一行；
  reader 的 pipeline_read 时延为 reader 节点本地对 `store.get` 接口调用的耗时（`time.perf_counter()`
  计时，不依赖跨节点时钟同步；exist 预检与数据校验不计入时延）。writer 时延样本为每次 `put_batch`
  接口调用的耗时，total/success/fail/qps 均按 key 数计（qps = key 数 / duration），TOTAL 行将
  全部 writer 写入的 key 数或全部 reader 读取的 key 数叠加后除以 duration。reader 行附
  queue_wait/max_depth 列用于观察积压是否发生及严重程度（writer 行为空）；
- **basic mixed（put/get）拆分输出**：put 与 get 分别统计、各输出一行（operation 列取
  `put` / `get`，`put_ratio` 列标识混合来源）；
- **benchmark_detail.csv**：pipeline 场景仅保留 writer/reader 的 TOTAL 行（先 writer 后 reader），
  `config_name` 列组首填充便于横向对比。

## 7. 配置文件

测试使用一个 Python 编排程序（`benchmark.py`）+ 服务器端 Python 测试程序
（`scripts/mooncake_benchmark_client.py`）+ Shell 启动脚本（`scripts/run_benchmark_basic.sh` / `scripts/run_benchmark_pipeline.sh`），
行为由 JSON 配置文件驱动。
配置流程：benchmark.py 读取 `cluster.json` + `global.json` + 场景 JSON → 合并生成
`scripts/env.sh`（环境变量形式）→ 连同手工调优面板 `scripts/env.mooncake.sh`
（见 7.2.1）一起 scp 上传到服务器。mooncake_benchmark_client.py
从环境变量读取配置，同时也支持显式 CLI 参数覆写。

### 7.1 configs/cluster.json（集群基础设施）

仓库仅提供 `configs/cluster.example.json` 模板，使用前先复制为 `configs/cluster.json` 并修改
（该文件不入库，已被忽略）。

| 字段 | 说明 |
| --- | --- |
| venvs | 服务器端 Python 虚拟环境**字典**（名称 → 解释器路径，如 `{"mooncake-benchmark": "/root/venvs/mooncake-benchmark/bin/python"}`），供 global.json 的 `venv` 按名称选用；旧版字符串形式 `"venv": "路径"` 仍兼容 |
| exclude_cpus | **保留核**（系统进程/其他用户专用）：从本节点所有 client 的绑核结果中剔除（`--numa-node` 核集与 `--cpu-bind` 列表都生效，空集报错）；per-node 注入 `MC_EXCLUDE_CPUS`，节点级 `nodes.<name>.exclude_cpus` 覆盖全局值；如 `"0-7,64-71"` |
| nodes | 可用节点列表，每个节点含 `ip`（仅用于 ssh/scp 登录，管理网地址）、`fabric_ip`（内网高性能网卡地址，作为 `MC_FABRIC_IP`（客户端 local_hostname）与 `MC_TCP_BIND_ADDRESS`（TCP transport 绑定地址）注入该节点 env.sh，**必填**——缺省时 transport 绑定错误地址会导致 client 初始化挂死，可省略则回退到 ip）、`ssh_user`、`ssh_port`、`ssh_key`（空 = 默认密钥 + agent）、`passwd`（可选 = SSH 密码登录，paramiko 原生支持） |

节点示例：

```
"nodes": {
  "store1": { "ip": "127.0.0.1", "fabric_ip": "127.0.0.1", "ssh_user": "root", "ssh_port": 22, "ssh_key": "" },
  "node1": { "ip": "127.0.0.1", "fabric_ip": "127.0.0.1", "ssh_user": "root", "ssh_port": 22, "ssh_key": "" },
  "writer_node1": { "ip": "127.0.0.1", "fabric_ip": "127.0.0.1", "ssh_user": "root", "ssh_port": 22, "ssh_key": "" },
  "writer_node2": { "ip": "127.0.0.1", "fabric_ip": "127.0.0.1", "ssh_user": "root", "ssh_port": 22, "ssh_key": "" },
  "reader_node1": { "ip": "127.0.0.1", "fabric_ip": "127.0.0.1", "ssh_user": "root", "ssh_port": 22, "ssh_key": "" },
  "reader_node2": { "ip": "127.0.0.1", "fabric_ip": "127.0.0.1", "ssh_user": "root", "ssh_port": 22, "ssh_key": "" }
}
```

节点命名约定：`store1`（store 节点，basic `_local` 场景客户端）、`node1`（非 store 客户端，basic
`_remote`）、`writer_nodeX` / `reader_nodeX`（pipeline 角色节点，n{N} 即 reader_node1..N）。

#### k8s 通道的 cluster.json（`configs/_k8s/cluster.json`）

k8s 形态下 `cluster.json` **只描述 controller**（执行 kubectl 的入口），不再列举工作节点；
工作 pod 由编排器按场景自动创建（basic：一配置一 pod，名 `mc-<ts>-<cfg>`）。

```json
{
  "venvs": {},
  "controller": {
    "ip": "127.0.0.1",
    "ssh_user": "root", "ssh_port": 22, "ssh_key": "", "passwd": "",
    "kubectl": "kubectl", "kubeconfig": ""
  },
  "k8s": {
    "namespace": "mooncake-bench",
    "kubecontext": "",
    "image": "<含 mooncake SDK 的镜像>",
    "template": "configs/_k8s/templates/benchmark-pod.yaml.tpl",
    "controller_workspace": "/tmp/Mooncake-Performance",
    "pod_workspace": "/tmp/Mooncake-Performance"
  }
}
```

- `controller.ip=127.0.0.1`（或 `localhost`）→ 本地直接跑 kubectl（便于 minikube/单机测试）；
  其他 IP → 经 SSH 到 controller 执行 kubectl。
- `k8s.namespace` 必须由用户固定指定：启动前必须**不存在**，由编排器创建；运行结束/异常/`--clean-up`
  删除；中途被强杀的 namespace 会写入根目录 `.state`，下次启动先回收再创建。
- `kubecontext` 为空 = controller 当前 context；多集群时填 context 名。
- **非交互 SSH**：controller 命令不会 source `.bashrc`。若 `kubectl` 不在默认 PATH，
  把 `controller.kubectl` 填成绝对路径（controller 上 `command -v kubectl`）；
  `controller.kubeconfig` 留空 = `ssh_user` 的 `$HOME/.kube/config`，非默认位置时填绝对路径
  （`echo $KUBECONFIG` / `ls $HOME/.kube/config`）。启动时会打印 controller/kubectl/
  kubeconfig/context 诊断信息。
- store 容量探测只认 `global.json master_metrics_url`（完整 URL 且**必须带端口**，推荐 svc DNS
  形式，如 `http://mooncake-master.mooncake.svc.cluster.local:<port>/metrics`）；代码不内置任何
  host/port 默认值，不配置即跳过探测（pipeline 场景需改用 `store_total_size`）。k8s 模式经
  controller 依次尝试：① `kubectl get svc` 把 svc DNS 翻成 ClusterIP 后直连（controller 是集群
  节点且 Service 声明了该端口时可用）② `kubectl get endpoints <svc>` 取 `targetRef.name` 定位
  后端 pod，再 `kubectl exec` 进 pod 内 `curl localhost:<port>/metrics`（零集群改动，端口未通过
  Service 暴露时也可用）。ssh 模式编排器直连、失败回退首个节点 ssh curl。label 多序列
  （per-segment）按 SUM 聚合、`master_total_capacity_bytes` 优先。
- `controller_workspace`（宿主机）与 `pod_workspace`（容器）分离；各自自动建立
  `scripts/ data/ logs/`（宿主机另有 `pods/` 存放渲染后的 YAML）。
- `venvs` 可留空；`global.venv` 也留空时容器内默认 `python3`。

**pod 模板**：`configs/_k8s/templates/benchmark-pod.yaml.tpl` 由编排器渲染后 `kubectl apply`。
占位符必须原样保留（渲染后残留 `{{MC_` 会直接报错）：
`{{MC_POD_NAME}}`、`{{MC_IMAGE}}`、`{{MC_NAMESPACE}}`、`{{MC_RUN_LABEL}}`、
`{{MC_ROLE_LABEL}}`、`{{MC_CONFIGMAP_NAME}}`、`{{MC_SCRIPTS_MOUNT}}`、`{{MC_WORKDIR_MOUNT}}`。
模板硬性要求：容器常驻（`sleep infinity`）、downward API 提供 `POD_IP`、
`scripts` ConfigMap 卷 + `workdir` emptyDir 卷、labels（`app/run/role`）、
默认不设 `nodeSelector`（使用全部可用节点）。`imagePullPolicy`/resources/UB
device plugin 按集群自行维护。
`RUN_LABEL` = `<ts>-<cfg>`（写 `labels.run`，用于清理）；`ROLE_LABEL` 是 pod 的逻辑角色
（如 `client-0`），**不是** k8s 节点名。

**k8s 失败处理**：**任何场景失败都会把现场证据自动写进编排器日志**——`get pods -o wide`
（全量 pod 状态/节点）+ `get events --sort-by=.lastTimestamp`（真实原因）自动 dump；客户端
`exitrc` 非零或等待超时再自动 dump 对应 pod 的 `describe` 尾部（容器重启/OOMKilled）；
启动时单独打印镜像名；创建 ns 后给出 `get pods` 命令、pod 创建后
给出 `describe` 命令、Ready 后给出 `exec` 命令。pod 60s 内未 Ready 会识别
`ErrImageNeverPull`/`ImagePullBackOff`/`CreateContainerError`/`FailedScheduling`
等事件并立即报错终止。**Deployment rollout（pipeline）同样秒级快速失败**：每 3s 轮询
pod 致命状态与 namespace 事件，失败或 60s 超时都 dump **证据三件套**——`get pods -o wide`
+ `get events --sort-by=.lastTimestamp`（pod 级事件承载真实原因）+ `describe deployment`，
并给出可直接复制的排查命令。**任何失败（含部署失败）都保留现场**：pod、Deployment 与
namespace 全部保留，打印 exec/describe/events 命令并进入等待（不自动退出）：按
STOP/Ctrl+C 或 `--clean-up` 收场；下次运行会自动回收遗留 namespace。

### 7.2 configs/global.json（业务无关全局超参）

与业务无关的全局超参数与服务器端路径独立放在 `configs/global.json`，由 `--global` 指定
（默认即该路径）；仓库提供 `global.example.json` 模板，本地工作副本不入库。

| 字段 | 说明 |
| --- | --- |
| master_type | **必填**，选择连接 mooncake master 的方式：`"etcd"`（走 etcd_endpoints）或 `"http"`（走 master_addr） |
| venv | 选用 cluster.json `venvs` 中的**名称**（如 `"mooncake-benchmark"`）；留空且仅一条时自动取用 |
| etcd_endpoints | **etcd 模式**：经 etcd 连接 master 的完整 URI，如 `etcd://198.51.100.31:2379;198.51.100.30:2379`（分号分隔多节点）。`master_type="etcd"` 时必须非空；客户端把该 URI 原样传给 `setup` 的 `metadata_server` 与 `master_server_addr`。**pipeline 场景必填**（与 master_type 无关）：同一 etcd 兼作 rendezvous 协调面（reader 注册 / writer 发现 / start 触发，见 3.3）；要求 etcd client 端口开放**明文 HTTP gRPC gateway**（标准 etcd 部署默认开启） |
| rendezvous_timeout_s | pipeline rendezvous 屏障超时（等 reader 注册 / 等 writer 就绪），默认 120 秒；超时报错并列出已注册/缺失清单 |
| master_addr | **http 模式**：mooncake_master rpc 地址（必须用内网高性能网卡 IP），如 `198.51.100.31:50051`；`master_type="http"` 时必须非空 |
| metadata_server | **http 模式**：`setup` 的 metadata_server 参数，如 `http://198.51.100.31:9999/metadata`（master 的 HTTP 元数据端口，必须用内网 IP）；可省略，默认 `http://{master_addr}/metadata` |
| protocol.ub.device | ub 设备名；`"auto"`（或空）= 运行期 `urma_admin` 自动探测首个 `bonding_dev_*`；也可显式指定（如 `bonding_dev_0`），显式时不再探测 |
| mooncake_store_nodes | store 节点名列表（取自 cluster.json 的 nodes），可多个；仅用于指标行 local/remote 拓扑标注 |
| local_buffer_size | client 本地传输暂存缓冲，建议 ≥ num_threads × data_size；支持字节数（number）或字符串（如 `"1GB"`，1024 进制） |
| store_total_size | **mooncake store 总空间约束**（可选）：字符串（`"20GB"`，1024 进制）或字节数。探测恒执行（B = master metrics 的 `segment_total_capacity_bytes`）；**两者都有时 effective = min(A, B)**（A>B 用满集群、A<B 只用部分），单源直用，双缺则 pipeline 场景 FAIL。pipeline 的 per-writer 上限 = `floor(effective × 0.9 / data_size / writers)`（0.9 = 对象元数据+在途批次余量）；basic 的 `key_count × data_size` 校验同样用 effective |
| master_metrics_url | **可选**：mooncake master 的 Prometheus metrics **完整 URL，必须带端口**（如 `http://mooncake-master.mooncake.svc.cluster.local:17702/metrics`）。不配置 = 跳过探测（pipeline 需 `store_total_size`）。k8s 模式经 controller：svc DNS 翻 ClusterIP 直连，失败则 endpoints 定位后端 pod 后 `kubectl exec` 内网 curl；ssh 模式编排器直连、失败回退首个节点 ssh curl。不内置 host/port 默认值 |
| tenant_id | 租户标识，默认 "default" |
| data_seed | 数据生成固定随机种子 |
| remote_dir | **仅 SSH 通道**：服务器端脚本/配置根目录 |
| remote_data_dir / remote_results_dir | **仅 SSH 通道**：服务器端数据 / 结果目录 |

> k8s 通道不读这三个字段：数据/日志由 `cluster.k8s.pod_workspace` 派生
> （`pod_workspace/data`、`pod_workspace/logs/<ts>`）；脚本 staging 在 controller 的
> `controller_workspace/scripts/<run_label>`，ConfigMap 挂载到 `pod_workspace/scripts`。

> 已迁移至 `env.mooncake.sh` 手工调优面板（global.json 同名字段已删除）：`ylt_log_level`、
> `global_segment_size`（更早还有 `mc_hifreq_log_sample_rate`）。SDK 调优旋钮统一由面板管理，
> global.json 仅保留编排决策输入、部署路径与硬件/身份属性。注意覆盖顺序：面板在 env.sh 之后
> source，**即使 global.json 写回同名字段也会被面板覆盖**。

> **master 连接方式由 `master_type` 显式选择**（必填，`"http"` 或 `"etcd"`）。两套地址
> （`etcd_endpoints` 与 `master_addr`/`metadata_server`）可以同时填写，只有选中的一套生效，
> 未选中仅存档。etcd 模式下 env.sh 只导出 `MC_MASTER_TYPE`/`MC_ETCD_ENDPOINTS`（客户端
> 把同一 etcd URI 传给 setup 两参数）；http 模式只导出 `MC_MASTER_TYPE`/`MC_MASTER_ADDR`/
> `MC_METADATA_SERVER`。

### 7.2.0 env.sh 环境变量前缀分类

env.sh 生成的环境变量按**消费者**分四组（各用独立前缀，Mooncake C++ 进程仅读取 `MC_` 前缀）：

| 前缀 | 组 | 读者 | 说明 |
|---|---|---|---|
| `MC_` | Mooncake C++ 进程直读 | C++ SDK `getenv` | 仅 `MC_TCP_BIND_ADDRESS`、`MC_YLT_LOG_PATH`（runner 逐 client inline 注入） |
| `SETUP_` | wrapper→setup() 传参 | mooncake_benchmark_client.py 读取后显式传给 `store.setup()` | `SETUP_PROTOCOL/MASTER_TYPE/MASTER_ADDR/METADATA_SERVER/ETCD_ENDPOINTS/FABRIC_IP/UB_DEVICE/LOCAL_BUFFER_SIZE/TENANT_ID/RANDOM_SEED` |
| `BENCH_` | 仓库基准逻辑自用 | 仅本仓库 | `BENCH_SCENARIO/WORK_MODE/OPERATION/KEY_PREFIX/KEY_COUNT/DATA_SIZE/BATCH_SIZE/PUT_RATIO/DURATION/WARMUP_DURATION/REMOTE_DATA_DIR/EXCLUDE_CPUS` + pipeline 族 |
| `ORCH_` | 编排/runner 传输层 | runner 脚本 | `ORCH_VENV`（python 解释器）、`ORCH_CPU_SHARD`（绑核分片） |

env.mooncake.sh（面板）全部为 `MC_` 前缀（Mooncake 进程直读），与 env.sh 无同名冲突。
`LD_LIBRARY_PATH` 不再生成——如需注入请手写 env.mooncake.sh（在 env.sh 后 source，优先级正确）。

**k8s 通道差异**：env.sh 共享同一份（ConfigMap 挂载）；`SETUP_FABRIC_IP` 和
`MC_TCP_BIND_ADDRESS` 写 `$POD_IP`（晚绑定，pod spec downward API 提供）；
`SETUP_UB_DEVICE` / `MC_EID_INDEX` 由容器内 `urma_admin show --all` 自动探测
（仅 ub 协议时，按 `k8s.urma_dev` 过滤 ACTIVE 的 bond/raw 设备与 EID）；
该选择同时传入生成的 env.sh，适用于 basic Pod 和 Deployment。
NoF 的 basic 模板、TCP capsule 配置及 Null bdev 验收边界见
[NoF 配套说明](configs/kvtest/nof/README.md)。绑核相关变量不注入（容器不做 numactl）。

**编排器日志带时间戳**：所有 `[benchmark]` 日志行以 `[HH:MM:SS]` 开头。
**verbose 开关**：CLI `--verbose`/`-v`、环境变量 `MC_BENCH_VERBOSE=1`、
WebUI 运行框勾选 `verbose`。默认打印：启动摘要（mode/配置路径/k8s 设置）、
workspace 创建、脚本 staging 目录与文件清单（upload → controller 路径）、
ConfigMap 创建（ns + keys）、pod 创建/挂载/ready（含 k8s node 与耗时）、
每个 stage 的 done rc/elapsed、日志拉取汇总（源→目标）。verbose 额外输出：
逐文件上传大小、逐文件拉取、完整 kubectl 命令、失败时 `kubectl describe pod` 尾部。

**client 启动环境快照**：每个 benchmark client 进程启动的最开始会打印一行
`[client-env] pid=... argv=...`，包含 `POD_IP / NODE_NAME / LD_LIBRARY_PATH /
SETUP_FABRIC_IP / MC_FABRIC_IP / MC_TCP_BIND_ADDRESS / SETUP_UB_DEVICE /
MC_URMA_TRANS_MODE / SETUP_PROTOCOL / urma_dev / MC_EID_INDEX / MC_NOF_VSEGMENT /
SPDK_URMA_DEV_NAME / SPDK_URMA_CAPSULE_TRANSPORT / SPDK_URMA_TRANS_MODE`
（未设置为 `<unset>`）；runner 在启动每个
client 前也会 echo 同样的快照（实时进入编排日志）。

### 7.2.1 scripts/env.mooncake.sh（手工调优面板）

mooncake store/SDK 级调优环境变量独立放在 `scripts/env.mooncake.sh`（git 跟踪，手工编辑），
与编排器生成的 `env.sh` 分离——调优项可自由增删改而不会在每次运行时被覆盖。

- **内容**：连接与容错（`MC_STORE_CLIENT_SETUP_RETRIES`/`MC_STORE_WARMUP`/
  `MC_STORE_CLIENT_METRIC_BANDWIDTH`）、客户端资源（`MC_GLOBAL_SEGMENT_SIZE`）、
  ylt RPC 连接池（`MC_YLT_RPC_POOL_*`/`MC_OFFLOAD_RPC_THREAD_NUM`）、日志
  （`MC_HIFREQ_LOG_SAMPLE_RATE`/`MC_LOG_ENABLE`/`MC_LOG_DIR`/`MC_YLT_LOG_LEVEL`/
  `MC_YLT_LOG_MAX_FILE_SIZE`/`MC_YLT_LOG_MAX_FILES`）、传输层（`MC_SLICE_SIZE`/
  `MC_WORKERS_PER_CTX`/`MC_NUM_CQ_PER_CTX`/`MC_MAX_WR`/`MC_URMA_TRANS_MODE`/
  `MC_OFFLOAD_PUSH`）。
- **部署**：`deploy_scripts` 自动随 env.sh / runner / client 一起推送到所有参与节点；
- **加载**：两个 runner 脚本在 `source env.sh` 之后 source 本文件（带 `-f` 防御检查，
  文件缺失不报错）；generate-data / remove-keys / prepare-store / benchmark / pipeline
  全模式生效；
- **覆盖顺序**：`env.sh`（编排器生成）→ `env.mooncake.sh`（同名变量以本文件为准）→
  命令行 inline 注入（如 `MC_YLT_LOG_PATH`，永远最优先）；
- **所有权变更**：以下变量已从 global.json / 编排器硬编码迁移至本文件（原字段/生成行
  已删除，写回 global.json 也会被本文件覆盖）：`MC_HIFREQ_LOG_SAMPLE_RATE`（原
  `mc_hifreq_log_sample_rate`，默认 `0.01` 即 1% 采样）、`MC_YLT_LOG_LEVEL`（原
  `ylt_log_level`）、`MC_YLT_LOG_MAX_FILE_SIZE`/`MC_YLT_LOG_MAX_FILES`（原编排器
  硬编码 50MB/3）、`MC_GLOBAL_SEGMENT_SIZE`（原 `global_segment_size`，纯客户端 0）。

### 7.3 日志体系

客户端进程有三条日志流，落点如下（`<LOG_FILE>` 为对应 stage 的 client 日志，随
`cfg_name.*` glob 自动拉回本地 `outputs/<ts>/logs/<cfg>/`）：

| 日志流 | 承载内容 | 落点 |
|---|---|---|
| Python stdout（`log()`/`emit()`/RESULT） | 进度打点、META/SUMMARY/RESULT | 合并进 `<LOG_FILE>`（与 C++ stderr 按时间交织） |
| C++ glog（`LOG()`/`MC_LOG()`） | setup 期连接证据：`ConnectToCvmSubmasters`、`connected to submaster`、`Loaded partition routing`、`Version mismatch`、`MountSegment` 等 | **stderr**，被 `2>&1` 合入 `<LOG_FILE>` |
| C++ ylt easylog（coro_rpc 内部） | 连接池事件、建连失败细节（connect/fail/refuse/timeout） | `<LOG_FILE>.ylt.log`（绝对路径，multi-client 带 `===== client.N =====` 分节头） |

关键说明：

- **Python 输出实时可见**：客户端启动即把 stdout/stderr 设为行缓冲，重定向到文件也逐行落盘；
  关键阶段（连接 master、setup 完成、generate-data/remove-keys/prepare 起止、pipeline 各阶段）都有带时间戳的
  `[HH:MM:SS]` 进度行——挂死时最后一行即挂点（如 `connecting to mooncake master (...)` 表示
  卡在 setup/建连，`remove-keys start (scope=full)` 之后无 `remove-keys done` 表示卡在 `remove_all`）。
- **glog 级别不可从 Python 调整**：`store.so` 加载路径不调用 `InitGoogleLogging`，未初始化时
  glog 全部输出到 stderr 且 `GLOG_v`/`minloglevel` 环境变量不生效——只能通过捕获 stderr 获取。
  若其他库恰好初始化过 glog，日志会改写到 `/tmp/python3.<host>.<user>.log.*`，可用
  `ls /tmp/python*.log*` 排除。
- **ylt easylog 配置**：级别经 `MC_YLT_LOG_LEVEL`（env.mooncake.sh，默认 `info`），
  路径由 run_benchmark_*.sh 强制设为绝对路径（修复默认相对 `logs/rpc.log` 随 cwd 丢失的问题）；
  轮转上限 `MC_YLT_LOG_MAX_FILE_SIZE=50MB`、`MC_YLT_LOG_MAX_FILES=3`（均在 env.mooncake.sh）。
  **空 `.ylt.log` 为已知行为**：Mooncake 以 async 写且 `flush_every_time=false`（硬编码）初始化
  easylog，info 级日志量通常不足以撑满 ofstream 缓冲，叠加客户端 `os._exit`（双 free 规避）
  跳过静态析构 flush → 缓冲内容永不落盘。诊断 coro_rpc 问题时在 env.mooncake.sh 临时改
  `MC_YLT_LOG_LEVEL=debug` 靠日志量自然落盘（尾部可能缺最后几 KB）；per-RPC 高频诊断日志
  走 glog（`MC_LOG`）不依赖该文件。未来 Mooncake 将 `flush_every_time` env 化
  （`MC_YLT_LOG_FLUSH`）后取消面板注释即逐条实时落盘。
- **MC_LOG 异步刷盘**：C++ `MC_LOG` 走 ring buffer + 后台线程 + 1s 周期 flush，`kill -9` 会丢
  最后一秒日志。排查挂死时先 `kill -TERM`（atexit flush）或等待 ≥1s 再读文件；编排器 FAIL
  清理路径已按 `kill → sleep 1 → kill -9` 顺序执行。

诊断 grep：

```bash
# glog 侧：连接建立证据
grep -E "ConnectToCvmSubmasters|connected to submaster|Loaded partition routing|Version mismatch" <LOG_FILE>
# ylt 侧：coro_rpc 建连细节（连接池对 submaster 的建连失败在这）
grep -iE "connect|fail|refuse|timeout" <LOG_FILE>.ylt.log
```

### 7.4 configs/<category>/<scenario>.json（场景配置）

场景配置按类别放在子目录中：

- `configs/basic/` — 接口级 benchmark（20 个正式场景）
- `configs/basic/demo/` — 冒烟用例（simple-*，非主测试）
- `configs/pipeline/` — 精排/召排场景（48 个正式场景）
- `configs/pipeline/demo/` — 冒烟用例

basic 场景字段：

| 字段 | 说明 |
| --- | --- |
| scenario | 场景名（basic 场景统一为 "basic"，共享同一 key 空间） |
| work_mode | 业务类型（basic 场景为 operation 名，仅记录） |
| operation | put / put_batch / put_from / upsert_from / get / get_batch / get_into / get_buffer；mixed 为 "<写>/<读>"（如 "put/get"） |
| protocol | tcp / ub / rdma（ub 的设备名在 global.json `protocol.ub.device` 中配置） |
| client_node | client 所在节点（决定 ssh 目标） |
| key_prefix | key 前缀 |
| key_count / data_size / batch_size / put_ratio | 见 3.2 |
| duration | 压测时长（秒，可选），仅 get / get_batch 支持 |
| params | 并发组合数组 `[{"num_clients": N, "num_threads": T}, ...]`，逐组顺序执行 |
| warmup | 预热配置 `{duration: N}`（默认 5s）：以**正式同规模**（同 key_count/data_size，独立前缀 `mc_warmup*`）循环执行正式操作至到期，预热数据即删；纯读族先一次性批量预填（put 为 create-only，写/混场景不预填以免正式轮 no-op） |

pipeline 场景字段见 3.3（含 `writer`/`reader` 角色块，无顶层 store_node）。

### 7.5 测试阶段（--mode）

- `generate-data`：按固定种子生成数据文件并持久化
- `remove-keys`：`--scope key-prefix` 仅清理本场景 key（`batch_is_exist` + `batch_remove` 分类统计不存在/失败）；`--scope full` 使用 `remove_all()`，失败即报错退出，无回退
- `prepare-store`：`batch_is_exist` 检查存在性，仅对缺失 key 执行 `put_batch` 补写
- `benchmark`：`--warmup true|false`，预热在正式测量前执行小规模运行
- `pipeline`：生产-消费 pipeline 模式（精排/召排，按 `--role writer|reader` 分派）

### 7.6 各操作类型完整流程

- `put / put_batch`：generate-data → remove-keys → warmup → benchmark
- `get / get_batch`：generate-data → prepare-store（先检查数据是否存在）→ warmup → benchmark
- `mixed`：generate-data → remove-keys → prepare-store → warmup → benchmark

`duration`（可选，全部 basic 操作支持）改变 benchmark 阶段的负载形态：缺省跑一遍结束；设置后
get 家族循环读取预填数据直至到时；put 家族与 mixed 以"完整遍历自己 key 分片"为一轮，put 侧跑满
一轮后客户端清除自己的 key（维护动作不计时、不产生 RESULT）再进入下一轮，直至到时。阶段流程不变。

### 7.6.1 remove-keys 触发时机

层级约定：**场景** = 一次 `benchmark.py` 调用（可含多套配置）；**配置** = 单个配置文件运行。

basic 场景：

| 时机 | 动作 | 日志 |
| --- | --- | --- |
| 场景启动 | 无 | — |
| 配置启动 | remove-all（`--scope full`） | `<配置名>.remove-keys.log` |
| put/put_batch/mixed 每个 combo 运行前 | remove-all（`--scope full`，保证写入隔离） | `<配置名>.remove-keys.log`（覆盖） |
| 配置结束 | 仅删除本配置写入的 key（`--scope key-prefix`） | `<配置名>.remove-keys-end.log` |
| 场景结束 | remove-all（`--scope full`，兜底失败配置遗留） | `final.remove-keys.log`（scp 回 results 的 `logs/` 目录） |

pipeline 场景：

| 时机 | 动作 | 日志 |
| --- | --- | --- |
| 场景启动 | 无 | — |
| 配置启动 | remove-all（`--scope full`） | `<配置名>.remove-keys.log` |
| 配置结束 | remove-all（`--scope full`；pipeline 运行期清空了 `MC_KEY_COUNT`，key-prefix 不可用） | `<配置名>.remove-keys-end.log` |
| 场景结束 | remove-all（`--scope full`，兜底） | `final.remove-keys.log`（scp 回 results 的 `logs/` 目录） |

场景结束的 remove-all 在**最后一个成功配置**的主节点上执行（该配置返回的 runner/日志目录可复用）；
配置失败时其配置结束清理不会执行，因此场景结束兜底必须执行。该步骤失败仅 `[WARN]`，不影响整体结果汇总。

### 7.7 key 格式

正式数据：`mc_bench*{scenario}*{index:08d}`，例：`mc_bench*basic*00000000`（basic 各场景共享同一
key 空间，靠 remove-keys 串行隔离）。
预热数据：`mc_warmup*{scenario}*{pid}*{index:08d}`，测试结束即删除。

## 8. 运行方式

### 8.1 部署形态与配置分割

部署配置按形态分割（测试用例共享）：

```
configs/
├── _ssh/     # 真机三件套（cluster/global/profile，example 已提供）
├── _k8s/     # k8s 三件套（同上 + templates/benchmark-pod.yaml.tpl）
├── basic/ pipeline/ …  # 测试用例：两种形态同一套
└── _spdiag_trees/
```

```bash
# 真机通道（默认，缺省旗标兼容旧行为）
python benchmark.py -f configs/basic/put.json
# k8s 通道（basic：每配置一个 pod；pipeline：每角色一个 Deployment，pod=进程）
python benchmark.py --k8s -f configs/basic/put.json
```

前置条件：

- 集群中 mooncake_master、mooncake_store 已手动启动；
- 编排机安装 Python 依赖：`pip install -r requirements.txt`（**paramiko**——SSH 传输纯 Python
  实现，密码/密钥登录，无需外部 ssh/scp/sshpass 二进制，Windows 原生可用）；节点缺省走密钥
  登录（`ssh_key` 空 = 默认密钥 + ssh-agent），配 `passwd` 字段走密码登录（每节点独立，明文
  存于 cluster.json，已 gitignored）；
- **k8s 预运行脚本**：`k8s-deployment/scripts/k8s-prerun.sh` 会在 benchmark
  流程开始前在 controller 上执行一次（检查/导入镜像等自定义前置操作）；
  返回非零即终止运行；standalone `--clean-up` 与 dry-run 不执行。
- **k8s 通道额外前置**：
  - controller（`127.0.0.1` 可本地）有 `kubectl` + kubeconfig，具备
    **namespace/pod/configmap 的 create/delete** 权限；
  - 镜像含 mooncake SDK + `python3` + `bash` + **`tar`**（`kubectl cp` 依赖），
    ub 协议还需 `urma_admin`；
  - `configs/_k8s/cluster.json` 配 `k8s.image/namespace/workspaces`；
  - 脚本经 ConfigMap 挂载（只读），per-pod 值（fabric IP / urma 设备）容器内自动解析；
- 服务器已安装 mooncake Python 包。

首次使用前，按部署形态复制模板并修改（三件套都在 `_ssh/` 与 `_k8s/` 下）：

```
# 真机三件套（必须同时存在）
cp configs/_ssh/cluster.example.json configs/_ssh/cluster.json
cp configs/_ssh/global.example.json  configs/_ssh/global.json
cp configs/_ssh/profile.example.json configs/_ssh/profile.json
# k8s 三件套（必须同时存在）
cp configs/_k8s/cluster.example.json configs/_k8s/cluster.json
cp configs/_k8s/global.example.json  configs/_k8s/global.json
cp configs/_k8s/profile.example.json configs/_k8s/profile.json
```

> `--config` 按给定路径**原样**解析（相对当前目录或绝对路径），不再默认拼接 `configs/` 前缀。

```
# 运行 basic 类别下全部场景（恒递归，含 demo/；仅排除 _ 前缀碎片）
python benchmark.py --config-dir configs/basic
# 只运行 basic 类别下指定场景
python benchmark.py --config configs/basic/get.json
# 运行 demo 冒烟用例
python benchmark.py --config-dir configs/basic/demo
# 多值：逗号分隔多个目录/文件，两者可并存（--config-dir 展开在前，--config 文件在后）
python benchmark.py --config-dir configs/basic/demo,configs/pipeline/demo --config configs/basic/get.json
# 指定集群/全局配置文件
python benchmark.py --cluster configs/cluster.json --global configs/global.json \
    --config configs/basic/put.json
# 关闭预热；仅打印命令不执行
python benchmark.py --config configs/basic/put.json --no-warmup --dry-run
# 覆盖传输协议（tcp/rdma/ub，优先级最高，覆盖 JSON 配置值）
python benchmark.py --config configs/basic/put.json --protocol tcp
# 独立清理：删除 cluster.json 全部节点的远程测试目录
python benchmark.py --clean-up
# 运行并追加清理阶段（与 --config/--config-dir 共现时）
python benchmark.py --config configs/basic/get_local.json --clean-up
```

### 8.2 停止与清理

WebUI 点击「停止」或命令行 Ctrl+C 时，benchmark **不会立即被杀**，而是先进入清理阶段：

- **k8s**：删除本次运行的 namespace（级联删除 pods/configmaps）；
- **SSH**：按 `.state` 台账终止远端 client/stage/profiling 进程（reader 先 HTTP /shutdown）；
- 默认等待 60s（环境变量 `MCWEB_STOP_GRACE` 可调），超时才强制 kill；后台再做一次兜底清理；
- 第二次 Ctrl+C 立即强制退出（跳过剩余清理）；
- 普通停止**保留**远端日志/数据与 controller workspace；只有 `--clean-up` 才删除；
- 本地 `webui/data/runs/<id>.log` / `outputs/` 保留用于排查；run 状态先 `stopping`，最终 `stopped`；
- scheduler 执行中的任务同样走优雅停止（stop 文件 + 信号 + grace）。

运行框还提供红色 **clean-up** 按钮：二次确认后启动 standalone clean-up
（k8s 删除配置的 namespace/pods/configmaps 与 controller workspace；SSH 删除
cluster.json 所有节点的 remote_dir；本地 outputs/日志保留）。该操作使用当前选择的
mode + cluster + global，**不需要 profile**，不可恢复。

## 9. 结果目录结构

```
outputs/<时间戳，如 20261010-1308>/
├── <配置名>.csv                # 各用例性能明细（按配置文件名；pipeline 为双 Schema 40 列）
├── benchmark_detail.csv        # 全部用例汇总（pipeline 仅 writer/reader TOTAL 行）
├── profiling/                  # run 级异常值台账（跨配置聚合）
│   ├── outliers.json
│   └── outliers.slices.txt
└── logs/
    ├── final.remove-keys.log   # 场景结束兜底 remove-all 日志（最后一个成功配置节点）
    └── <配置名>/               # 每个配置一个子目录
        ├── <配置名>.generate-data.log
        ├── <配置名>.prepare-store.log
        ├── <配置名>.remove-keys.log
        ├── <配置名>.benchmark_c{clients}_t{threads}.log
        ├── profiling/<节点>/   # 该配置的 profiling 产物（多配置 run 互不覆盖）
        │   ├── spdiag.show.txt
        │   ├── spdiag_tree.<接口>.txt   # 自动生成的文本打点树（见 10.4）
        │   └── perf.data / *.out ...
        └── (pipeline) <配置名>.benchmark_c1_t1.reader_port{port}.log / .writer{gid}.log ...
            （脚本级启动失败时可能保留非空 .nohup 诊断文件，成功时自动清理）
```

## 10. 本地分析工具

### 10.1 plot_latency.py（时延统计图）

根据客户端日志中的 RESULT 行绘制**点线图**：横轴 = 第 i 个请求，纵轴 = 时延(ms)；
横向虚线标注 `avg`/`max`（恒定）与 `p99`/`p999`/`p9999`（样本量门控：分别需 ≥100/1000/10000 个样本，不足则不加线，不同颜色 + 数值），`1ms`/`2ms` 灰色点划参考线；
高于离群阈值的样本从主序列剥离并以红色 `x` 单独标注。

```bash
# 单个日志（图落在日志同目录，即 outputs/<ts>/logs/<配置名>/）
python scripts/plot_latency.py --log outputs/20261019-1012/logs/put/put.benchmark_c1_t8_8MB.log
# 整个配置目录（递归扫描 *.log，逐文件出图；pipeline_read 日志自动加绘 queue_wait 图）
python scripts/plot_latency.py --log outputs/20261019-1012/logs/rank_pulse_1w2r_1x_n2
# 指定离群阈值（缺省自动 = p99 × 10 取整）与输出目录
python scripts/plot_latency.py --log <日志> --outlier 50 --out /tmp/figs
```

- 仅 `OK` 样本进入主序列；ERR/MISS/离群数量见图题角注与控制台输出
- pipeline reader 日志（7 字段 RESULT）自动额外生成 `<日志主干>.queuewait.png`
  （queue_wait 独立按自身分布计算离群阈值）
- **横轴时间线**：新格式日志（首字段时间戳）横轴为时间（HH:MM:SS 刻度），顶部次轴同时
  标注 request #i；旧格式日志自动回退为 request#i 横轴
- **离群双图**：存在离群值时每个统计量出两幅——原名图（包含离群值，红 x 标注，分位线按
  全量计算）+ `.trimmed.png`（剔除离群值，分位线按剔除后数据重算）；无离群仅单图
- 依赖 matplotlib：`pip install matplotlib`；输出 PNG（dpi 150）
- **新 run 自动绘图**：benchmark.py 主流程结束后自动对本 run 的 `outputs/<ts>/logs/`
  全量出图（子进程隔离，绘图失败仅 `[WARN]` 不影响测试结果）；`--no-plot` 跳过

### 10.2 run_schedule.py（夜间定时串行执行）

在指定时刻串行运行命令（夜间无人值守性能测试），命令输出追加写入各自指定的
文件。脚本与计划位于 `schedule/` 目录，纯标准库无第三方依赖：

```bash
cd schedule && cp plan.example.json plan.json   # 编辑自己的计划（plan.json 已 gitignore）
python run_schedule.py --plan plan.json
python run_schedule.py --plan plan.json --dry-run   # 白天核对执行计划
```

### 10.2.1 WebUI（webui/backend，本地网页控制台 + HTTP API）

后端纯标准库（stdlib）、双平台（Windows/Linux），在编排机上启动后即可通过网页或
HTTP API 完成"选配置 → 运行 → 看日志/结果/图 → 改配置 → 管计划"的全流程：

```bash
python -m webui.backend.main                       # http://127.0.0.1:8080
python -m webui.backend.main --port 8080 --bind 0.0.0.0   # 开放局域网（无鉴权，内网用）
python -m pytest webui/tests -q                     # 测试（亦可 python webui/tests/test_*.py 直跑）
```

能力（详见 `webui/API.md`，`GET /api/help` 同样返回）：

目录结构学习 Services-Deployment：`backend/`（routers 按域拆分）+ `web/`（前端成品，
vendored Vue3 + Element Plus 约 1.8MB 入库，无构建、离线可用，URL 前缀 /static/）+
`data/`（运行时状态，gitignored）+ `backups/`（编辑备份，gitignored）+ `tests/`，侧边栏导航 + 亮暗双主题（首次跟随系统，localStorage 持久化）：

- **配置维护**：运行框（通栏最上方：选中文件展示【目录/文件分开，目录先执行】+ cluster/global/
  profile 下拉【候选来自通用配置自动推导】+ dry-run/no-warmup/no-plot/protocol 选项 + 运行按钮）；
  左列**通用配置**（configs 根下全部 `*.json`，过滤 `*.example.json` 模板）+ **运行配置**
  （configs 下所有非 `_` 目录的层级树）；右侧编辑器在线编辑（写入前自动校验——复用编排器自身
  的场景配置校验；自动备份到 `webui/backups/`）。树用**复选框**选择运行范围：勾目录=整目录
  收编（子孙不可单独取消）、勾文件=独立选中（父目录半选）、目录选中后其下已独立选中的文件
  自动去重（取消目录后恢复独立选中）；提交为 `--config-dir a,b` + `-f x,y` 多值形式，目录先执行
- **运行**：仅观察——状态卡（id/状态/耗时/rc/产物目录）+ 停止按钮 + 编排器日志实时滚动
  （FAIL/ERROR 高亮）+ 历史 runs 表格；运行完毕后手动点击「查看运行结果」跳转结果页
- **Rank + Recall 并行（k8s）**：启动方式切换为该模式后，分别选择 rank/recall 的
  cluster 与 global 配置（可对应不同 namespace、etcd/master 服务），配置树中可一次勾选
  两类测试；父任务按继承后的 `work_mode` 自动分组并同时启动两个 benchmark。统一日志以
  `[rank]` / `[recall]` 标记，产物收在同一 run 的 `rank/`、`recall/` 子目录；STOP 会同时
  通知两边并按各自 namespace 清理。该模式要求选择中两类配置均非空
- **Rank + Recall 并行（真机 CLI）**：使用
  `python3 scripts/run_rank_recall.py --ssh ...`；rank/recall 可共用 worker
  cluster 配置，但必须指向两套独立 Store/global 配置，避免两边的 remove-keys
  互相删除数据。kvtest smoke 已为两边配置不同的 HTTP 与传输端口基址。完整命令见
  `configs/kvtest/README.md`。
- **运行结果**：左侧 runs 列表（跳入自动聚焦最新）；右侧单窗格 / **对比模式**（上下双窗格
  并排查看，CSV 表格与图片直接对照）；**同文件锁定**默认开启（上窗格选文件后下窗格自动
  匹配同名文件）；支持 CSV 表格渲染、图片直接显示、JSON pretty（profiling 指标占位：
  profiling/outliers.json）、文本 tail
- **Schedule**：计划增删改 + 启停 scheduler；触发时刻若 benchmark 在跑会**等它结束**
  再执行（scheduler 等待期允许手动发起 run，响应带 warning）
- **并发规则**：单一执行槽——benchmark（并行模式的父任务仍只占一个槽位）或 scheduler
  任务运行中新 run 请求返回 409
- 运行历史与日志持久化于 `webui/data/runs/`（gitignore）

触发模型（混合）：任务显式带 `date`+`time` 则睡到该时刻（已过点立即执行）；
省略时刻则链式（上一条完成 + `wait_seconds`）。失败按 `on_fail`（continue/abort）。
输出文件带 `===== 起止/rc/耗时 =====` 分隔头，多次运行追加不丢历史。
计划文件格式详见 `schedule/README.md`。

- **进程台账 `.state`**：所有远端 client 进程（pipeline reader/writer、basic 客户端）启动即记录
  （ip/节点/端口/pid/marker，仓库根 `.state`，已 gitignore）；正常/失败退出自动清除对应行。编排器每次
  启动、`--clean-up` 与 **WebUI 停止 run** 时自动 **reap** 残留：kill 前校验远端 `/proc/<pid>/cmdline`
  含台账 marker（basic 直启客户端 = `mooncake_benchmark_client`；pipeline 的 pid 是
  `run_benchmark_pipeline.sh` bash 包装进程，python 客户端为其子进程，防 pid 重用误杀）、有端口的
  reader 先 HTTP /shutdown 优雅关停，再 **树杀**（`pgrep -P` 连同子进程一并 TERM → KILL，
  防止只杀包装进程孤儿化客户端）。手动终止编排器后再次运行即可自动清场上次残留。

### 10.3 性能诊断配置（profiling/）

benchmark 运行期间自动激活诊断工具（spdiag / perf / bpftrace 调度与 off-CPU），结束后
收集采样并生成异常值追踪。`configs/_ssh/profile.json` / `configs/_k8s/profile.json`
（模板 `profile.example.json`，已 gitignore）控制各工具 enabled 开关；`--profile <路径>`
显式指定。cluster/global/profile 三者必须同时存在，缺失时报错并提示从 example 复制。
诊断进程纳入 `.state` 台账，崩溃后可清理；诊断故障仅 `[WARN]` 不影响测试结果。
产出：`outputs/<ts>/logs/<配置名>/profiling/<节点>/{spdiag.show.txt, perf.data, runqlat.out}`（**按配置隔离**，多配置 run 互不覆盖）+
run 级异常值台账 `outputs/<ts>/profiling/outliers.json` 与时间窗切片；手动追踪
`python profiling/profiling.py --trace outputs/<ts> --at HH:MM:SS.micro`。
详见 `profiling/README.md`。

### 10.4 spdiag 打点树（profiling/spdiag_tree.py + configs/_spdiag_trees/）

运行结束后自动把收集到的 spdiag 表按**接口打点树定义**（`configs/_spdiag_trees/*.json`，
如 `get_buffer.json`）挂载统计并生成**文本树**：`outputs/<ts>/logs/<配置名>/profiling/<节点>/spdiag_tree.<接口>.txt`。

- 树定义：`root{point, module, kind(root|phase|nested|leaf), order, children, glue_note}`，
  以 `(point, module)` 精确匹配 spdiag 输出行；新增接口 = 放一个新 JSON 文件
- 对账：`residual = parent.avg − Σ(子节点 avg)` 自动计算并附在树内（父与全部子节点
  有数据才对账）；`|r| > 1µs 且 > 2%·parent.avg → ALERT`（打点缺失/嵌套关系变更信号）
- 文本树带树形符号（`├─ └─`），可直接 cat 阅读；WebUI「运行结果」页选择该文件即渲染
  为可折叠/缩放的树状图（nested=包含盒、phase 横向按 order、nodata 半透明、残差 chip）
- 手动重生成：`python profiling/spdiag_tree.py --spdiag spdiag.show.txt --tree configs/_spdiag_trees/get_buffer.json [-o out.txt]`

## 11. 注意事项与待验证项

- API 语义以 `mooncake_api.md` 为准：`put` 为 create-only（key 存在时 no-op 不覆盖），因此 put
  类场景必须保证先 remove-keys 再 put（编排流程已保证，remove-keys 失败会终止场景）；
- `get` 缺失时返回空 bytes `b""`，本套件 value 恒非空，故以空结果判定 MISS；
- 数据路径错误码为 int 负值（如 OBJECT_NOT_FOUND），`remove-keys` 通过 `batch_is_exist` 前置判定区分
  "key 不存在"与"删除失败"，失败即报错退出；
- 构造使用无参 `MooncakeDistributedStore()` + `setup(...)`，`setup` 返回非 0 即报错退出；
- `local_buffer_size` 需满足 `num_threads × data_size` 的并发占用，避免缓冲区不足；
- `generate-data` 阶段自动检测：每次运行前 ssh 检查 `value.bin` 的文件大小是否匹配当前 `data_size`，
  匹配则跳过 generate-data，避免重复生成浪费。种子变更或数据大小变更时自动触发重新生成；
- `--clean-up` 参数：删除 cluster.json 中**全部节点**的远程测试目录（`rm -rf $MC_REMOTE_DIR`）。
  独立使用（不带 --config/--config-dir）时仅执行清理即退出；与运行参数共现时在跑完全部配置后追加清理。

### ReadCache R0 分阶段采样（2026-12-01）

使用包含 readcache profiling 的新 SPDK 镜像，保持原 R0 参数（512 MiB、
`NOF_READ_CACHE_ENABLED=1`、`POPULATE_ON_WRITE=0`、`backend_complete`）。
Service、QPS、CPU/内存、reader 线程及 key pool 均不需要为本轮诊断调整。

kvtest 路径自动在 `/start` 对齐屏障前，以及所有 benchmark 进程退出后采集
RPC/CPU 快照。后快照先于成功率校验和 remove-all，即使 reader 报错也会保留。
结果位于每个场景的 `logs/<scenario>/target_windows/<size>/`：

- `before.json`、`after.json`：含 Pod/container/bdev 身份、UTC 采集边界和采集错误。
- `before/`、`after/`：各 target 原始 RPC 与 `cpu.stat`。
- `compare.json`：缓存字节增量、采样阶段耗时/直方图增量、CPU 限流增量及 reactor/thread 窗口忙碌比例。

`compare.json` 的有效性只表示 target 窗口采集/计数可比较，不代表应用读写成功；
原 `require_success` 和内容校验继续独立生效。旧 SPDK 镜像没有 `profiling` 时会警告并
标记 unavailable；没有缓存的基线仍可比较 CPU/reactor 窗口。使用较短的 Windows
输出根目录，避免长路径导致快照缺失。

需要重新比较本地文件时：

```bash
python scripts/readcache_experiment.py compare <before.json> <after.json> --output <compare.json>
```

profiling 约采样 1/1024 次同步缓存核心调用，包含锁等待/持锁、索引查找、失效扫描、
分配/淘汰/释放、填充/命中/写预热复制。计数为 bdev 生命周期累计，channel 销毁后保留，
不随 CLEAN reset_stats 清零。每阶段平均值来自本窗口的 samples/total_ns 增量；
`lifetime_max_ns_after` 是生命周期最大值，不能当成本窗口最大值。
阶段有嵌套（例如 evict 包含 free，lock_hold 包含锁内工作），不可相加当作应用延迟。
采样时长为单节点 monotonic wall time，包含被调度挂起的时间；不直接等于 CPU 用时。
所有 target 按顺序采集，并非同一时刻的集群快照；各 core 的 observed_seconds 给出
实际比较区间。原有 `target_logs/` 结束日志照常保留。


### NoF 日志汇总与 HTML 报告

本目录的 2/16 节点 NoF rank、recall 配置使用 `k8s.log_collection = "summary"`。
mp-yh 在产生文件的 Pod 内按行扫描客户端的 kvtest stdout、glog 和 target 的
`nvmf_tgt.log`，将计数、延迟、代表记录与错误摘录传回。成功校验、绘图所需的
`summary.json` 和请求级 `samples.csv` 走原采集路径。需要逐行原文时，在本轮开始前将
`log_collection` 改为 `"full"`。客户端工作目录使用 emptyDir，Pod 删除后该目录随之释放。

结果位于 `logs/<scenario>/log-report.html`。浏览器可离线打开该文件，mp-yh
WebUI 的「运行结果」文件选择器也支持「报告」分组和「下载 HTML」。同处可选 ReadCache 的
`target_windows/<size>/compare.html`。在已有日志的机器上可直接运行：

```bash
python3 scripts/nof_log_report.py /path/to/logs/rank_official --output rank-report.html
```

`scripts/env.mooncake.sh` 中的 `MC_HIFREQ_LOG_SAMPLE_RATE` 决定 Mooncake 高频请求采样；
`MC_NOF_DEBUG=1` 打开 worker 的 QoS 统计，慢 task 的逐条输出还取决于阈值或 VSegment 采样。
`SPDK_URMA_STAGE_TRACE_US` 为正数时，默认文本 sink 会记录达到该阈值的 child；
报告将 target 时间戳无效的 child 单列。使用二进制 buffer sink 时，报告仅展示其收尾计数。
`SPDK_URMA_DIAG=1` 打开常规连接和命令诊断，默认 0；CR、RNR、注册失败持续输出。
target 端同名变量在 Service 的 `k8s-run_mooncake_nof_target.sh` 设置，需使用含该开关的 SPDK。
