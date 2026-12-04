> **2026-12-02 回到 VSegment（以此为准；下文关于 RAID0 / 单 namespace / 日志 grep 的早期描述均已过时）**：master 启用 `--cvm_segments_vsegment_exclusive=true` 与 `--vsegment_auto_plan=true`，target 不再传 `-R`，实例变量不再有 `NOF_RAID_STRIP_KIB`。`SSD_COUNT=7` 表示每节点接管 7 块盘，**每块盘各导出一个 namespace（nsid 1..7）并各自注册成一个 NoF segment**，条带改由 VSegment 的 2 MiB stripe 负责；`VSEGMENT_MEMBER_COUNT=7` 是一个 VSegment 的成员数，不是 target 数。挂载判据改为 master 的 CVM HTTP `/segment_view`（`--cvm_http_port=17703`），按 `(traddr, ns)` 逐段核对，不再 grep `MountNoFSegment_slow rc[0]`。VSegment 自动规划依赖 etcd HA 和干净的 quota 快照：换镜像/改参数后请用新的 etcd 或清空旧 quota 再注册。切回普通 NoF 的参数对照见 `docs/52.nof_vsegment参数设置与普通NoF切换_2026-11-22.md`。

> **2026-11-28 v4 自动IO配置**：默认large slot=1MiB、RAID strip=1MiB；只改 `NOF_IOBUF_LARGE_BUFSIZE`（bytes）与 `NOF_RAID_STRIP_KIB`（KiB），Pod/节点大页自动计算。1MiB slot时每target 3Gi，当前rank+recall/MP并行布局基础下限29Gi，实际Pod申请更大时自动提高。CPU、普通memory、worker/qpair及并发配置原样保留。完整计算、生效检查与MP配套见 [IOBUF-V4](../../IOBUF-V4.md)。下文早期操作历史以此说明为准。

> 2026-11-21 rank 性能基线已更新：默认 NVMe/raw、九成员、target 自动选择六个允许核且避开 CPU 0/1、Pod CPU 8/8、节点大页池 40 GiB。旧实例需覆盖冻结变量，旧 quota 需重新建立布局；MP 场景 JSON 保持不变。完整变更与镜像生效步骤见 `k8s_deploy/docs/33.rank正式负载优化配置与reader整池注册_2026-11-21.md`。以下旧操作示例中的覆盖值应结合该总结使用。

> **2026-11-24 当前配置**：支持真实 NVMe 的 rank + recall 共存，盘数继续由各自 k8s-2 的 `SSD_COUNT` 配置，不固定总数或 rank/recall 配比。rank 指每节点 target 的盘数；recall 指每节点两个 target 的总盘数（须为正偶数，两个 target 平分）。两端 bond + TCP capsule。选盘/记录/绑定使用共享 hostPath 的 flock，未释放的 claim 在 VFIO 绑定之前就排除；旧 namespace/slot 有残留时拒绝自动换盘。旧版服务升级前需正常停止并归还其磁盘，再更新部署脚本。不能只在旧实例上修改 SSD_COUNT。
>
> v4 client每Pod 2Gi、master 1Gi大页保持；target按slot自动计算，节点预算按配套布局及实际Pod申请计算。旧实例26/44Gi等值只作为额外下限，准备脚本不会缩小已有物理页池。


# K8s NoF vsegment rank 服务

> 本次设备修正：此 Modified 目录原先仍通过旧 Python 选择器扫描 `/dev/uburma`，可能把目录中的 `bonding_dev_1` 选给 master，而 admin 实际只返回 `bonding_dev_54`。现已删除该选择器及 shell 包装，统一在原 `k8s-mooncake_common.sh` 中动态执行 `urma_admin show --all`。master 先设置运行库路径再枚举设备。资源/网络 YAML、CPU、大页及 target 参数均未改。需要重新下发本目录并重建 master/Store；已运行的进程不会因 ConfigMap 更新自动更换设备。Pod Ready 与 register 成功均不等于 master 挂载成功。


