import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import battery_manager as bm


class FakeDevice:
    serial = 'test-device'

    def __init__(self, fail=None, locked=False):
        self.fail = fail
        self.locked = locked
        self.writes = []

    def read(self, package, user):
        if self.locked:
            raise bm.DeviceLockedError('screen locked')
        if package == self.fail:
            raise RuntimeError('unsupported app screen')
        return {'tier':1, 'name':'Example app', 'options':{}}

    def set(self, package, user, tier, before=None):
        self.writes.append((package,user,tier))


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root_patch = patch.object(bm, 'ROOT', Path(self.temp.name))
        self.root_patch.start()
        self.rows = [dict(name='Example A',package='org.example.a',user=0,tier=2),
                     dict(name='Example B',package='org.example.b',user=0,tier=2)]

    def tearDown(self):
        self.root_patch.stop()
        self.temp.cleanup()

    def test_failure_continues_and_resume_excludes_success(self):
        device = FakeDevice(fail='org.example.a')
        results = []
        log = bm.apply_rows(device,self.rows,report=lambda _:None,on_result=results.append)
        summary = json.loads(log.with_suffix('.summary.json').read_text(encoding='utf-8'))
        self.assertEqual((summary['verified'],summary['failed']), (1,1))
        self.assertEqual(device.writes,[('org.example.b',0,2)])
        self.assertEqual([r['status'] for r in results], ['failed','verified'])
        request = Path(bm.ROOT)/'data/logs/last-request.json'
        self.assertEqual([r['package'] for r in bm.remaining_request(request,device.serial)],['org.example.a'])
        with self.assertRaises(RuntimeError):
            bm.remaining_request(request,'another-device')

    def test_lock_pauses_without_failing_all_apps(self):
        device = FakeDevice(locked=True)
        log = bm.apply_rows(device,self.rows,report=lambda _:None)
        summary = json.loads(log.with_suffix('.summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['failed'],0)
        self.assertEqual(len(summary['pending']),2)
        self.assertFalse(device.writes)

    def test_audit_is_read_only_and_resolves_names(self):
        device = FakeDevice()
        log = bm.audit_rows(device,self.rows,report=lambda _:None)
        records = [json.loads(x) for x in log.read_text(encoding='utf-8').splitlines()]
        reads = [r for r in records if r['status']=='read']
        self.assertEqual(len(reads),2)
        self.assertTrue(all(r['name']=='Example app' for r in reads))
        self.assertFalse(device.writes)
        self.assertEqual(len(bm.load_observations(device.serial)),2)

    def test_catalog_contains_no_preselected_private_plan(self):
        device = object.__new__(bm.BatteryDevice)
        device.uid_cache = {}
        device.run = lambda *args:'package:org.example.beta uid:10001\npackage:org.example.alpha uid:10002\n'
        rows = device.list_apps()
        self.assertEqual([r['package'] for r in rows],['org.example.alpha','org.example.beta'])
        self.assertTrue(all(r['tier']==1 for r in rows))

    def test_numeric_sort_and_unknown_status(self):
        rows = [dict(name='A',package='org.example.a',user=0,tier=2),
                dict(name='B',package='org.example.b',user=0,tier=0)]
        obs = {('org.example.a',0):{'tier':2,'result':'已读取'}}
        self.assertEqual(sorted(rows,key=lambda r:bm.row_sort_key(r,obs,'tier'))[0]['name'],'B')
        self.assertEqual(sorted(rows,key=lambda r:bm.row_sort_key(r,obs,'actual'))[0]['name'],'B')

    def test_restore_ignores_started_records_without_original(self):
        log = Path(self.temp.name)/'changes.jsonl'
        records = [dict(serial='test-device',package='org.example.a',user=0,status='started'),
                   dict(serial='test-device',package='org.example.b',user=0,status='before',before=1,name='B')]
        log.write_text('\n'.join(json.dumps(r) for r in records),encoding='utf-8')
        restored = bm.restore_rows(log,'test-device')
        self.assertEqual(len(restored),1)
        self.assertEqual(restored[0]['tier'],1)

    def test_blue_tick_detection_uses_supported_pixel_access(self):
        from PIL import Image
        self.assertEqual(bm.blue_tick_score(Image.new('RGB',(5,5),'white')),0)
        self.assertEqual(bm.blue_tick_score(Image.new('RGB',(5,5),(66,133,255))),25)
        self.assertEqual(bm.blue_tick_score(Image.new('RGB',(5,5),(200,40,40))),0)


if __name__=='__main__':
    unittest.main()
