apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{MC_DEPLOY_NAME}}
  namespace: {{MC_NAMESPACE}}
  labels:
    app: mooncake-benchmark
    run: {{MC_RUN_LABEL}}
    role: {{MC_ROLE_LABEL}}
spec:
  replicas: {{MC_REPLICAS}}
  # pipeline 是短命基准负载：run 结束即删除整个 Deployment，
  # 不要在节点故障时自动补副本（补上的 pod 没有被 exec 启动进程）。
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: mooncake-benchmark
      run: {{MC_RUN_LABEL}}
      role: {{MC_ROLE_LABEL}}
  template:
    metadata:
      labels:
        app: mooncake-benchmark
        run: {{MC_RUN_LABEL}}
        role: {{MC_ROLE_LABEL}}
    spec:
      # exculde-ssd-v1: only nodes labeled ssd-nvme-ready run benchmark
      # client pods (keeps worker03 — 2 bare NVMe disks only — out of the
      # multi-SSD test node set). Label nodes with:
      #   kubectl label node <name> mooncake.openai.com/ssd-nvme-ready=true
      nodeSelector:
        mooncake.openai.com/ssd-nvme-ready: "true"
      hostNetwork: false
      dnsPolicy: ClusterFirst
      topologySpreadConstraints:
      - maxSkew: 1
        topologyKey: kubernetes.io/hostname
        whenUnsatisfiable: ScheduleAnyway
        labelSelector:
          matchLabels:
            app: mooncake-benchmark
            run: {{MC_RUN_LABEL}}
            role: {{MC_ROLE_LABEL}}
      # 占位符由 benchmark.py 渲染：{{MC_DEPLOY_NAME}} {{MC_NAMESPACE}}
      # {{MC_REPLICAS}} {{MC_RUN_LABEL}} {{MC_ROLE_LABEL}} {{MC_IMAGE}}
      # {{MC_CONFIGMAP_NAME}} {{MC_SCRIPTS_MOUNT}} {{MC_WORKDIR_MOUNT}}
      # 其余段落（securityContext/resources/imagePullPolicy/UB device
      # plugin）按你的集群环境自行维护。
      terminationGracePeriodSeconds: 5
      volumes:
      - name: scripts
        configMap:
          name: {{MC_CONFIGMAP_NAME}}
      - name: workdir
        emptyDir: {}
      - name: host-hugepages
        hostPath:
          path: /dev/hugepages
          type: DirectoryOrCreate
      containers:
      - name: benchmark
        image: {{MC_IMAGE}}
        imagePullPolicy: Never
        command: ["sleep", "infinity"]
        env:
        - name: POD_NAME
          valueFrom:
            fieldRef:
              fieldPath: metadata.name
        - name: POD_IP
          valueFrom:
            fieldRef:
              fieldPath: status.podIP
        - name: NODE_NAME
          valueFrom:
            fieldRef:
              fieldPath: spec.nodeName
        - name: MC_NOF_VSEGMENT
          value: "1"
        - name: urma_dev
          value: {{MC_URMA_DEV}}
        securityContext:
          privileged: true
        resources:
          requests:
            cpu: "16"
            memory: "64Gi"
            hugepages-2Mi: 2Gi
            unifiedbus.com/ub_net_device: 1
          limits:
            cpu: "16"
            memory: "64Gi"
            hugepages-2Mi: 2Gi
            unifiedbus.com/ub_net_device: 1
        volumeMounts:
        - name: scripts
          mountPath: {{MC_SCRIPTS_MOUNT}}
        - name: workdir
          mountPath: {{MC_WORKDIR_MOUNT}}
        - name: host-hugepages
          mountPath: /dev/hugepages
      # Deployment 的 pod template 强制 restartPolicy=Always（裸 Pod 模板
      # 的 Never 不适用于 Deployment）；容器为 sleep infinity，无副作用
      restartPolicy: Always
