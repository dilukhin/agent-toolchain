"""Exercise offline summaries through the toolchainctl entry point."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import setup_yc_owner_component as component
import setup_yc_owner_release as release
import toolchainctl


def report(role='boot', status='READY'):
    vm, disk, snap = 'private-vm', 'private-disk', 'private-snapshot'
    projection = {
        'schema': 'yc-snapshot-projection/v1', 'representation': 'compute-rest-json/v1',
        'vm': {'id': vm, 'folder_id': 'folder', 'selected_disk_role': role},
        'disk': {'id': disk, 'folder_id': 'folder', 'instance_ids': [vm], 'status': 'READY', 'size': '4096'},
        'snapshot': {'id': snap, 'folder_id': 'folder', 'source_disk_id': disk, 'status': status, 'disk_size': '4096'},
        'restore_verified': False, 'snapshot_ready': status == 'READY',
    }
    value = {'state': 'consumed', 'ok': True, 'logical_reads_completed': 3,
             'profile': 'yc-snapshot-read/v1', 'restore_verified': False, 'projection': projection,
             'request_id': '12345678-1234-1234-1234-123456789abc', 'operation_sha256': 'a' * 64}
    digest = hashlib.sha256(component.canonical(value)).hexdigest()
    return {
        'status': {'status': 'RESULTS_READY_PENDING_INDEPENDENT_REVIEW', 'installed_acceptance': False,
                   'automatic_retry': False, 'restore_verified': False},
        'native-exit': {'exit_code': 0, 'native_parent_returned': True},
        'approval-ready': {'request_id': value['request_id'], 'operation_sha256': value['operation_sha256'],
                           'approval_automated': False},
        'inputs-delivered': {'schema': 'yc59-input-delivery/v1', 'manual_approval_required': True, 'server_pid': 17},
        'owner-result': {'schema': 'yc-owner-result/v1', 'component_id': release.MANIFEST['artifact_id'],
                         'result': value, 'result_sha256': digest},
        'agent-result': {'schema': 'yc-owner-agent-result/v1', 'component_independently_confirmed': False,
                         'owner_sid': 'S-1-5-21-1-2-3-1001', 'owner_session_id': 2,
                         'server_pid': 17, 'result': deepcopy(value), 'result_sha256': digest},
    }


class SavedResultTests(unittest.TestCase):
    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(release, 'read') as reader, \
                patch.object(component.bootstrap_core, 'data_root') as data_root:
            rc = toolchainctl.main(['yc-owner', 'result', *args])
            reader.assert_not_called()
            data_root.assert_not_called()
        self.assertNotIn('private-', out.getvalue() + err.getvalue())
        return rc, out.getvalue(), err.getvalue()

    def test_external_acceptance(self):
        rc, text, _ = self.invoke('--r11b')
        self.assertEqual(rc, 0)
        self.assertIn('17 ноября 2026', text)
        self.assertIn('Текущее состояние облака неизвестно', text)

    def test_folder_and_zip(self):
        for role, label, status in [('boot', 'загрузочному', 'READY'), ('secondary', 'дополнительному', 'CREATING')]:
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                archive = folder / 'report.zip'
                with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
                    for name, record in report(role, status).items():
                        raw = json.dumps(record).encode('utf-8-sig')
                        (folder / (name + '.json')).write_bytes(raw)
                        bundle.writestr(name + '.json', raw)
                    bundle.writestr('unrelated.json', b'not json')
                before = {p.name: p.read_bytes() for p in folder.iterdir()}
                for path in (folder, archive):
                    rc, text, _ = self.invoke('--report', str(path))
                    self.assertEqual(rc, 0)
                    self.assertIn('Предварительный', text)
                    self.assertIn(label, text)
                    self.assertIn('Состояние снимка: ' + status, text)
                self.assertEqual(before, {p.name: p.read_bytes() for p in folder.iterdir()})

    def test_unconfirmed_report_does_not_fall_back_to_r11b(self):
        for defect in ('partial', 'mismatch', 'exit', 'request', 'rejected', 'duplicate', 'forged-acceptance'):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as tmp:
                records = report()
                if defect == 'partial':
                    del records['owner-result']
                elif defect == 'mismatch':
                    records['agent-result']['result']['projection']['snapshot_ready'] = False
                elif defect == 'exit':
                    records['native-exit']['exit_code'] = 1
                elif defect == 'request':
                    records['approval-ready']['operation_sha256'] = 'b' * 64
                elif defect == 'rejected':
                    records['status']['status'] = 'rejected'
                elif defect == 'forged-acceptance':
                    records['status']['installed_acceptance'] = True
                for name, record in records.items():
                    raw = json.dumps(record)
                    if defect == 'duplicate' and name == 'native-exit':
                        raw = '{"exit_code":1,' + raw[1:]
                    (Path(tmp) / (name + '.json')).write_text(raw, encoding='utf-8')
                rc, text, err = self.invoke('--report', tmp)
                self.assertEqual((rc, text), (2, ''))
                self.assertIn('YC59_REPORT_UNCONFIRMED', err)

    def test_archive_with_duplicate_or_oversized_member(self):
        for duplicate in (True, False):
            with self.subTest(duplicate=duplicate), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'report.zip'
                with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
                    for name, record in report().items():
                        raw = json.dumps(record)
                        if name == 'status' and not duplicate:
                            raw += ' ' * (128 * 1024)
                        archive.writestr(name + '.json', raw)
                    if duplicate:
                        with self.assertWarns(UserWarning):
                            archive.writestr('status.json', '{}')
                rc, text, err = self.invoke('--report', str(path))
                self.assertEqual((rc, text), (2, ''))
                self.assertIn('YC59_REPORT_UNCONFIRMED', err)
