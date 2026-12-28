"""Task Scheduler entry for an explicitly reviewed Qwen4 Gateway release."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import re
import sys
from pathlib import Path
from threading import Lock

ENTRY = 'deployment/chat_ocr_entry.py'
OWNER = 'deployment/qwen4_runtime_owner.py'
LAUNCHER = 'deployment/qwen4_gateway_entry.py'
RUNTIME_FILES = {
    OWNER, 'deployment/qwen4-runtime.json',
    'deployment/qwen4_windows_runtime.py', 'deployment/qwen4_reviewed_acquisition.py',
    'deployment/engine-owner/profile.json', 'deployment/engine-owner/projection.json',
    'deployment/engine-owner/windows_stack.py',
    *('deployment/engine-owner/' + module + '.py' for module in (
        'g1_limits', 'g1_control', 'g1_review', 'g1_windows', 'helper_completion', 'helper_wiring',
        'g1_parent', 'g1_resources', 'g1_provenance', 'mtp_guard', 'ple_mode', 'g1_engine',
    )),
}


def require(condition, code):
    if not condition:
        raise ValueError(code)


def safe(path):
    path = Path(path)
    require(path.is_absolute() and '..' not in path.parts, 'unsafe_path')
    for component in (path, *path.parents):
        info = component.lstat()
        require(not component.is_symlink() and not getattr(info, 'st_file_attributes', 0) & 0x400,
                'reparse_refused')
    return path


def check_bytes(path, expected):
    require(type(expected) is str and re.fullmatch('[0-9a-f]{64}', expected), 'hash_required')
    raw = safe(path).read_bytes()
    require(hashlib.sha256(raw).hexdigest() == expected, 'source_drift')
    return raw


def namespace(path, raw, name):
    module = {'__file__': str(path), '__name__': name}
    exec(compile(raw, str(path), 'exec', dont_inherit=True), module)
    return module


def verify_runtime_profile(release, paths):
    runtime = json.loads(check_bytes(release / 'deployment/qwen4-runtime.json',
                                     paths['deployment/qwen4-runtime.json']))
    profile = json.loads(check_bytes(release / 'deployment/engine-owner/profile.json',
                                     paths['deployment/engine-owner/profile.json']))
    require(type(runtime) is dict and runtime.get('schema') == 'localbrain.qwen4-native-deployment/1'
            and type(runtime.get('approval_key')) is str
            and re.fullmatch('[0-9a-f]{64}', runtime['approval_key']), 'runtime_profile')
    backend = runtime.get('backend')
    require(type(backend) is dict and backend.get('driver') == 'deployment/qwen4_reviewed_acquisition.py'
            and re.fullmatch(r'S-1-(?:[0-9]+-)*[0-9]+', backend.get('owner_sid', ''))
            and Path(backend.get('interpreter', '')).is_absolute()
            and re.fullmatch('[0-9a-f]{64}', backend.get('interpreter_sha256', '')), 'runtime_identity')
    require(type(profile) is dict and profile.get('schema') == 'localbrain.qwen4-acquisition/1'
            and profile.get('projection') == paths['deployment/engine-owner/projection.json']
            and profile.get('engine_cap') == 20 << 30 and profile.get('helper_cap') == 512 << 20
            and type(profile.get('resource')) is dict
            and all(re.fullmatch('[0-9a-f]{64}', profile.get(key, '')) for key in ('engine', 'bootstrap')),
            'runtime_projection')
    phases = profile.get('deadlines_seconds')
    require(type(phases) is list and len(phases) == 5 and all(type(t) is int and 0 < t <= 1800 for t in phases)
            and phases == sorted(phases), 'native_deadlines')
    return backend


class NativeOwnerSlot:
    def __init__(self, owner_path, raw, spec, release, data):
        self.source = (owner_path, raw)
        self.configuration = (spec, release, data)
        self.owner = None
        self.initializing = False
        self.lock = Lock()

    def initialize(self, handles):
        import startup_gate
        require(startup_gate.qwen4_bound(), 'startup_not_bound')
        with self.lock:
            require(self.owner is None and not self.initializing, 'already_initialized')
            self.initializing = True
            provider = namespace(*self.source, 'localbrain_fixed_runtime_owner')
            owner = provider['create_native_owner'](*self.configuration)
            require(all(callable(getattr(owner, name, None)) for name in
                        ('available', 'permit', 'prepare')), 'owner_contract')
            owner.backend.check_runtime()
            owner.backend.open_attempt.warm(handles)
            self.owner = owner

    def current(self):
        import startup_gate
        return self.owner if startup_gate.qwen4_bound() and startup_gate.opened() else None

    def available(self, review):
        owner = self.current()
        return owner is not None and owner.available(review) is True

    def permit(self, rid, cid, prompt, wire, review):
        owner = self.current()
        require(owner is not None, 'qwen4_activation_closed')
        return owner.permit(rid, cid, prompt, wire, review)

    def prepare(self, permit, cancel):
        owner = self.current()
        require(owner is not None, 'qwen4_activation_closed')
        return owner.prepare(permit, cancel)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--spec', required=True, type=Path)
    parser.add_argument('--spec-sha256', required=True)
    parser.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    spec = json.loads(check_bytes(args.spec, args.spec_sha256))
    require(spec['inference'] == 'qwen4', 'owner_scope')
    release = safe(spec['release_root'])
    manifest = json.loads(check_bytes(release / 'release-manifest.json', spec['manifest_sha256']))
    paths = {row['path']: row['sha256'] for row in manifest['files']}
    require(len(paths) == len(manifest['files']), 'duplicate_release_path')
    require(release / LAUNCHER == safe(Path(__file__).absolute()), 'launcher_path_mismatch')
    check_bytes(release / LAUNCHER, paths[LAUNCHER])
    entry = safe(spec['entry_path'])
    require(entry == release / ENTRY and spec['entry_sha256'] == paths[ENTRY], 'entry_path_mismatch')
    entry_module = namespace(entry, check_bytes(entry, paths[ENTRY]), 'localbrain_fixed_entry')
    verified, release, data = entry_module['verify'](args.spec, args.spec_sha256)
    require(verified == spec, 'spec_drift')
    require(OWNER in paths, 'dedicated_qwen4_owner_unprovisioned')
    require(RUNTIME_FILES <= paths.keys(), 'reviewed_runtime_unprovisioned')
    for name in sorted(RUNTIME_FILES):
        check_bytes(release / name, paths[name])
    backend = verify_runtime_profile(release, paths)
    owner_file = release / OWNER
    raw = check_bytes(owner_file, paths[OWNER])
    if args.verify_only:
        print(json.dumps({'status': 'ARTIFACTS_VERIFIED', 'inference': 'qwen4', 'owner_sha256': paths[OWNER]}))
        return
    sys.path.insert(0, str(release / 'src'))
    runtime_name = 'deployment/qwen4_windows_runtime.py'
    runtime_path = release / runtime_name
    runtime = namespace(runtime_path, check_bytes(runtime_path, paths[runtime_name]), 'localbrain_runtime_preflight')
    runtime['check_runtime_profile'](backend)
    native = NativeOwnerSlot(owner_file, raw, spec, release, data)
    sys.argv = [str(entry), '--role', 'gateway', '--spec', str(args.spec), '--spec-sha256', args.spec_sha256]
    with ExitStack() as handles:
        entry_module['main'](qwen4_owner=native, asset_handles=handles)



def bind_windowless_streams():
    if sys.executable.casefold().endswith('pythonw.exe'):
        import os
        from pathlib import Path
        deployment = Path(__file__).resolve().parents[2]
        log = deployment / 'gateway-windowless.log'
        stream = None
        if sys.stdout is None or sys.stderr is None:
            stream = log.open('a', encoding='utf-8', errors='backslashreplace', buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
        if sys.stdin is None:
            sys.stdin = open(os.devnull, encoding='utf-8')

if __name__ == '__main__':
    bind_windowless_streams()
    main()
