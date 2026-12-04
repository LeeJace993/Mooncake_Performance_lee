"""Run the real injected remount function with fake mount and writability checks."""
import ast
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PATCHER = ROOT / "services/k8s-2-mooncake-deployment-rank/scripts/k8s-patch_target_nvme_takeover.sh"


class PCISysfsTests(unittest.TestCase):
    def run_prepare(self, ready=False, denied=False, still_ro=False, options=None):
        # Extract the actual Bash function inserted by the production patcher.
        python = PATCHER.read_text().split('python3 - "$1" "$2" <<\'PY\'\n', 1)[1].rsplit('\nPY\n', 1)[0]
        tree = ast.parse(python)
        code = next(ast.literal_eval(n.value) for n in ast.walk(tree)
                    if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name)
                    and t.id == "pci_prepare" for t in n.targets))
        functions = code.split('\nnof_prepare_pci_sysfs || abort', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            mounts = work / "mounts"
            mounts.write_text(options if options is not None else
                              'sysfs /sys sysfs ro,nosuid,nodev,noexec,relatime 0 0\n')
            writable, calls = work / "writable", work / "calls"
            if ready:
                writable.touch()
            mount = work / "mount"
            mount.write_text('''#!/bin/sh
printf '%s\n' "$@" >> "$TEST_MOUNT_CALLS"
[ "$TEST_MOUNT_DENIED" = 0 ] || exit 42
[ "$TEST_STILL_RO" = 0 ] || exit 0
# Reproduce the field result: bind-remount succeeds but cannot clear
# superblock read-only; an ordinary remount makes PCI controls writable.
case ",$2," in *,bind,*) exit 0 ;; esac
touch "$TEST_WRITABLE"
''')
            mount.chmod(0o700)
            program = functions.replace("/proc/mounts", str(mounts)) + '''
info() { :; }
# Model the kernel's writability result, without changing any real mount.
nof_pci_controls_writable() { [ -f "$TEST_WRITABLE" ]; }
nof_prepare_pci_sysfs
'''
            env = dict(os.environ, PATH=str(work) + os.pathsep + os.environ["PATH"],
                       TEST_WRITABLE=str(writable), TEST_MOUNT_CALLS=str(calls),
                       TEST_MOUNT_DENIED=str(int(denied)), TEST_STILL_RO=str(int(still_ro)))
            result = subprocess.run(["bash", "-uc", program], env=env,
                                    text=True, capture_output=True)
            return result, calls.read_text().splitlines() if calls.exists() else []

    def test_superblock_readonly_is_cleared_and_other_flags_preserved(self):
        result, calls = self.run_prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[0], "-o")
        self.assertEqual(calls[2:], ["/sys"])
        self.assertEqual(set(calls[1].split(",")),
                         {"remount", "rw", "nosuid", "nodev", "noexec", "relatime"})
        self.assertNotIn("host-sys", " ".join(calls))

    def test_already_writable_sysfs_is_not_remounted(self):
        result, calls = self.run_prepare(ready=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])

    def test_mount_denial_is_not_ignored(self):
        result, calls = self.run_prepare(denied=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 3)

    def test_success_exit_but_still_readonly_is_rejected(self):
        result, _ = self.run_prepare(still_ro=True)
        self.assertNotEqual(result.returncode, 0)

    def test_unknown_root_mount_fails_without_attempting_mount(self):
        result, calls = self.run_prepare(options='tmpfs /other tmpfs rw 0 0\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
