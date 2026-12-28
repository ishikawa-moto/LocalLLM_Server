"""Check the native Gateway identity and deployed source before activation."""
import argparse
import csv
from ctypes import sizeof, c_void_p
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

AUDIT = 'deployment/qwen4_placement_audit.py'
LAUNCHER = 'deployment/qwen4_gateway_entry.py'
ASSET_AUDIT = 'deployment/qwen4_asset_audit.py'
ENGINE_PROFILE = 'deployment/engine-owner/profile.json'
PROJECTION = 'deployment/engine-owner/projection.json'


def safe(value):
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('unsafe_path')
    for component in (path,*path.parents):
        if component.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('reparse')
    return path


def check_bytes(path, expected):
    raw = safe(path).read_bytes()
    if not re.fullmatch('[0-9a-f]{64}',expected) or sha256(raw).hexdigest() != expected:
        raise ValueError('source_drift')
    return raw


def namespace(path, raw, name):
    module = {'__file__':str(path), '__name__':name}
    exec(compile(raw,str(path),'exec',dont_inherit=True),module)
    return module


def process_sid():
    app = safe(Path(os.environ['SystemRoot'])/'System32/whoami.exe')
    result = subprocess.run([str(app),'/user','/fo','csv','/nh'],capture_output=True,
                            text=True,timeout=8,check=True,creationflags=0x08000000)
    rows = list(csv.reader(result.stdout.splitlines()))
    if len(rows) != 1 or len(rows[0]) != 2 or not re.fullmatch(r'S-1-(?:[0-9]+-)*[0-9]+',rows[0][1]):
        raise ValueError('process_sid_unverified')
    return rows[0][1]


def audit(spec_path, spec_digest, verify_assets=False):
    spec = json.loads(check_bytes(spec_path,spec_digest))
    if spec.get('inference') != 'qwen4':
        raise ValueError('projection_not_qwen4')
    release = safe(spec['release_root'])
    if release / AUDIT != Path(__file__).resolve():
        raise ValueError('audit_installation')
    raw = check_bytes(release/'release-manifest.json',spec['manifest_sha256'])
    manifest = json.loads(raw)
    files = {row['path']:row['sha256'] for row in manifest['files']}
    if len(files) != len(manifest['files']):
        raise ValueError('duplicate_release_path')
    verify_source = namespace(release/LAUNCHER,check_bytes(release/LAUNCHER,files[LAUNCHER]),
                              'audit_pinned_launcher')
    expected = set(verify_source['RUNTIME_FILES']) | {AUDIT,'deployment/chat_ocr_entry.py',LAUNCHER}
    if not expected <= files.keys():
        raise ValueError('runtime_bundle_missing')
    check_bytes(release/AUDIT, files[AUDIT])
    for name in sorted(expected):
        check_bytes(release/name,files[name])
    verified_entry = release/'deployment/chat_ocr_entry.py'
    entry = namespace(verified_entry,check_bytes(verified_entry,files['deployment/chat_ocr_entry.py']),'audit_verified_entry')
    verified, _, _ = entry['verify'](spec_path,spec_digest)
    if verified != spec:
        raise ValueError('startup_spec_changed')
    verify_source['verify_runtime_profile'](release,files)
    config = json.loads(check_bytes(release/'deployment/qwen4-runtime.json',files['deployment/qwen4-runtime.json']))
    backend = config['backend']
    role = process_sid()
    if role != backend['owner_sid']:
        return {'status':'HOLD','reason':'production_identity_mismatch',
                'actor':'SYSTEM' if role=='S-1-5-18' else 'ordinary_or_other'}
    interpreter = safe(Path(sys.executable))
    if (str(interpreter).casefold() != backend['interpreter'].casefold()
            or sizeof(c_void_p) != 8 or not sys.flags.isolated or not sys.flags.no_site
            or not sys.dont_write_bytecode):
        raise ValueError('interpreter_identity')
    check_bytes(interpreter,backend['interpreter_sha256'])
    runtime_name = 'deployment/qwen4_windows_runtime.py'
    runtime_path = release / runtime_name
    sys.path.insert(0, str(release / 'src'))
    try:
        runtime = namespace(runtime_path, check_bytes(runtime_path, files[runtime_name]), 'audit_runtime')
        runtime['check_runtime_profile'](backend)
    finally:
        sys.path.pop(0)
    report = {'status':'IDENTITY_AND_BUNDLE_VERIFIED','manifest_sha256':spec['manifest_sha256'],
              'windows_standard_token_verified':True,
              'windows_job_execution':'not_exercised','activation':'not_changed'}
    if verify_assets:
        asset_path = release/ASSET_AUDIT
        profile = json.loads(check_bytes(release/ENGINE_PROFILE,files[ENGINE_PROFILE]))
        projection = json.loads(check_bytes(release/PROJECTION,files[PROJECTION]))
        auditor = namespace(asset_path,check_bytes(asset_path,files[ASSET_AUDIT]),'audit_asset_reads')
        report['assets'] = auditor['verify_assets'](projection,files[PROJECTION],profile['engine'])
        report['status'] = 'IDENTITY_BUNDLE_AND_ASSETS_VERIFIED'
    return report


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--spec',type=Path,required=True)
    parser.add_argument('--spec-sha256',required=True)
    parser.add_argument('--verify-assets',action='store_true')
    args=parser.parse_args()
    try:
        result=audit(args.spec,args.spec_sha256,args.verify_assets)
    except (ValueError,OSError,KeyError,TypeError,subprocess.SubprocessError) as error:
        result={'status':'HOLD','reason':str(error) if type(error) is ValueError else type(error).__name__}
    print(json.dumps(result,ensure_ascii=True))
    return 2 if result['status']=='HOLD' else 0

if __name__=='__main__':
    sys.exit(main())
