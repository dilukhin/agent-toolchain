"""Stage the pinned assisted operator and describe saved results offline."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import zipfile

import setup_yc_owner_component as library

MANIFEST_SHA256 = '341333d213584410d67a44820e71b3b2e222fa3a4fb41ede02682f7c88ebb186'
SOURCE = Path(__file__).resolve().parent / 'native' / 'yc59_assisted'
MARKER = b'agent-toolchain:yc59-assisted-staging:v1\n'
DOMAIN = b'agent-toolchain.yc59-assisted/v1\n'
MAX_FILE = 131072

# Published external acceptance record, independent of any caller-supplied report.
R11B_RESULT = (
    "YC59 R11b — результат проверки, принятой 17 ноября 2026 г. "
    "Выбранный снимок относился к загрузочному диску выбранной ВМ и имел состояние READY. "
    "Восстановление не проверялось. Текущее состояние облака неизвестно."
)


def _read(path):
    library._ordinary(path)
    library.require(0 < path.stat().st_size <= MAX_FILE, 'YC59_OPERATOR_FILE_SIZE')
    with path.open('rb') as stream:
        value = stream.read(MAX_FILE + 1)
    library.require(0 < len(value) <= MAX_FILE, 'YC59_OPERATOR_FILE_SIZE')
    return value


def _report_fields(pairs):
    fields = {}
    for key, value in pairs:
        library.require(key not in fields, 'YC59_REPORT_DUPLICATE_KEY')
        fields[key] = value
    return fields


def _invalid_constant(value):
    raise ValueError("non-finite number in report")


def report_summary(path):
    """Interpret one saved report. Local consistency is never independent acceptance."""
    path = Path(path).absolute()
    library.require('..' not in path.parts and not path.drive.startswith('\\\\'),
                    'YC59_REPORT_LOCAL_PATH_REQUIRED')
    library._ancestors(path.parent)
    names = ('status', 'native-exit', 'owner-result', 'agent-result', 'approval-ready', 'inputs-delivered')
    cancellation = 'trusted-no-consume.json'
    if path.is_dir():
        library._ordinary(path, directory=True)
        try:
            (path / cancellation).lstat()
        except FileNotFoundError:
            pass
        else:
            raise library.ComponentConflict('YC59_REPORT_CANCELLATION_PRESENT')
        files = {name: _read(path / (name + '.json')) for name in names}
    else:
        library._ordinary(path)
        library.require(path.suffix.lower() == '.zip' and path.stat().st_size <= 4 * 1024 * 1024,
                        'YC59_REPORT_ARCHIVE_INVALID')
        try:
            with zipfile.ZipFile(path) as archive:
                members = archive.namelist()
                library.require(len(members) <= 128 and len(set(members)) == len(members),
                                'YC59_REPORT_ARCHIVE_INVALID')
                library.require(cancellation not in members, 'YC59_REPORT_CANCELLATION_PRESENT')
                files = {}
                for name in names:
                    info = archive.getinfo(name + '.json')
                    library.require(info.file_size <= MAX_FILE and not (info.flag_bits & 1)
                                    and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                                    'YC59_REPORT_ARCHIVE_INVALID')
                    with archive.open(info) as stream:
                        files[name] = stream.read(MAX_FILE + 1)
                    library.require(len(files[name]) == info.file_size, 'YC59_REPORT_ARCHIVE_INVALID')
        except zipfile.BadZipFile as error:
            raise ValueError('YC59_REPORT_ARCHIVE_INVALID') from error
    records = {name: json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_report_fields,
                                parse_constant=_invalid_constant) for name, raw in files.items()}
    return _saved_result(records)


def _saved_result(records):
    import setup_yc_owner_release as release

    status = records['status']
    exit_record = records['native-exit']
    library.require(status['status'] == 'RESULTS_READY_PENDING_INDEPENDENT_REVIEW'
                    and status['installed_acceptance'] is False and status['automatic_retry'] is False
                    and status['restore_verified'] is False and exit_record['native_parent_returned'] is True
                    and type(exit_record['exit_code']) is int and exit_record['exit_code'] == 0,
                    'YC59_REPORT_INCOMPLETE')
    owner = records['owner-result']
    agent = records['agent-result']
    request = records['approval-ready']
    delivery = records['inputs-delivered']
    library.require(set(owner) == {'schema', 'component_id', 'result', 'result_sha256'}
                    and set(agent) == {'schema', 'result', 'result_sha256', 'owner_sid', 'owner_session_id',
                                       'server_pid', 'component_independently_confirmed'}
                    and re.fullmatch(r'S-1-[0-9]+(?:-[0-9]+)+', agent['owner_sid'])
                    and type(agent['owner_session_id']) is int and agent['owner_session_id'] > 0,
                    'YC59_REPORT_RECEIPT_INCOMPLETE')
    value = owner['result']
    raw = library.canonical(value)
    digest = hashlib.sha256(raw).hexdigest()
    library.require(owner['schema'] == 'yc-owner-result/v1' and owner['component_id'] == release.MANIFEST['artifact_id']
                    and agent['schema'] == 'yc-owner-agent-result/v1' and agent['component_independently_confirmed'] is False
                    and raw == library.canonical(agent['result']) and owner['result_sha256'] == agent['result_sha256'] == digest,
                    'YC59_REPORT_RECEIPTS_DISAGREE')
    library.require(value['ok'] is True and value['state'] == 'consumed' and value['profile'] == 'yc-snapshot-read/v1'
                    and type(value['logical_reads_completed']) is int and value['logical_reads_completed'] == 3
                    and value['restore_verified'] is False and request['approval_automated'] is False
                    and request['phrase_copied'] is True
                    and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value['request_id'])
                    and request['request_id'] == value['request_id']
                    and re.fullmatch(r'[0-9a-f]{64}', value['operation_sha256']) and request['operation_sha256'] == value['operation_sha256']
                    and delivery['schema'] == 'yc59-input-delivery/v1' and delivery['manual_approval_required'] is True
                    and delivery['secret_logged'] is False
                    and type(agent['server_pid']) is int and type(delivery['server_pid']) is int
                    and agent['server_pid'] == delivery['server_pid'] > 0, 'YC59_REPORT_REQUEST_MISMATCH')
    return _describe_projection(value['projection'])


def _describe_projection(projection):
    vm, disk, snapshot = (projection[key] for key in ('vm', 'disk', 'snapshot'))
    roles = {'boot': 'загрузочному', 'secondary': 'дополнительному'}
    statuses = ('CREATING', 'READY', 'ERROR', 'DELETING')
    ids = (vm['id'], disk['id'], snapshot['id'], vm['folder_id'])
    library.require(projection['schema'] == 'yc-snapshot-projection/v1'
                    and projection['representation'] == 'compute-rest-json/v1' and projection['restore_verified'] is False
                    and all(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,49}', item) for item in ids)
                    and vm['folder_id'] == disk['folder_id'] == snapshot['folder_id']
                    and disk['instance_ids'] == [vm['id']] and snapshot['source_disk_id'] == disk['id']
                    and re.fullmatch(r'[1-9][0-9]{0,18}', disk['size']) and snapshot['disk_size'] == disk['size']
                    and vm['selected_disk_role'] in roles and disk['status'] in statuses and snapshot['status'] in statuses
                    and projection['snapshot_ready'] is (disk['status'] == snapshot['status'] == 'READY'),
                    'YC59_REPORT_PROJECTION_INVALID')
    return (f"Предварительный итог по сохранённым файлам. Снимок относился к {roles[vm['selected_disk_role']]} "
            f"диску выбранной ВМ. Состояние диска: {disk['status']}. Состояние снимка: {snapshot['status']}. "
            "Дата наблюдения независимо не подтверждена. Восстановление не проверялось. "
            "Текущее состояние облака неизвестно.")


def _source(source):
    source = Path(source)
    library._ancestors(source)
    library._ordinary(source, directory=True)
    raw = _read(source / 'operator-manifest.json')
    library.require(hashlib.sha256(raw).hexdigest() == MANIFEST_SHA256,
                    'YC59_OPERATOR_MANIFEST_CHANGED')
    manifest = json.loads(raw)
    names = {row['path'] for row in manifest['files']}
    library.require({p.name for p in source.iterdir()} == names | {'operator-manifest.json'},
                    'YC59_OPERATOR_SOURCE_FILESET')
    payload = {'operator-manifest.json': raw}
    for row in manifest['files']:
        name = row['path']
        library.require(Path(name).name == name and '/' not in name and '\\' not in name,
                        'YC59_OPERATOR_SOURCE_PATH')
        content = _read(source / name)
        library.require(len(content) == row['size'] and hashlib.sha256(content).hexdigest() == row['sha256'],
                        'YC59_OPERATOR_SOURCE_CHANGED')
        payload[name] = content
    return manifest, payload


def _root(data):
    root = Path(data).absolute() / 'tools' / 'yc59-assisted'
    library._ancestors(root)
    return root


def _write_new(path, raw):
    with path.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _validate(package, payload, complete):
    library._ordinary(package, directory=True)
    library.require({p.name for p in package.iterdir()} == set(payload) | {'operator-journal.json'},
                    'YC59_OPERATOR_PACKAGE_FILESET')
    for name, expected in {**payload, 'operator-journal.json': complete}.items():
        library.require(_read(package / name) == expected, 'YC59_OPERATOR_PENDING_OR_CHANGED')


def prepare(data, *, source=None):
    # Validate every source byte before creating any output or importing payload code.
    manifest, payload = _source(source or SOURCE)
    artifact = 'sha256:' + hashlib.sha256(DOMAIN + payload['operator-manifest.json']).hexdigest()
    root = _root(data)
    if not root.exists():
        root.parent.mkdir(parents=True, exist_ok=True)
        root.mkdir()
        _write_new(root / '.owner', MARKER)
    library._ordinary(root, directory=True)
    library.require(_read(root / '.owner') == MARKER, 'YC59_OPERATOR_UNOWNED')
    metadata = {'schema': 'yc59-assisted-stage/v1', 'artifact_id': artifact, 'phase': 'complete',
                'execution_enabled': False, 'installed_acceptance': False,
                'approval_automated': False, 'consume_retry': False}
    complete = library.canonical(metadata) + b'\n'
    package = root / artifact.replace(':', '-', 1)
    with library._lock(root):
        if package.exists():
            _validate(package, payload, complete)
        else:
            package.mkdir()
            _write_new(package / 'operator-journal.json', library.canonical({**metadata, 'phase': 'prepared'}) + b'\n')
            for name, raw in payload.items():
                _write_new(package / name, raw)
            _write_new(package / 'operator-journal.new', complete)
            (package / 'operator-journal.new').replace(package / 'operator-journal.json')
            _validate(package, payload, complete)
    launch = next(row for row in manifest['files'] if row['path'] == 'launch.ps1')
    return {**metadata, 'package': str(package), 'launcher_sha256': launch['sha256'],
            'independent_owner_pin_required': True, 'cloud_run_required_for_staging': False}
