apiVersion: v1
kind: Pod
metadata:
  name: {{MC_POD_NAME}}
  namespace: {{MC_NAMESPACE}}
  labels:
    app: mooncake-benchmark
    run: {{MC_RUN_LABEL}}
    role: {{MC_ROLE_LABEL}}
spec:
  # exculde-ssd-v1: only nodes labeled ssd-nvme-ready run benchmark client
  # pods (keeps worker03 — 2 bare NVMe disks only — out of the multi-SSD
  # test node set). Label nodes with:
  #   kubectl label node <name> mooncake.openai.com/ssd-nvme-ready=true
  nodeSelector:
    mooncake.openai.com/ssd-nvme-ready: "true"
  hostNetwork: false
  dnsPolicy: ClusterFirst
  terminationGracePeriodSeconds: 5
  volumes:
  - name: scripts
    configMap:
      name: {{MC_CONFIGMAP_NAME}}
  - name: workdir
    emptyDir: {}
  - name: hugepages
    emptyDir:
      medium: HugePages-2Mi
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
      privileged: false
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
    - name: hugepages
      mountPath: /dev/hugepages
  restartPolicy: Never
