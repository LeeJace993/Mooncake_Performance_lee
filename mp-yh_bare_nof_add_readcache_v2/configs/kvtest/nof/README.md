# NoF vsegment：配套当前 Service 的 MP 压测

> **2026-11-28 v4**：配套Service默认1024个1MiB large slot、1MiB RAID strip，Pod与节点大页自动计算。MP默认chunk为8MiB提交上限，实际按slot协商及NOIOB拆分；client大页仍为2Gi，CPU/普通memory保持现有模板。镜像须配套。见 [IOBUF-V4](../../../../Services-Deployment-main-bare_nof_modify_iobuf_v4/IOBUF-V4.md)。

## 选择配置

| 环境 | rank | recall |
|---|---|---|
| 16nodes controller | `configs/_k8s/cluster.16node-nof-rank.json` | `configs/_k8s/cluster.16node-nof-recall.json` |
| 2nodes controller | `configs/_k8s/cluster.2node-nof-rank.json` | `configs/_k8s/cluster.2node-nof-recall.json` |

名称表示 controller 环境，不强制节点数量。四份配置都不再包含 `fabric_ip`、`urma_device`、`nof_nodes` 或 `nof_urma`。只保留类型选择：

```json
"urma_dev": "raw"
```

可选 `bond` / `raw`，与 Service 实例一致。controller 连接设置沿用原有配置；16nodes 的 MP 工作区设为 `/home/user/Mooncake-Performance`，若实际安装路径不同，只调整 `controller_workspace`。

四份配置的 `k8s.image` 保留用户当前值，由用户更新到实际新版 runtime tag。Service 与 MP 的镜像选择独立；MP 的显式 tag 不会自动跟随 Service 的最新 tar。

## basic 用例与 Null bdev

同一份 NoF cluster/global 配置也支持 `configs/basic/demo/simple_get.json`：

```bash
python benchmark.py --k8s \
  --cluster configs/_k8s/cluster.16node-nof-rank.json \
  --global configs/_k8s/global.nof-rank.json \
  -f configs/basic/demo/simple_get.json
```

basic 使用 `k8s.template` 指定的 `benchmark-nof-pod.yaml.tpl`，kvtest/pipeline 使用
`k8s.deployment_template`。两条路径都开启 `MC_NOF_VSEGMENT=1`，并从 cluster JSON
透传 `urma_dev`；不再让 basic Pod 默认退回 bonding。basic Pod 与 Deployment 都通过 hostPath 挂载 `/dev/hugepages`，每 Pod 的大页 request / limit 均为 2Gi。

NoF 客户端的 SPDK capsule 默认 `tcp`，传输模式保持 RM，配套 v4 target 的传输配置。
`SETUP_PROTOCOL=ub` 保留：它不是 SPDK capsule 的选择开关，TCP capsule 也不等于
所有 URMA 数据搬运都变成 TCP。需要 URMA capsule 对照时，在运行面板中显式调整
`SPDK_URMA_CAPSULE_TRANSPORT`，并保证与实际 target transport 一致。

Null bdev 不保存写入内容。它可用于连接与命令通路实验，不能通过带内容比对的 get
或 kvtest verify 测试。basic 出现 `MISMATCH`、其他失败 RESULT、缺失测量结果时，
控制器现在把整轮标为失败并返回非零，仍保存 CSV 的失败计数和原日志。阶段的
`done rc=0` 仅表示进程正常退出，最终 SUMMARY 同时检查测量结果。绘图只采集 OK
样本，所以全部 MISMATCH 时不会有时延图；不会通过关闭内容校验制造成功结果。

启动日志同时打印设备、EID、NoF 开关、SPDK capsule 和模式，便于直接核对生效配置。

## 网络与设备发现

MP 使用 `hostNetwork: false`、`dnsPolicy: ClusterFirst`、`privileged: false`，由原有 device plugin 申请 `unifiedbus.com/ub_net_device: 1`。客户端只通过 URMA 访问远端 target，不挂载 `/dev/vfio`，不接管本地 NVMe；没有整棵 `/sys` 挂载，没有宿主机 fabric 地址映射。