此服务部署 `mooncake-nof-rank` 中的 etcd、master，以及每个可调度节点上一个 target Store Pod（原模型 `store*1*N`）。每个 Pod 创建一个 NoF namespace，并用 `nof_register` 注册。`start.sh` 根据 Store DaemonSet 的实际期望 Pod 数检查 master 日志中的 `MountNoFSegment_slow rc[0]`；`nof_register` 退出码 0 不代表挂载成功。

kvtest writer、reader 和压测流程由 `k8s_deploy/mp-yh` 中的 Mooncake-Performance 管理。它使用独立的 benchmark namespace；此服务不启动或管理 kvtest Pod。旧版本遗留的 `mooncake-kvtest-writer` Deployment 会在下次执行 `start.sh` 时从本服务 namespace 清理。

rank 与 recall 两套服务可在双方为 Null 或双方为新版 NVMe 时并行启动。NVMe 要求兼容的共享所有权记录和足够的真实空闲盘，并满足叠加后的大页与 URMA 资源申请。

## 前提和启动

先分发 `service.json` 指定的 NoF 镜像。**Store DaemonSet 带 nodeSelector `mooncake.openai.com/ssd-nvme-ready=true`**：只有打了该标签的节点会起 Store Pod（默认设计目的是把只有 2 块裸盘的 worker03 排除在多盘 SSD 测试之外）。参与节点用以下命令打标签：

```bash
kubectl label node master worker02 worker05 worker06 worker07 worker08 worker09 worker10 \
  mooncake.openai.com/ssd-nvme-ready=true --overwrite
```

这些节点均需能提供 URMA 设备、`pagesize=2M` 的 `/dev/hugepages` 挂载和至少 2Gi 可调度大页供一个 target 使用。master 由 Kubernetes 单独调度（不带 nodeSelector），其所在节点还需额外 1Gi；并行 MP 和 recall 按 IOBUF-V4 叠加。部署服务在创建业务 Pod 前自动准备节点页池和挂载（注意：`prepare_nof_hugepages.py` 仍遍历所有上报 URMA 设备的节点，不受此 nodeSelector 影响）；target Pod 内仍只校验。

在 Services-Deployment WebUI 设置 `service.json` 中的变量，或在 controller 上运行：

```bash
BDEV_MODE=null bash start.sh
```

Store target 使用各自的 POD_IP 监听和注册，可共用 4420；master 和 target 读取 `service.json` 的 `variables.urma_dev`，默认从各自 Pod 可见的 `/dev/uburma/bonding_dev_*` 自动选设备；切换裸设备需显式设置 `urma_dev=raw`。默认 Null bdev 只验证连通与挂载。真实 SSD 模式使用 `BDEV_MODE=nvme SSD_COUNT=N`：每个 Store 节点自动选 N 块可用整盘 NVMe；N>1 时本节点 target 用 RAID0 导出一个 namespace。takeover 在绑定前独立校验系统盘、swap、LVM 和 md；发现 VFIO 已接管的 NVMe 时自动选择失败，避免重启后换盘。首次使用前仍须核对所有将运行 Store 的节点的候选盘清单。

镜像内旧版 takeover 脚本由 ConfigMap 的 `k8s-patch_target_nvme_takeover.sh` 在运行时修复 2 MiB 大页使用方式；更新后的源码镜像会直接通过同一入口。Store 的 readiness 检查注册完成标记和 target PID，不依赖 kvtest。target 异常时 Pod 保持 NotReady，便于检查日志和盘状态。

### NVMe 注册完整容量

`SSD_COUNT` 只指定每节点接管的盘数，不再设置每盘最小容量；已移除固定的 `TARGET_CAPACITY_BYTES`。例如 `BDEV_MODE=nvme SSD_COUNT=11` 会选 11 块空闲整盘，并沿用 RAID0 单 namespace 的布局。接管完成后，脚本通过 `nvmf_get_subsystems` 查 namespace 对应的 bdev，再用 `bdev_get_bdevs` 返回的 `num_blocks × block_size` 注册该 namespace 的完整可用容量。同容量成员通常对应 11 × 单盘容量，具体以 RAID0 实际导出容量为准；不同容量成员可能受 RAID0 最小成员容量及条带对齐限制。

