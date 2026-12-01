"""No network: replay node topology, actual Pod placement and launch affinity."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import benchmark as bm
from scripts import nof_cpu_isolation as cpu


class CpuLayoutTests(unittest.TestCase):
    def test_counts_nonoverlap_and_smt_whole_core_placement(self):
        for topology in [None, {c: {c % 96, c % 96 + 96} for c in range(192)}]:
            plan = cpu.layout(range(192), topology)
            seen = set(plan['reserved_cpus'])
            for group, cpus in plan['groups'].items():
                self.assertEqual(len(cpus), 8 if group.startswith('store-') else 16)
                self.assertFalse(seen & set(cpus), group)
                seen.update(cpus)
                if topology:
                    for c in cpus:
                        self.assertTrue(topology[c] <= set(cpus))
            self.assertEqual(len(seen) - len(plan['reserved_cpus']), 152)
            masks = [int(cpu.reactors(plan, g, range(192)), 16)
                     for g in plan['groups'] if g.startswith('store-')]
            for i, mask in enumerate(masks):
                self.assertEqual(mask.bit_count(), 6)
                for other in masks[i+1:]:
                    self.assertFalse(mask & other)

    def test_sparse_topology_insufficient_cpus_and_restricted_pod(self):
        plan = cpu.layout(range(32, 224))
        self.assertEqual(plan['groups']['store-rank-0'], list(range(32, 40)))
        with self.assertRaises(ValueError):
            cpu.layout(range(128))
        with self.assertRaises(ValueError):
            cpu.select(plan, 'store-rank-0', range(33, 224))
        with self.assertRaises(ValueError):
            cpu.reactors(plan, 'store-rank-0', range(32,224), '0xfc')

    def test_slots_follow_actual_host_not_shuffled_plan_index(self):
        clients = [{'node': 'z', 'local': 0}, {'node': 'a', 'local': 0},
                   {'node': 'm', 'local': 1}, {'node': 'b', 'local': 1}]
        plan = {'split_pod': True, 'clients': clients,
                'writers': [dict(x) for x in clients], 'readers': [dict(x) for x in clients]}
        cluster = {'_controller': {}, 'nodes': {x['node']: {} for x in clients},
            'k8s': {'namespace': 'bench', 'cpu_isolation': 'disjoint-v2'}}
        pods = [{'metadata': {'name': name}, 'spec': {'nodeName': host}}
                for name, host in [('z','n1'), ('a','n1'), ('m','n2'), ('b','n2')]]
        with patch.object(bm, 'controller_run', return_value=(json.dumps({'items': pods}),0)), \
             patch.object(bm, 'k8s_settings', return_value=cluster['k8s']):
            bm.assign_disjoint_client_cpus(cluster, plan, 'rank')
        self.assertEqual([x['_cpu_group'] for x in clients],
                         ['client-rank-1','client-rank-0','client-rank-1','client-rank-0'])
        for c,w,r in zip(clients,plan['writers'],plan['readers']):
            self.assertEqual(c['_cpu_group'],w['_cpu_group'])
            self.assertEqual(c['_cpu_group'],r['_cpu_group'])
        pods[2]['spec']['nodeName'] = 'n1'
        with patch.object(bm, 'controller_run', return_value=(json.dumps({'items': pods}),0)), \
             patch.object(bm, 'k8s_settings', return_value=cluster['k8s']):
            with self.assertRaises(RuntimeError):
                bm.assign_disjoint_client_cpus(cluster, plan, 'rank')

    def test_real_exec_binds_before_child_threads_start(self):
        allowed = sorted(os.sched_getaffinity(0))
        if len(allowed) < 16:
            self.skipTest('local test needs 16 available logical CPUs')
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'state.json'
            probe = Path(directory) / 'probe.py'
            chosen = allowed[:16]
            probe.write_text('import os,json,threading\n'
                'seen=[]\n'
                't=threading.Thread(target=lambda:seen.append(sorted(os.sched_getaffinity(0))))\n'
                't.start();t.join()\n'
                'print(json.dumps([sorted(os.sched_getaffinity(0)),seen[0]]))\n')
            launcher = ("import sys;sys.path.insert(0," + repr(str(ROOT/'scripts')) + ");"
                "import nof_cpu_isolation as m;"
                "m.node_layout=lambda:{'schema':2,'groups':{'client-rank-0':" + repr(chosen) + "},"
                "'reserved_cpus':[],'layout_id':'local'};"
                "sys.argv=['cpu','exec','--group','client-rank-0','--state'," + repr(str(state)) + ","
                "'--',sys.executable," + repr(str(probe)) + "];m.main()")
            proc = subprocess.run([sys.executable,'-c',launcher],text=True,capture_output=True)
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertEqual(json.loads(proc.stdout),[chosen,chosen])
            self.assertEqual(json.loads(state.read_text())['cpus'],chosen)

    def test_audit_catches_worker_affinity_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            for pid,parent,tid in [(10,1,11),(20,10,21)]:
                p=proc/str(pid);(p/'task'/str(tid)).mkdir(parents=True)
                # stat fields after comm: state, ppid, ... starttime at index 19.
                values=['S',str(parent)]+['0']*17+['123']
                (p/'stat').write_text(str(pid)+' (worker) '+' '.join(values))
            state={'group':'client-rank-0','layout_id':'x','cpus':[2,3],
                   'roots':[{'pid':10,'start_time':'123'}]}
            good=cpu.audit(state,proc,lambda tid:{2,3})
            self.assertTrue(good['valid']);self.assertEqual(good['threads'],2)
            bad=cpu.audit(state,proc,lambda tid:{2,3} if tid==11 else {4})
            self.assertFalse(bad['valid']);self.assertEqual(bad['violations'][0]['tid'],21)

    def test_audit_includes_daemonized_spdk_target(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            for pid in [10, 20]:
                p = proc / str(pid)
                (p/'task'/str(pid)).mkdir(parents=True)
                # Both launcher and daemon have PID 1 as parent.
                (p/'stat').write_text(str(pid)+' (daemon) '+' '.join(
                    ['S','1']+['0']*17+['123']))
            state = {'group':'store-rank-0','layout_id':'x','cpus':list(range(2,10)),
                     'roots':[{'pid':10,'start_time':'123'}, {'pid':20,'start_time':'123'}]}
            result = cpu.audit(state,proc,lambda tid:{2} if tid==10 else {99})
            self.assertEqual(result['live_roots'],2)
            self.assertFalse(result['valid'])
            self.assertEqual(result['violations'][0]['pid'],20)

    def test_preflight_rejects_overlap_wrong_layout_and_missing_store(self):
        plan = cpu.layout(range(192))
        cluster = {'_controller':{}, 'nodes':{'client':{'_physical_node':'n1'}},
                   'k8s':{'cpu_isolation':'disjoint-v2','namespace':'bench',
                          'pod_workspace':'/tmp/mp'}}
        entries = [{'node':'client','_cpu_group':'client-rank-0'}]
        def evidence(group):
            return {'schema':2,'valid':True,'layout_id':plan['layout_id'],'group':group,
                    'cpus':list(plan['groups'][group]),'live_roots':2,'threads':10}
        for case in ['valid','overlap','layout','missing','invalid_json','wrong_group','dead_target']:
            records = {'client':evidence('client-rank-0'),
                       'rank':evidence('store-rank-0'),
                       'recall0':evidence('store-recall-0'),
                       'recall1':evidence('store-recall-1')}
            if case=='overlap':
                records['rank']['cpus'][0] = records['client']['cpus'][0]
            elif case=='layout':
                records['rank']['layout_id'] = 'different'
            elif case=='wrong_group':
                records['client']['group'] = 'client-rank-1'
            elif case=='dead_target':
                records['rank']['live_roots'] = 1
            def run(controller, args, check=False):
                namespace=args[1]
                if args[2]=='exec':
                    return json.dumps(records[args[3]]),0
                if case=='invalid_json' and namespace.endswith('recall'):
                    return 'not JSON',0
                names=['rank'] if namespace.endswith('rank') else ['recall0','recall1']
                if case=='missing' and namespace.endswith('recall'):
                    names=[]
                return json.dumps({'items':[{'metadata':{'name':name,'labels':{
                    'mooncake.openai.com/store-slot':str(i)}},'spec':{'nodeName':'n1'}}
                    for i,name in enumerate(names)]}),0
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory, \
                 patch.object(bm,'controller_run',side_effect=run), \
                 patch.object(bm,'k8s_settings',return_value=cluster['k8s']):
                if case=='valid':
                    bm.audit_disjoint_cpus(cluster,entries,directory)
                else:
                    with self.assertRaisesRegex(RuntimeError,'preflight failed'):
                        bm.audit_disjoint_cpus(cluster,entries,directory)
                report=json.loads((Path(directory)/'cpu_affinity_v2.json').read_text())
                self.assertEqual(bool(report['errors']),case!='valid')

    def test_service_and_mp_helpers_and_resource_budgets_match(self):
        service = ROOT.parent / 'Services-Deployment-main-bare_nof_add_readcache_v2'
        for role in ['rank','recall']:
            base = service/'services'/('k8s-2-mooncake-deployment-'+role)
            self.assertEqual((base/'scripts/nof_cpu_isolation.py').read_bytes(),
                             (ROOT/'scripts/nof_cpu_isolation.py').read_bytes())
            self.assertEqual((base/'04-store-daemonset.yaml').read_bytes(),
                (ROOT.parent/'Services-Deployment-main-bare_nof_add_readcache_v1'/'services'/base.name/'04-store-daemonset.yaml').read_bytes())
            previous = ROOT.parent/'Services-Deployment-main-bare_nof_add_readcache_v1'/'services'/base.name/'service.json'
            self.assertEqual(json.loads((base/'service.json').read_text())['variables'],
                             json.loads(previous.read_text())['variables'])
        for p in (ROOT/'configs/_k8s').glob('cluster.*-nof-*.json'):
            current = json.loads(p.read_text())
            previous = json.loads((ROOT.parent/'mp-yh_bare_nof_add_readcache_v1'/p.relative_to(ROOT)).read_text())
            self.assertEqual(current['k8s'].pop('cpu_isolation'),'disjoint-v2')
            current['k8s']['controller_workspace'] = previous['k8s']['controller_workspace']
            self.assertEqual(current,previous)
        for p in (ROOT/'configs/kvtest').rglob('*.json'):
            original = ROOT.parent/'mp-yh_bare_nof_add_readcache_v1'/p.relative_to(ROOT)
            self.assertEqual(p.read_bytes(),original.read_bytes(),str(p))
        for p in (ROOT/'configs/_k8s/templates').glob('*nof*'):
            self.assertEqual(p.read_bytes(),(ROOT.parent/'mp-yh_bare_nof_add_readcache_v1'/p.relative_to(ROOT)).read_bytes())


if __name__ == '__main__':
    unittest.main()
