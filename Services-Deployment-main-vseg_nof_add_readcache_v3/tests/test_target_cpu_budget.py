"""Run the real CPU selector and check its coupled iobuf/hugepage budget.

No target, kubectl, SSH, or host hugepage changes are executed.
"""
import json
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "services"


def service(role):
    return SERVICES / ("k8s-2-mooncake-deployment-" + role)


def hugepage_gib(path, target_gib=None):
    text = path.read_text()
    if target_gib is not None:
        text = text.replace('${NOF_TARGET_HUGEPAGES_GIB}', str(target_gib))
    return int(re.search(r'hugepages-2Mi:\s*"?(\d+)Gi', text)[1])


def calculated_profile(role, slot):
    proc = subprocess.run([sys.executable, str(service(role) / 'scripts/nof_iobuf_profile.py'),
                           '--slot', str(slot)], capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


class TargetBudgetTests(unittest.TestCase):
    def select(self, role, allowed, requested="auto", slot=0):
        path = service(role) / "scripts/nof_cpu_isolation.py"
        code = ("import importlib.util; s=importlib.util.spec_from_file_location('cpu', "
                + repr(str(path)) + "); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                + "print(m.reactors(m.layout(range(192)), " + repr(f'store-{role}-{slot}')
                + ", " + repr(set(allowed)) + ", " + repr(requested) + "))")
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    def test_both_eight_cpu_targets_select_six_reactors(self):
        for role, allowed, expected in [('rank', range(2,10), 0xfc),
                                        ('recall', range(10,18), 0xfc00)]:
            result = self.select(role, allowed)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(int(result.stdout.strip(), 16), expected)
            self.assertEqual(self.select(role, allowed, hex(expected)).returncode, 0)
        second = self.select('recall', range(18,26), slot=1)
        self.assertEqual(int(second.stdout.strip(), 16), 0xfc0000)

    def test_restricted_cpuset_is_respected(self):
        for role, allowed in [('rank', range(2,10)), ('recall', range(10,18))]:
            self.assertNotEqual(self.select(role, list(allowed)[:-1]).returncode, 0)
            self.assertNotEqual(self.select(role, allowed, '0xff').returncode, 0)
            self.assertNotEqual(self.select(role, range(16,24)).returncode, 0)

    def test_iobuf_covers_six_reactor_reservations_and_fits_pod_hugepages(self):
        for role in ("rank", "recall"):
            for slot in (131072, 262144, 524288, 1048576, 2097152, 4194304, 8388608):
                with self.subTest(role=role, slot=slot):
                    script = (service(role) / "scripts/k8s-run_mooncake_nof_target.sh").read_text()
                    # Evaluate the real profile block, without running target,
                    # sysfs, disk selection, kubectl or SSH.
                    profile = script.split('# v4 iobuf profile:', 1)[1].split('\n# Shared host lock', 1)[0]
                    profile = profile.split('\n', 1)[1]
                    env = dict(os.environ, NOF_IOBUF_LARGE_BUFSIZE=str(slot),
                               SCRIPTS_DIR=str(service(role) / 'scripts'),
                               SPDK_URMA_CAPSULE_TRANSPORT='tcp', LOCAL_TARGET_IP='192.0.2.1',
                               URMA_DEVICE='udmac0d1e3', TARGET_CPU_MASK='0xfc')
                    result = subprocess.run(['bash', '-eu', '-c', profile + '\nprintf "%s\\0" "${args[@]}"'],
                                            env=env, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr.decode())
                    args = result.stdout.decode().rstrip('\0').split('\0')
                    small_n, small_bytes, large_n, large_bytes = map(int, args[args.index('-I')+1].split(','))
                    self.assertEqual((small_n, small_bytes, large_n, large_bytes), (16384,8192,1024,slot))
                    self.assertEqual(args[args.index('-O')+1], '8388608')
                    cache = int(args[args.index('-C')+1])
                    self.assertGreater(small_n, 6 * 1280)
                    self.assertGreater(large_n, 6 * (32 + cache))
                    required = small_n * small_bytes + large_n * large_bytes + 2**30
                    self.assertLessEqual(required, hugepage_gib(service(role) / "04-store-daemonset.yaml", calculated_profile(role, slot)["target_hugepages_gib"]) * 2**30)
                    yaml = (service(role) / "04-store-daemonset.yaml").read_text()
                    self.assertEqual(re.findall(r'cpu: "(\d+)"', yaml), ["8", "8"])

    def test_node_preparation_covers_parallel_clients_targets_and_masters(self):
        # The ReadCache copy renames the MP sibling; resolve whichever tree is
        # present instead of assuming the v4 directory name.
        mp = next((p for p in (ROOT.parent / "mp-yh_vseg_nof_add_readcache_v2",
                              ROOT.parent / "mp-yh_bare_nof_add_readcache_v2",
                              ROOT.parent / "mp-yh_bare_nof_v4")
                   if (p / "configs/kvtest/nof/rank_official.json").is_file()),
                  ROOT.parent / "mp-yh_vseg_nof_add_readcache_v2")
        client_pages = hugepage_gib(mp / "configs/_k8s/templates/benchmark-nof-deployment.yaml.tpl")
        for slot in (262144, 1048576, 8388608):
            budget = 0
            for role in ("rank", "recall"):
                cfg = json.loads((mp / f"configs/kvtest/nof/{role}_official.json").read_text())
                svc = json.loads((service(role) / "service.json").read_text())
                pod = calculated_profile(role, slot)["target_hugepages_gib"]
                budget += int(svc["variables"]["STORE_PER_NODE"]) * hugepage_gib(service(role) / "04-store-daemonset.yaml", pod)
                budget += cfg["client"]["count_per_node"] * client_pages
                budget += hugepage_gib(service(role) / "02-master.yaml")
            for role in ("rank", "recall"):
                with self.subTest(role=role, slot=slot, required_gib=budget):
                    self.assertGreaterEqual(calculated_profile(role, slot)["node_hugepages_gib"], budget + 2)



if __name__ == "__main__":
    unittest.main()