Null 模式也读取实际 Null bdev 容量，不再固定上报 100 GiB。无法取得 namespace、bdev 或有效容量时，不注册、不标记 Ready。启动日志打印 `Registering full namespace: ... capacity_bytes=...`。磁盘仍须通过无分区/文件系统、无挂载、非只读、无 holder 及 NVMe 驱动检查；未找到足够盘时会列出各候选的排除原因，不会接管系统盘或占用盘。已有实例中的旧 `TARGET_CAPACITY_BYTES` 即使仍在变量快照中，也不再用于选盘或注册。

等 `run/deploy.status=READY` 后，从 Mooncake-Performance WebUI 选择 `configs/kvtest/nof/rank_smoke.json` 和 `cluster.2node-nof-rank.json` 运行测试。停止服务执行 `bash stop.sh`；它先保存本实例 SSD 归还计划，删除带本服务标签的 namespace，确认 target 退出后再归还记录中的 SSD。

## 自动准备节点大页

`start.sh` 默认先在 controller 上运行 `scripts/prepare_nof_hugepages.py`，通过与镜像分发相同的节点 SSH 通道，准备所有上报 `unifiedbus.com/ub_net_device` 的节点，然后才创建 etcd、master 和 Store Pod。节点需已 Ready，controller 需能免交互 SSH 登录这些节点，节点需有 Python 3、findmnt、fuser、mount、umount 和 systemctl。

默认 `NOF_HUGEPAGES_2MI_GIB=28`（14336 页 × 2 MiB），覆盖当前 rank+recall Service、两套 MP 客户端，以及两个 master 同节点的预算；这个值是每节点总池下限，**不会在第二套服务启动时再次叠加 28 GiB**。如有其他大页业务或客户端配置变化，应调整预算。节点访问复用现有 controller 到节点的 root SSH，不新增账号或密钥配置。`NOF_NODE_PREP_TIMEOUT=180` 控制每节点等待 Kubernetes 容量上报的秒数。

准备过程显式操作 `/sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages`，保留更大的已有 2 MiB 池；检查其他尺寸页池没有占用/预留且没有已调度 Pod 的资源申请后，清理空闲的非 2 MiB 页池，避免本环境 DPDK 的多池挂载错误。随后创建或纠正 `/dev/hugepages` 的 `pagesize=2M` 挂载；页池改变或 Kubernetes 上报容量不足时逐节点重启 kubelet，等待 Node Ready 且 `allocatable.hugepages-2Mi` 达标。

如果旧挂载仍被进程或运行中 Pod 引用，准备会报出占用并退出；先停止这些旧工作负载，再启动服务，让新 Pod 获得正确挂载。不会对正在使用的挂载热切换。分配不足会报告实际页数，不会继续创建业务 Pod。`stop.sh` 保留节点页池和挂载，供其他服务复用；再次启动会重新检查，节点重启后也会重新准备。target 的 `NOF_HUGEPAGES_MODE=verify` 与运行时补丁保持不变。

## bonding 与裸设备选择

只改本服务 `service.json` 的 `variables` 中这一项，然后通过服务工具启动：

```json
"urma_dev": "raw"
```

可选 `bond` / `raw`，当前 `service.json` 默认 `raw`，用于裸设备对照。`start.sh` 将它传入 master 和 Store Pod；脚本从各 Pod 的 `urma_admin show --all` 有效 ACTIVE 行选择 `bonding_dev_*` / `udmac*` 及对应 EID index。同一设备有多个有效 EID 时选 index 最小的一项，TE、YLT 与 SPDK 都使用这一个 index，启动日志会打印选择结果。找不到所选类型时失败，不跨类型回退。无需另配设备 JSON、节点设备编号或 SSH 账号/密钥。直接在工作区启动时可用 `urma_dev=raw bash start.sh`。已有服务实例仍按框架规则使用冻结的变量快照，切换时在服务工具中覆盖 `urma_dev=raw`，再重建 master 和 Store Pod。

raw 模式关闭多路径、NUMA affinity 与 SPDK bonding，清除继承的 `MC_URMA_SET_BONDING_MODE`、`MC_URMA_BONDING_BALANCE` 和固定端口设置。MP 的 NoF 客户端配套使用 `MC_STORE_WARMUP=1` 和 `local_buffer_size=16MB`；本服务运行的是 SPDK target 与注册程序，不新增 Mooncake client 缓冲参数，也不改 target iobuf 或大页预算。