- 本地地址来自 downward API 的 `POD_IP`，用于最终 kvtest JSON 的 `store.local_hostname` 和 `MC_TCP_BIND_ADDRESS`。
- 设备在各客户端 Pod 内执行 `urma_admin show --all` 动态发现；按 `urma_dev` 过滤，找不到所选类型时失败。不会根据 `/dev/uburma` 文件名推断逻辑设备。
- 集群规模 N 沿用原框架的 Ready 节点枚举；Deployment 和软 topology spread 复用原逻辑，没有额外 NoF 节点过滤或 affinity，也没有“必须两节点”的限制。
- writer/reader 通知使用编排器获取的客户端 Pod IP。端口不占宿主机，每个 Pod 可以使用相同角色端口。

每节点一个 client Pod 的 smoke 配置，在该 Pod 内分别启动一个 writer 和一个 reader。通过软 topology spread 尽量均匀分布；资源不足时不能据配置推断实际已经每节点各一个，需核对 Pod 分布。

## 运行 rank

先保持现有 Service `mooncake-nof-rank` 就绪。在 MP 工作区运行：

```bash
python3 benchmark.py --k8s \
  --cluster configs/_k8s/cluster.16node-nof-rank.json \
  --global configs/_k8s/global.nof-rank.json \
  --profile configs/_k8s/profile.json \
  -f configs/kvtest/nof/rank_smoke.json
```

WebUI 对应选择 `k8s` + `single`，cluster 选上述 16node NoF rank，global 选 `global.nof-rank.json`，用例选 `rank_smoke.json`。recall 换成对应的 cluster/global/smoke 配置，前提是 recall Service 也已单独验证；本轮现场反馈只确认了 rank。

使用与实际 Service 对齐的新版镜像，`imagePullPolicy: Never`；tag 由用户同步修改并先分发到节点。

## 大页与 CPU

MP每个client Pod（含writer+reader）保持 **2Gi / 2Gi 的2MiB大页request/limit**；CPU和普通memory完全沿用当前模板，本次不修改。client池与target iobuf分配路径不同，不按target slot大小同比调整。

Service target大页按slot自动计算；1MiB slot时每Pod为3Gi。当前rank 2个client+1 target、recall 6个client+2 target、两个master各1Gi时，申请27Gi，再留2Gi得到29Gi节点基础下限；实际Pod大页申请更大时自动提高，已有更大页池不缩小。

`SPDK_URMA_MAX_IO_SIZE=8388608` 保持配置上限；`MC_NOF_SUBMIT_CHUNK_BYTES` 默认8388608，target协商及namespace NOIOB决定实际拆分，无需随Service slot/stripe手动同步。显式chunk覆盖仍有效，旧256KiB覆盖需清除才能采用新默认；workers、qpairs、inflight、对象大小及副本数保持。

## 验收与整池注册

NoF 环境默认设置 `MC_NOF_WHOLE_POOL_REGISTER=1`，显式 JSON true/false 优先。global 配置只需 `master_type=etcd` 和 `etcd_endpoints`，不再要求单独填写 master RPC 地址：kvtest 完成已有的 etcd/HA 发现后，整池注册通过同一个已连接客户端查询 NoF 段。`require_success` 要求每个 writer/reader 都有成功请求，失败数和 verify_failures 为零。`*_smoke_no_whole_pool.json` 用于同负载关闭对照。

**需要重编并分发包含此次 Mooncake 修改的 kvtest/运行库镜像。** 旧的整池注册 helper 仍会把配置当成直连 RPC 地址，不能与这份仅 etcd 的配置搭配使用。新的 `USE_NOF_URMA` SPDK 初始化同时关闭本地 PCI 扫描，客户端不依赖 VFIO 挂载。此项是客户端修改，不改变 target 的 NVMe 接管流程；现场跨节点验证仍待完成。

Null bdev 与 `verify_level=size` 验证链路和大小，不是 SSD 内容或吞吐结论。本轮本地测试使用替身 kvtest 检查最终 JSON 和进程环境，尚未在集群运行 MP。

本次适配保持 kvtest 原有写读、通知、起停和统计逻辑；运行环境集中在 `env.mooncake.sh`，`run_kvtest.sh` 不增加 NoF 启动分支，CLI/WebUI 不增加 NoF 并行准入。详细范围见 `k8s_deploy/docs/15.MP配套当前已验证Service.md`。
