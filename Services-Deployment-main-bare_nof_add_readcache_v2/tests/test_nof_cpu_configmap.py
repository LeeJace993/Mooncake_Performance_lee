"""Replay the real Service ConfigMap staging; never contact a cluster."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CpuConfigMapTests(unittest.TestCase):
    def test_missing_helper_is_rejected_during_local_validation(self):
        for role in ("rank", "recall"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp:
                service = ROOT / "services" / ("k8s-2-mooncake-deployment-" + role)
                source = (service / "start.sh").read_text()
                required = re.search(r"^REQUIRED_SCRIPTS=\([\s\S]*?^\)", source, re.M).group()
                scripts = Path(tmp) / "scripts"
                scripts.mkdir()
                for item in (service / "scripts").iterdir():
                    if item.is_file() and item.name != "nof_cpu_isolation.py":
                        (scripts / item.name).symlink_to(item)
                begin = source.index('INFO "检查 Mooncake 启动脚本..."')
                end = source.index('case "$urma_dev" in', begin)
                harness = 'set -euo pipefail\nINFO() { :; }\ndie() { echo "$*" >&2; exit 1; }\n'
                result = subprocess.run(
                    ["bash", "-c", harness + required + "\n" + source[begin:end]],
                    env=dict(os.environ, SCRIPTS_DIR=str(scripts)),
                    text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("缺少 v2 CPU 绑核脚本 nof_cpu_isolation.py", result.stderr)

    def test_target_cpu_helper_is_packaged_and_runnable(self):
        for role in ("rank", "recall"):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp:
                service = ROOT / "services" / ("k8s-2-mooncake-deployment-" + role)
                source = (service / "start.sh").read_text()
                required = re.search(r"^REQUIRED_SCRIPTS=\([\s\S]*?^\)", source, re.M).group()
                begin = source.index('INFO "更新 Mooncake 启动脚本 ConfigMap..."')
                end = source.index("# 5. Apply etcd and Master sequentially", begin)
                mount = Path(tmp) / "mounted-scripts"
                mount.mkdir()
                # Execute the production staging block. Fake kubectl captures
                # precisely what --from-file packages and consumes apply stdin.
                harness = r'''set -euo pipefail
INFO() { :; }
die() { echo "$*" >&2; exit 1; }
kubectl() {
    case "$1" in
        create)
            [[ "$2" == configmap ]] || return 90
            local arg
            for arg in "$@"; do
                case "$arg" in
                    --from-file=*) cp -a "${arg#--from-file=}/." "$TEST_MOUNT/" ;;
                esac
            done
            echo 'kind: ConfigMap'
            ;;
        apply) cat >/dev/null ;;
        get) [[ "$2" == configmap ]] ;;
        *) echo "unexpected kubectl call" >&2; return 91 ;;
    esac
}
'''
                env = dict(os.environ, SCRIPTS_DIR=str(service / "scripts"),
                           TEST_MOUNT=str(mount), TMPDIR=tmp,
                           MOONCAKE_SCRIPT_CONFIGMAP="test-startup-scripts",
                           MOONCAKE_NAMESPACE="test-only")
                staged = subprocess.run(["bash", "-c", harness + required + "\n" + source[begin:end]],
                                        env=env, text=True, capture_output=True)
                self.assertEqual(staged.returncode, 0, staged.stderr)
                helper = mount / "nof_cpu_isolation.py"
                result = subprocess.run([sys.executable, str(helper), "--help"],
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(helper.read_bytes(),
                                 (service / "scripts/nof_cpu_isolation.py").read_bytes())


if __name__ == "__main__":
    unittest.main()