光互联与 EID 参数由启动脚本按当前环境处理，设备编号自动选择。Mooncake TE 的光互联芯片选路在 `4c0ea28c`，当前旧 `acd9e02d` 镜像不含该修改，实际验证需要更新镜像；SPDK 显式光互联芯片选路仍是独立实现边界，详见 `k8s_deploy/docs/13.bonding设备选择与光互联边界.md`。

## NVMe 模式的节点 VFIO 准备（v3）

`BDEV_MODE=nvme` 时，`start.sh` 给现有 `prepare_nof_hugepages.py` 追加 `--vfio`。
复用 controller 到节点的 root SSH，在创建 Store Pod 前准备 VFIO；不增加 SSH
账号/密钥变量，不要求容器包含 kmod，不挂载宿主机整棵 `/sys` 或 `/lib/modules`。
Null 模式不触发 VFIO 准备。

节点阶段先检查全部节点；缺少驱动时用 `modprobe --dry-run` 检查模块可用性，
随后逐节点加载 `vfio`，在宿主机开启并回读 `enable_unsafe_noiommu_mode`，加载
`vfio-pci` 并检查驱动目录。接受参数回读值 `1` 或 `Y`。参数属于 VFIO 核心模块，
不能假定 `modprobe vfio-pci enable_unsafe_noiommu=Y` 是有效参数写法。
该阶段不解绑、绑定或恢复任何磁盘。已就绪的节点不重复加载模块；服务停止时
不卸载节点模块，节点重启后下次 Service 启动会重新准备，无须容器自行加载。

运行时 takeover 补丁把镜像中的 lsmod/modprobe 检查改为真实 sysfs 状态校验。
Pod 只读驱动/noiommu 状态，不写节点模块参数；缺少条件时明确报错，不能靠
返回成功的假 modprobe 绕过。兼容旧镜像和已修复大页的镜像；未知脚本形态仍拒绝执行。
补丁在 ConfigMap 层执行，修复此问题不要求重新构建镜像。

rank 与 recall Store 都保留 `unifiedbus.com/ub_net_device: 1` 和动态
`urma_admin show --all` 选择；recall 残留的整棵 host-sys 挂载已移除。
JFS/URMA 的设备视图不由 VFIO 节点准备脚本修改。该资源值表示 plugin 的资源分配单位，
不等于 `urma_admin` 必须只输出一行；应核对实际授权的设备及 EID。

现有 Store 使用 privileged 模式。现场已确认：VFIO/noiommu 就绪后，容器内
`/sys` 仍是 `ro,nosuid,nodev,noexec,relatime`，因此接管前的写权限守卫正确拦截。
补丁现在检查 bind/unbind 和所有已选 BDF 的 driver_override；如果不可写，从
`/proc/mounts` 读取当前 `/sys` 的选项，保留其他选项并执行：

```bash
# 现场这组选项下的等价命令；脚本按实际选项生成，不是硬编码全部 flags。
mount -o remount,rw,nosuid,nodev,noexec,relatime /sys
```

现场同一 Pod 的对照已确认：原来的 `remount,bind,rw` 返回成功后 PCI 控制路径
仍不可写，而普通 `mount -o remount,rw /sys` 可以变为可写。因此改用普通 remount，
修正此前只处理 per-mount 只读标志的遗漏。本地模拟测试复现了该差异；真实接管
仍需应用 ConfigMap 后验证。

操作对象仍是现有 `/sys`，不引入宿主机 `/sys`、不创建新的 sysfs 挂载，也不递归
重挂 URMA 子挂载。普通 remount 可以改变 superblock 标志，同一 superblock 的其他
挂载可能看到该变化，不能将它描述为“仅影响容器”。现场表现与 superblock 只读
解释一致；若要严格区分两层只读标志，应检查 `/proc/self/mountinfo` 中挂载选项与
分隔符 ` - ` 后的 superblock 选项，而非仅凭 `/proc/mounts` 断言。Linux 接口语义见
https://man7.org/linux/man-pages/man2/mount.2.html 。

