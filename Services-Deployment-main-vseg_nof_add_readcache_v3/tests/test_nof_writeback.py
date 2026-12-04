"""Validate W2 plumbing without running startup, SSH, kubectl or disk takeover."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = dict(NOF_WRITE_ACK_POLICY='backend_complete', NOF_DIRTY_MIB='0',
                NOF_MAX_PENDING_WRITES='1024', NOF_MAX_DIRTY_AGE_US='1000000')


class WritebackDeploymentTests(unittest.TestCase):
    def test_configuration_is_explicit_and_default_off(self):
        for role in ('rank', 'recall'):
            base = ROOT / 'services' / f'k8s-2-mooncake-deployment-{role}'
            spec = json.loads((base / 'service.json').read_text())
            source = (base / 'start.sh').read_text()
            template = (base / '04-store-daemonset.yaml').read_text()
            whitelist = re.search(r"envsubst\s*\\\s*'([^']+)'", source).group(1)
            for key, value in DEFAULTS.items():
                self.assertEqual(spec['variables'][key], value)
                self.assertIn('export ' + key + '=', source)
                self.assertIn('${' + key + '}', whitelist)
                self.assertIn(f'- name: {key}\n              value: "${{{key}}}"', template)
            validate = re.search(r'validate_readcache_parameters\(\) \{.*?\n\}', source, re.S).group()
            for changes, allowed in [({}, True), ({'NOF_DIRTY_MIB': '64'}, False),
                ({'NOF_WRITE_ACK_POLICY': 'volatile_early_ack_wait_read', 'NOF_DIRTY_MIB': '64'}, True),
                ({'NOF_WRITE_ACK_POLICY': 'volatile_early_ack_wait_read'}, False),
                ({'NOF_MAX_PENDING_WRITES': '0'}, False), ({'NOF_MAX_DIRTY_AGE_US': '0'}, False),
                ({'NOF_WRITE_ACK_POLICY': 'typo'}, False), ({'NOF_DIRTY_MIB': '08'}, False)]:
                env = dict(os.environ, NOF_READ_CACHE_MIB='512', NOF_READ_CACHE_MAX_IO_KIB='256',
                           NOF_READ_CACHE_ENABLED='1', NOF_READ_CACHE_POPULATE_ON_WRITE='0',
                           BDEV_MODE='nvme', **DEFAULTS)
                env.update(changes)
                result = subprocess.run(['bash', '-eu', '-c', 'die() { exit 1; };\n' +
                    validate + '\nvalidate_readcache_parameters'], env=env, capture_output=True)
                self.assertEqual(result.returncode == 0, allowed, (role, changes))

    def test_old_readcache_image_cannot_silently_ignore_w2(self):
        for role in ('rank', 'recall'):
            source = (ROOT / 'services' / f'k8s-2-mooncake-deployment-{role}' /
                      'scripts/k8s-run_mooncake_nof_target.sh').read_text()
            check = re.search(r'require_readcache_support\(\) \{.*?\n\}', source, re.S).group()
            with tempfile.TemporaryDirectory() as tmp:
                script = Path(tmp) / 'target_nvme_takeover.sh'
                for content, allowed in [
                    ('READ_CACHE_ENABLED=1\nbdev_readcache_create\n', False),
                    ('READ_CACHE_ENABLED=1\nbdev_readcache_create\nNOF_WRITE_ACK_POLICY\n--dirty-capacity-bytes\n', True)]:
                    script.write_text(content)
                    result = subprocess.run(['bash', '-eu', '-c', check + '\nrequire_readcache_support'],
                        env=dict(os.environ, SPDK=tmp, NOF_READ_CACHE_MIB='512',
                                 NOF_WRITE_ACK_POLICY='volatile_early_ack_wait_read'), capture_output=True)
                    self.assertEqual(result.returncode == 0, allowed)


if __name__ == '__main__':
    unittest.main()
