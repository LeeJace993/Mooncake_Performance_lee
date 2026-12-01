"""Live-claim forecast and controller handoff, using only fake Kubernetes/SSH."""
import importlib.util
import json
from pathlib import Path
import shlex
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / 'services/k8s-2-mooncake-deployment-rank/scripts/prepare_nof_hugepages.py'
spec = importlib.util.spec_from_file_location('node_budget', PATH)
hp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hp)


def pod(app, gib, namespace='mooncake-nof-recall', phase='Running', node='worker05'):
    return {'metadata': {'namespace': namespace, 'name': app, 'labels': {'app': app}},
            'status': {'phase': phase}, 'spec': {'nodeName': node, 'containers': [
                {'resources': {'requests': {'hugepages-2Mi': str(gib) + 'Gi'}}}]}}


def args():
    return SimpleNamespace(gib=29, target_namespace='mooncake-nof-rank', target_count=1,
                           target_gib=3, vfio=False, timeout=2)


class LiveBudgetTests(unittest.TestCase):
    def test_default_forecast_and_mixed_larger_peer(self):
        self.assertEqual(hp.projected_node_gib([], 'worker05', args()), 29)
        # Two peer target Pods use an 8MiB slot profile: 10Gi each.
        peers = [pod('mooncake-store', 10), pod('mooncake-store', 10)]
        self.assertEqual(hp.projected_node_gib(peers, 'worker05', args()), 43)

    def test_existing_clients_are_not_double_counted(self):
        current = [pod('mooncake-benchmark', 2, 'mooncake-bench') for _ in range(8)]
        current += [pod('mooncake-master', 1) for _ in range(2)]
        current += [pod('mooncake-store', 3, 'mooncake-nof-rank')]
        current += [pod('mooncake-store', 3) for _ in range(2)]
        self.assertEqual(hp.projected_node_gib(current, 'worker05', args()), 29)
        current += [pod('mooncake-benchmark', 2, 'mooncake-bench') for _ in range(2)]
        self.assertEqual(hp.projected_node_gib(current, 'worker05', args()), 33)

    def test_other_workloads_and_init_claims_are_reserved(self):
        extra = pod('unrelated', 2, 'other')
        extra['spec']['initContainers'] = [{'resources': {'requests': {'hugepages-2Mi': '2Gi'}}}]
        self.assertEqual(hp.projected_node_gib([extra], 'worker05', args()), 33)
        self.assertEqual(hp.projected_node_gib([pod('unrelated', 100, phase='Succeeded'),
                                              pod('unrelated', 100, node='worker06')],
                                             'worker05', args()), 29)

    def test_controller_sends_computed_gib_to_both_remote_passes(self):
        calls = []
        peers = [pod('mooncake-store', 10), pod('mooncake-store', 10)]
        node = {'metadata': {'name': 'worker05'}, 'status': {
            'capacity': {'unifiedbus.com/ub_net_device': '1'},
            'allocatable': {'hugepages-2Mi': '43Gi'},
            'conditions': [{'type': 'Ready', 'status': 'True'}],
            'addresses': [{'type': 'InternalIP', 'address': '192.0.2.5'}]}}
        def command(argv, **kwargs):
            calls.append(argv)
            if argv[0] == 'ssh':
                remote = shlex.split(argv[-1])
                self.assertEqual(remote[remote.index('--gib') + 1], '43')
                return json.dumps({'pages': 43 * 512, 'remount': False, 'pools': [], 'restarted_kubelet': False})
            if argv[:3] == ['kubectl', 'get', 'nodes']:
                return json.dumps({'items': [node]})
            if argv[:3] == ['kubectl', 'get', 'pods']:
                return json.dumps({'items': peers})
            if argv[:3] == ['kubectl', 'get', 'node']:
                return json.dumps(node)
            raise AssertionError(argv)
        with patch.object(hp, 'run', side_effect=command):
            hp.prepare_cluster(args())
        self.assertEqual(sum(c[0] == 'ssh' for c in calls), 2)


if __name__ == '__main__':
    unittest.main()
