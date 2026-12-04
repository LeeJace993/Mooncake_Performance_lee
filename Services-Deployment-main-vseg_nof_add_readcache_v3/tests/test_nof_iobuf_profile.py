"""Profile, shell argument and resource propagation checks, without SSH or IO."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
import re

ROOT = Path(__file__).resolve().parents[1]
ROLES = ('rank', 'recall')


def scripts(role):
    return ROOT / 'services' / ('k8s-2-mooncake-deployment-' + role) / 'scripts'


class IobufProfileTests(unittest.TestCase):
    def cli(self, role, slot, stripe=1024, floor='auto'):
        return subprocess.run([sys.executable, str(scripts(role) / 'nof_iobuf_profile.py'),
                               '--slot', str(slot), '--stripe-kib', str(stripe),
                               '--node-floor-gib', str(floor)], capture_output=True, text=True)

    def test_all_sweep_sizes_compute_pod_and_parallel_node_budget(self):
        for role in ROLES:
            for slot, pod, node in [(131072, 2, 26), (262144, 2, 26), (524288, 2, 26),
                                    (1048576, 3, 29), (2097152, 4, 32),
                                    (4194304, 6, 38), (8388608, 10, 50)]:
                with self.subTest(role=role, slot=slot):
                    proc = self.cli(role, slot)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    result = json.loads(proc.stdout)
                    self.assertEqual(result['target_hugepages_gib'], pod)
                    self.assertEqual(result['node_hugepages_gib'], node)
                    self.assertGreaterEqual(pod * 2**30, result['pool_bytes'] + 2**30)
                    self.assertEqual(result['iobuf_spec'], f'16384,8192,1024,{slot}')

    def test_stripe_is_independent_of_slot_memory(self):
        for stripe in (128, 256, 512, 1024, 2048, 4096, 8192):
            result = json.loads(self.cli('rank', 1048576, stripe).stdout)
            self.assertEqual(result['stripe_kib'], stripe)
            self.assertEqual(result['target_hugepages_gib'], 3)

    def test_stale_node_floor_never_caps_automatic_budget(self):
        self.assertEqual(json.loads(self.cli('rank', 8388608, floor=26).stdout)['node_hugepages_gib'], 50)
        self.assertEqual(json.loads(self.cli('rank', 1048576, floor=44).stdout)['node_hugepages_gib'], 44)

    def test_invalid_configuration_fails_before_deployment(self):
        for slot, stripe, floor in [(0, 1024, 'auto'), (1000000, 1024, 'auto'),
                                    (16777216, 1024, 'auto'), (1048576, 768, 'auto'),
                                    (1048576, 1024, '-1')]:
            proc = self.cli('rank', slot, stripe, floor)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, '')

    def test_both_deployed_service_copies_are_identical(self):
        self.assertEqual((scripts('rank') / 'nof_iobuf_profile.py').read_bytes(),
                         (scripts('recall') / 'nof_iobuf_profile.py').read_bytes())

    def test_real_startup_exports_reach_the_pod_template(self):
        for role in ROLES:
            service = scripts(role).parent
            startup = (service / 'start.sh').read_text()
            block = re.search(r'profile_vars="\$\(python3.*?eval "\$profile_vars"', startup, re.S).group()
            substitutions = re.findall(r"envsubst\s*\\\s*\n\s*'([^']+)'", startup)
            store_vars = next(x for x in substitutions if 'STORE_DAEMONSET_NAME' in x)
            self.assertIn('${NOF_TARGET_HUGEPAGES_GIB}', store_vars)
            # VSegment exports one namespace per SSD; the RAID strip variable
            # was removed from the Store DaemonSet together with -R.
            self.assertNotIn('${NOF_RAID_STRIP_KIB}', store_vars)
            self.assertIn('cp "${SCRIPTS_DIR}/nof_iobuf_profile.py" "$CONFIGMAP_STAGE/"', startup)
            for slot, expected_pod in ((1048576, 3), (8388608, 10)):
                with self.subTest(role=role, slot=slot):
                    env = dict(os.environ, SCRIPTS_DIR=str(scripts(role)), NOF_IOBUF_LARGE_BUFSIZE=str(slot),
                               NOF_RAID_STRIP_KIB='1024', NOF_HUGEPAGES_2MI_GIB='26')
                    proc = subprocess.run(['bash', '-eu', '-c', 'die() { exit 1; };\n' + block +
                                           '\nprintf "%s %s" "$NOF_TARGET_HUGEPAGES_GIB" "$NOF_HUGEPAGES_2MI_GIB"'],
                                          env=env, capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    target_gib, node_gib = map(int, proc.stdout.split())
                    self.assertEqual(target_gib, expected_pod)
                    self.assertGreater(node_gib, 26)
                    template = (service / '04-store-daemonset.yaml').read_text()
                    rendered = template.replace('${NOF_TARGET_HUGEPAGES_GIB}', str(target_gib))
                    self.assertEqual(rendered.count(f'hugepages-2Mi: "{expected_pod}Gi"'), 2)


if __name__ == '__main__':
    unittest.main()
