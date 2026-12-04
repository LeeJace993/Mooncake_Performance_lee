# v4：IO slot / RAID stripe 与自动大页预算

> **2026-12-02 VSegment 更新（下文 strip 相关段落仅适用于旧 RAID0 场景）**：`NOF_RAID_STRIP_KIB` 与 `-R` 已移除，target 每盘导出一个 namespace。**iobuf 池公式没有变**，始终只由 large slot（chunk size）决定：`pool_bytes = 16384×8192 + 1024×NOF_IOBUF_LARGE_BUFSIZE`。stripe 以前只做合法性校验并回显成 `-R` 参数，从未进入分配公式；现在 `nof_iobuf_profile.py` 只传 `--slot`，helper 里残留的 `--stripe-kib` / `NOF_RAID_STRIP_KIB` 导出是死参数。I/O 拆分边界改为 URMA 协商的 `effective_max_io_size = slot` 与每块 NVMe 盘自身的 `optimal_io_boundary`；VSegment 的 2 MiB stripe 在 client/master 侧，不参与 target iobuf 分配。注意池是每个 target Pod 一份、按 poll group（reactor）预留，不随 namespace 数增长，但一个 Pod 现在服务 7（rank）/2（recall）个 segment，运行时共享池压力变大，需现场核对 populate 失败计数，必要时调 `-I` 的 pool count 或 `-C`。

2026-11-28：Service rank/recall 与 `../mp-yh_bare_nof_v4` 配套更新。日常只调整两项IO参数，大页申请自动计算。**CPU、普通memory requests/limits、worker/qpair、inflight、并发、副本及盘数均保持现有配置。** 本次没有部署集群、执行SSH或接管磁盘。

## 输入与默认值

Service面板或直接执行start.sh时设置：

```bash
export NOF_IOBUF_LARGE_BUFSIZE=1048576  # 字节：1MiB large slot，默认值
export NOF_RAID_STRIP_KIB=1024         # KiB：1MiB RAID0 strip，默认值
# NOF_HUGEPAGES_2MI_GIB 默认auto，无需随slot手工修改。
```

`nof_iobuf_profile.py` 验证slot是8KiB..8MiB的2次幂，strip是4KiB..8MiB的2次幂；支持128/256/512KiB与1/2/4/8MiB sweep。硬件队列与并发上限继续按既有配置工作，合法参数不等于所有尺寸/并发组合都已做硬件验收。

两项互相独立：slot限制单条URMA数据命令可承接的buffer，strip决定RAID映射与NOIOB边界。**只把slot改成1MiB，而strip仍是256KiB，命令仍可能按256KiB拆分。** 单盘target不创建RAID，strip参数不会人为将它变成多盘。

默认target参数：

```text
-I 16384,8192,1024,1048576 -O 8388608 -C 32
多盘时：-R 1024
```

small/large slot数量与PG cache均保持。slot变化不自动增减缓存数、CPU或worker。

## MP无需跟着slot改chunk

配套MP将 `MC_NOF_SUBMIT_CHUNK_BYTES` 默认设为8MiB提交上限，`SPDK_URMA_MAX_IO_SIZE=8388608` 保留。实际命令由target HELLO协商的slot上限和namespace NOIOB进一步拆分；不表示小slot会接收一条未拆分的8MiB命令。

例如对齐的8MiB对象：slot=1MiB、strip=1MiB时，预期8条1MiB命令；slot=1MiB、strip=256KiB时，预期32条256KiB命令。实际还需看LBA对齐、namespace与其他传输限制。

显式导出的 `MC_NOF_SUBMIT_CHUNK_BYTES` 仍优先，已有实例/环境保存256KiB时需要清除该覆盖，才能使用新默认。benchmark仍是一笔GET；此更新没有引入跨worker拆分。

## target Pod大页自动计算

每个独立部署的Service脚本目录都携带相同的纯计算helper，controller与target使用同一算法，无需在controller另找MP目录：

```text
pool_bytes = 16384 × 8192 + 1024 × large_slot_bytes
target_GiB = max(2, ceil((pool_bytes + 1GiB) / 1GiB))
```

沿用takeover的“池容量+1GiB”预留规则，向上取整为GiB；Pod的 `hugepages-2Mi` requests与limits由 `${NOF_TARGET_HUGEPAGES_GIB}` 自动渲染为同一个值。Linux大页尺寸始终是2MiB，不随IO slot改为1MiB。

