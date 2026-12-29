import json
import tempfile
import subprocess
import unittest
from pathlib import Path
from datetime import datetime, timezone
import yaml
from regwatch.publication_guard import bind, verify, verify_commit, GateError

ROOT=Path(__file__).resolve().parents[1]
class PublicationGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.receipt=self.root/'receipt.json'
        self.prev='2026-12-27T08:00:00Z'
        self.gen='2026-12-27T09:00:00Z'
        for p in ('state','site/api/v1','schemas'):
            (self.root/p).mkdir(parents=True)
        self.write('state/monitor.json',{'last_run_at':self.gen})
        for name in ('sources','items','events','health'):
            self.write(f'site/api/v1/{name}.json',{'generated_at':self.gen,'records':[]})
        self.write('schemas/test.json',{'type':'object'})
        self.now=datetime(2026,12,27,9,5,tzinfo=timezone.utc)
    def write(self,path,data):
        (self.root/path).write_text(json.dumps(data))
    def test_exact_generation_and_digest(self):
        bind(self.root,self.receipt,self.prev,now=self.now)
        self.assertEqual(verify(self.root,self.receipt),self.gen)
    def test_stale_prior_generation_rejected(self):
        with self.assertRaises(GateError): bind(self.root,self.receipt,self.gen,now=self.now)
    def test_mixed_generation_rejected(self):
        self.write('site/api/v1/events.json',{'generated_at':self.prev})
        with self.assertRaises(GateError): bind(self.root,self.receipt,self.prev,now=self.now)
    def test_future_generation_rejected(self):
        with self.assertRaises(GateError): bind(self.root,self.receipt,self.prev,now=datetime(2026,12,27,8,30,tzinfo=timezone.utc))
    def test_tampered_path_rejected(self):
        bind(self.root,self.receipt,self.prev,now=self.now)
        self.write('schemas/test.json',{'type':'array'})
        with self.assertRaises(GateError): verify(self.root,self.receipt)
    def test_extra_artifact_rejected(self):
        bind(self.root,self.receipt,self.prev,now=self.now)
        self.write('site/extra.json',{})
        with self.assertRaises(GateError): verify(self.root,self.receipt)
    def test_symlink_rejected(self):
        (self.root/'site/link').symlink_to(self.root/'schemas/test.json')
        with self.assertRaises(GateError): bind(self.root,self.receipt,self.prev,now=self.now)
    def test_commit_binding_rejects_uncommitted_bytes(self):
        def git(*args):
            subprocess.run(["git","-C",str(self.root),*args],check=True,capture_output=True)
        git("init"); git("add","state","site","schemas")
        git("-c","user.name=fixture","-c","user.email=fixture@example.invalid","commit","-m","fixture")
        bind(self.root,self.receipt,self.prev,now=self.now)
        self.assertEqual(verify_commit(self.root,self.receipt),self.gen)
        self.write('site/extra.json',{})
        bind(self.root,self.receipt,self.prev,now=self.now)
        with self.assertRaises(GateError): verify_commit(self.root,self.receipt)
    def test_job_health_requires_both_independent_outcomes(self):
        w=yaml.load((ROOT/'.github/workflows/monitor.yml').read_text(),Loader=yaml.BaseLoader)
        script=w['jobs']['health']['steps'][0]['run']
        for health,binding in [('success','failure'),('failure','success'),('success','skipped')]:
            result=subprocess.run(['bash','-c',script],env={'SOURCE_HEALTH_OUTCOME': health,'CANDIDATE_BINDING_OUTCOME': binding},capture_output=True)
            self.assertNotEqual(result.returncode,0)
    def test_no_public_failure_artifact_and_manual_read_only(self):
        w=yaml.load((ROOT/'.github/workflows/monitor.yml').read_text(),Loader=yaml.BaseLoader)
        j=w['jobs']; c=j['collect']; d=j['diagnostic']
        self.assertIn("github.event_name == 'schedule'",c['if'])
        self.assertIn("github.ref == 'refs/heads/main'",c['if'])
        self.assertEqual(d['permissions'],{'contents':'read'})
        self.assertIn("github.event_name == 'workflow_dispatch'",d['if'])
        self.assertEqual(d['steps'][0]['with']['persist-credentials'],'false')
        for step in d['steps']:
            self.assertNotIn('git push',step.get('run',''))
            self.assertNotIn('upload-artifact',step.get('uses',''))
        all_steps=[s for job in j.values() for s in job.get('steps',[])]
        self.assertFalse(any('actions/upload-artifact@' in s.get('uses','') for s in all_steps))
        self.assertIn("steps.candidate_bind.outcome == 'success'", next(s for s in c['steps'] if 'git push' in s.get('run',''))['if'])