操作后重新检查全部控制路径；mount 被运行时拒绝、子挂载仍只读或相关路径缺失时，
仍在任何解绑之前退出。已可写时不执行 remount。该补丁直接复用镜像现有 mount
工具，不增加 Python helper、host-sys 卷或镜像构建步骤。原有系统盘排除、盘占用
检查及 unbind/bind 失败检查继续生效。新增补丁日志带 `PCI sysfs remount-rw`，可据此
区分旧 ConfigMap。实际设备/EID 视图仍需现场用 `urma_admin show --all` 对照核验。

已失败的 Store launcher 会停在 NotReady 等待诊断，不会在宿主机模块加载后自动
重试。现场应用需要先完成节点准备、更新该 namespace 实际使用的脚本 ConfigMap，
再重建失败的 Store Pod。已有成功接管磁盘的健康 target 应先单独核对，避免为了
修复八个失败节点而无区别重启全部 target；现有磁盘选择器仍会拒绝不明 VFIO 残留。

本地测试使用模拟 sysfs 和命令：覆盖模块缺失、预加载/内建驱动、缺少 kmod、
参数 Y/1、加载命令假成功但驱动未出现、Pod fail-closed、无整棵 sysfs 挂载及
现有 SSH 通道的参数传递。也对当前真实 takeover 源码做了补丁及重复补丁检查，
没有执行接管。现场模块加载、PCI 写权限和真实 NVMe I/O 仍待验证。


### stop.sh 自动归还本实例 SSD

新部署的 NVMe Store 在接管前，把选中的 BDF、原驱动和 PCI 标识原子保存到既有
Store 日志 hostPath 的 `.nof-nvme/<namespace UID>/`。每次启动单独记录，保留部分
接管失败的现场；不同 namespace incarnation 和 recall slot 分开。POD_UID 和
NOF_NVME_OWNER_UID 由部署脚本自动注入，无需用户增加 SSH 变量或 host-sys 挂载。
rank 同样设置 NOF_SKIP_VFIO_RESTORE=1，禁止底层 takeover 在启动时全节点还原磁盘。

`bash stop.sh` 的顺序为：

1. 通过现有 root SSH 通道读取本 namespace UID 的接管记录，保存为控制端
   `run/nvme-stop-plan.json`，并在删除前再次核对 namespace UID。
2. 删除本服务 namespace 并等待 target 容器退出。删除失败则不归还 SSD。
3. 再读一次持久记录，收集停止窗口内新产生的接管，保存完整重试计划。
4. 在宿主机检查 VFIO group/cdev 和进程 FD；仍有占用、无法核对设备或 PCI 标识
   变化时拒绝归还。只对记录中的 BDF 清除 override、从 vfio-pci 解绑并绑回 nvme。
5. 回读 driver 确认成功，将记录标记 released。失败返回非零，计划保留；即使
   namespace 已删除，也可再次运行同一工作区的 stop.sh 重试。已经 released 的
   记录不会再次操作设备，以免触碰后来被其他实验复用的盘。

不卸载 VFIO 模块，不缩减大页，不扫描恢复其他 VFIO NVMe。直接手动删除 namespace
不会触发宿主机归还；仍需在保留控制端计划的同一工作区运行 stop.sh。不要在停止
和归还期间启动另一个实例或进行 NVMe 热插拔。

Service 工具执行 stop.sh 的等待时间从 120 秒增至 300 秒（进程终止宽限不变），
以覆盖 namespace 的 180 秒删除等待及 SSD 归还。更新 backend/executor.py 后，需
重启 Service 工具后端才能使用新的等待时间。

**升级边界：旧版本启动的实例没有接管记录，不能只覆盖 stop.sh 就安全推断归属。**
遇到旧 NVMe Store 时脚本在删除 namespace 前拒绝自动恢复并提示。请先按原接管
日志核对 BDF、停止旧 target 并手动归还，再用本版本重新部署。新部署起会自动记账。

本地验证使用假 sysfs、假 Kubernetes/SSH 接口，不执行真实磁盘解绑；包含正常
归还、外部盘不动、忙设备拒绝、PCI 标识变化、部分失败重试、已归还盘被其他任务
复用、停止窗口新增记录和清理失败退出码。真实 VFIO 接管/归还需现场验证。