| large slot | 原始池容量 | pool+1GiB | target Pod大页 | 并行节点基础下限 |
|---|---:|---:|---:|---:|
| 128KiB | 256MiB | 1280MiB | 2Gi | 26Gi |
| 256KiB | 384MiB | 1408MiB | 2Gi | 26Gi |
| 512KiB | 640MiB | 1664MiB | 2Gi | 26Gi |
| **1MiB** | **1152MiB** | **2176MiB** | **3Gi** | **29Gi** |
| 2MiB | 2176MiB | 3200MiB | 4Gi | 32Gi |
| 4MiB | 4224MiB | 5248MiB | 6Gi | 38Gi |
| 8MiB | 8320MiB | 9344MiB | 10Gi | 50Gi |

这仍是配置预算，不是硬件实测最低需求；运行时应核对hugetlb用量峰值及失败计数。原始takeover的4Gi检查底线仍由Pod内patcher改为2Gi，之后pool+1Gi规则会自动抬高需求，例如1MiB slot需要1088个2MiB页。patcher不在Pod内修改节点页池。

## 节点预算与并行Service

当前配套official布局为rank每节点1 target+2 client、recall每节点2 target+6 client；client每Pod2Gi大页，两个master各1Gi，并预留2Gi：

```text
基础节点下限 = 3 × target_GiB + 8 × 2GiB + 2 × 1GiB + 2GiB
```

这是针对当前配套布局的未来负载预留，不是凭空发现尚未创建的Pod。测试会与MP official配置及client大页模板核对；CPU和普通memory不参与该公式，也不被修改。

启动时的 `prepare_nof_hugepages.py` 还读取每个节点当前Pod申请，分别核对本Service target、peer target、MP client、master和其他大页消费者：

- 当前target使用“现有申请与即将部署的申请”较大值；peer、client和master也取实际申请与基础预留的较大值；已存在的client不会再完整重复加一次。
- 不同slot的peer target不会被较小profile覆盖。例如本rank target为3Gi、recall已有两个10Gi target时，节点下限提升至43Gi。
- 其他消费者的hugepage申请另加；Succeeded/Failed Pod与其他节点不计入。init容器申请保守累加，可能略多预留。
- 节点变更前再读取一次申请，发现增长则重新提高下限。

`NOF_HUGEPAGES_2MI_GIB=auto` 是默认值；旧实例保留的 `26`、`44` 等数字作为**额外下限**，不会压住自动值。例如8MiB slot+旧26Gi仍至少准备50Gi。已有更大物理页池不会缩小。若改变未来MP布局、非Pod大页消费者或在不同controller长期运行不同版本，应重新核对预算；脚本不会虚构其未来需求。

节点准备仍复用原Service的SSH/VFIO/大页流程。CPU、普通RAM、hugepage可用量不足时保留原失败检查，不自动减少你的CPU或memory配置来换取部署成功。

## 本地预览与部署后验收

只预览参数、不会访问集群或设备：

```bash
python3 services/k8s-2-mooncake-deployment-rank/scripts/nof_iobuf_profile.py \
  --slot 1048576 --stripe-kib 1024
```

启动日志打印slot、strip、每Pod大页和节点基础下限；节点准备打印最终每节点页数。target在注册namespace前通过 `nvmf_get_transports` 验证：

```json
{
  "trtype": "URMA",
  "max_io_size": 8388608,
  "effective_max_io_size": 1048576,
  "iobuf_small_bufsize": 8192,
  "iobuf_large_bufsize": 1048576
}
```

`effective_max_io_size` 和large slot应等于本次slot；缺字段或旧二进制仍报告8MiB会拒绝注册。通过 `bdev_get_bdevs` 核对RAID的 `strip_size_kb=1024`，并看实际WR长度和命令数。slot/stripe修改后需要重建target及重新连接initiator，不能只改变shell变量后沿用旧controller连接。

镜像tag仍由用户指定，必须包含已支持独立iobuf slot协商的SPDK与takeover。原有SSD_COUNT、节点与部署角色不变；11盘实验继续使用你实例中的11盘参数。本次1MiB最佳结果来自b1t1，其他并发场景需要单独验收。

## 本地验证边界

覆盖profile sweep、真实shell `-I/-R` 传参、模板大页渲染、混合peer/现有client/额外Pod的预算、旧node下限、RPC能力不匹配拒绝注册和MP chunk默认/覆盖。未执行真实SSH、kubectl、宿主机页池调整或SSD接管。

完整旧测试存在6处原有不一致：Service的readcache/writeback用例仍要求本目录未配置的功能，清理顺序用例未包含已有purge步骤；MP网络用例要求全部bond，但现有16node配置为raw。已对照修改前Service版本及未改动的MP配置确认，未为通过这些用例增加功能或改变设备选择。与本次IO参数、预算、传参与MP chunk相关的测试单独验证。