### 旧实例的手动恢复

成功 unbind/bind 是节点级状态。先停止对应 SPDK target 及其 I/O，核对 BDF
属于该实例，然后在该节点宿主机 root 下逐盘恢复。以下是示例，不自动批量执行：

```bash
BDF=0000:27:00.0  # 必须替换成该节点原接管记录的 BDF
DEV=/sys/bus/pci/devices/$BDF
# 确认无占用且 driver 指向 vfio-pci 后：
printf '\n' > "$DEV/driver_override"
printf '%s\n' "$BDF" > /sys/bus/pci/drivers/vfio-pci/unbind
printf '%s\n' "$BDF" > /sys/bus/pci/drivers/nvme/bind
readlink -f "$DEV/driver"
lsblk
```

若已指向 nvme，就不重复解绑。恢复后块设备名可能变化，以 BDF/序列号重新确认。

### 自动归还没有生效时，先查这四处

`stop.sh` 只归还**本实例自己记账**的盘；任何一处不满足，它就跳过（或拒绝）且不提示
"还有盘在 vfio-pci"。按顺序排查：

1. **namespace 里已经没有 Store Pod / DaemonSet。**
   `snapshot` 用 `kubectl get daemonsets,pods -l app=mooncake-store` 反推 host 日志根目录，
   两个都为空时 `plan.roots` 为空，`plan.nodes` 不会被填充，`finish` 什么都不做，
   只打印"没有 SSD 归还计划；未执行 PCI 操作"。典型场景：手动 `kubectl delete ns` 之后
   再跑 `stop.sh`，或 stop 之前实例已经因为启动失败被清理过。
2. **控制端 `run/nvme-stop-plan.json` 还在。**
   计划文件只在控制端工作区，不在节点上。换了工作目录、换了机器、或 `run/` 被清掉，
   就相当于"没有账本"，同样静默跳过。
3. **记录写在哪个 hostPath。**
   ledger 在 `<MOONCAKE_LOG_PATH>/store/slot-<STORE_SLOT>/.nof-nvme/<namespace UID>/`，
   `MOONCAKE_LOG_PATH` 默认 `/home/user/mooncake-logs/nof-rank`（见 `start.sh:75`）。
   改过变量、或换了 Store 槽位，旧记录就落在另一个目录里，`snapshot` 的 `roots` 找不到它。
   注意 `record` 在 takeover **之前**写入且是**追加**的，所以同一台机器上可能有多个
   UID 的记录；只有 `namespace_uid` 匹配的才会被归还。
4. **namespace 标签。**
   `snapshot` 要求 `mooncake.openai.com/bdev-mode=nvme` 且
   `mooncake.openai.com/managed-by=nof-vsegment-rank`（或 `-recall`），
   `stop.sh` 的 `delete_mooncake_namespace` 还要求 namespace UID 与计划一致。
   标签被改过、或者 namespace 是手工 `kubectl apply` 出来的，会直接报错而不是静默跳过。

以上都成立却仍报 `SSD still in use` / `cannot identify VFIO device node` / `VFIO group also
contains unowned device`，说明 target 已退出但宿主侧还有东西抓着设备（残留进程 FD、
同 IOMMU group 里另一个 vfio-pci 设备）。这几种 `finish` 会保留计划并返回非零，
修掉占用后**在同一个工作区重跑 `stop.sh`** 即可，已 released 的记录不会被二次操作。

排查时可用（只读）：

```bash
# 哪些 NVMe 现在在 vfio-pci 上
for d in /sys/bus/pci/devices/*; do
  [ "$(cat "$d/class" 2>/dev/null)" = "0x010802" ] || continue
  [ "$(basename "$(readlink -f "$d/driver" 2>/dev/null)")" = "vfio-pci" ] && echo "$d"
done
# 谁还开着这些设备的 FD
lsof /dev/vfio/* 2>/dev/null; for p in /proc/[0-9]*; do ls -l "$p/fd" 2>/dev/null | grep -q vfio && echo "$p"; done
# 本实例的接管记录
find /home/user/mooncake-logs/nof-rank -path '*/.nof-nvme/*' -name '*.json' | head
cat <控制端工作区>/run/nvme-stop-plan.json
```
