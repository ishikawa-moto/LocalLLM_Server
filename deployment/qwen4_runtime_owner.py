"""Gateway-owned admission to the reviewed native Qwen4 runtime."""
import hashlib
from importlib.machinery import PathFinder
import json
import sys
import time
from pathlib import Path
from uuid import UUID

import startup_gate
from qwen4_frames import require
from qwen4_issuer import RefusedBeforeClaim
from qwen4_owner import Permit, digest

PROFILE = 'deployment/qwen4-runtime.json'
BACKEND = 'deployment/qwen4_windows_runtime.py'
VENDOR = 'deployment/vendor/qwen4-approval'
VERIFIER_MODULES = {'cryptography', 'cffi', '_cffi_backend', 'pycparser'}


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, 'duplicate_key')
        obj[key] = value
    return obj


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def load_pinned(path, expected):
    require(digest(expected), 'file_pin')
    data = startup_gate.safe(path).read_bytes()
    require(hashlib.sha256(data).hexdigest() == expected, 'file_drift')
    return data


def approval_verifier(release, files, public_key):
    vendor = startup_gate.safe(release / VENDOR)
    require(vendor.is_dir(), 'approval_vendor_directory')
    expected = {name for name in files if name.startswith(VENDOR + '/')}
    require(bool(expected), 'approval_vendor_unprovisioned')
    present = set()
    for path in vendor.rglob('*'):
        startup_gate.safe(path)
        if path.is_file():
            present.add(path.relative_to(release).as_posix())
    require(present == expected, 'approval_vendor_inventory')
    for name in sorted(expected):
        load_pinned(release / name, files[name])

    def names():
        return (name for name in sys.modules if name.split('.', 1)[0] in VERIFIER_MODULES)

    require(not any(names()), 'approval_vendor_preloaded')
    for name in VERIFIER_MODULES:
        spec = PathFinder.find_spec(name, [str(vendor)])
        require(spec is not None and spec.origin is not None
                and Path(spec.origin).is_relative_to(vendor)
                and Path(spec.origin).relative_to(release).as_posix() in expected, 'approval_vendor_missing')
    sys.path.insert(0, str(vendor))
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        verifier = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        for name in names():
            origin = getattr(sys.modules[name], '__file__', None)
            require(origin is not None and Path(origin).is_relative_to(vendor)
                    and Path(origin).relative_to(release).as_posix() in expected, 'approval_vendor_origin')
        return verifier
    finally:
        sys.path.remove(str(vendor))


class OwnedLease:
    def __init__(self, lease, owner):
        self._lease, self._owner = lease, owner

    def __getattr__(self, name):
        return getattr(self._lease, name)

    def release_if_confirmed(self):
        if self._lease.release_if_confirmed() is not True:
            return False
        self._owner.held = None
        return True

class RuntimeOwner:
    def __init__(self, release, approvals, verifier, backend, clock=time.time):
        self.release = release
        self.approvals, self.verifier, self.backend, self.clock = approvals, verifier, backend, clock
        self.held = None

    def available(self, review):
        return (review == self.release and self.held is None and startup_gate.opened()
                and self.backend.available(review) is True)

    def _read(self, rid):
        from cryptography.exceptions import InvalidSignature
        require(type(rid) is str and str(UUID(rid)) == rid, 'request_id')
        try:
            path = startup_gate.safe(self.approvals / (rid + '.json'))
            with path.open('rb') as stream:
                raw = stream.read(8193)
            require(len(raw) <= 8192, 'permit_size')
            record = decode(raw)
            require(type(record) is dict and set(record) == {'permit', 'signature'}, 'permit_shape')
            obj = record['permit']
            require(type(obj) is dict and set(obj) == {
                'operation', 'request_id', 'session_id', 'prompt_sha', 'wire', 'release_sha', 'expires'
            }, 'permit_fields')
            signature = record['signature']
            require(type(signature) is str and len(signature) == 128 and bytes.fromhex(signature).hex() == signature,
                    'signature_shape')
            payload = json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
            self.verifier.verify(bytes.fromhex(signature), b'LocalBrain/Qwen4/runtime-permit/v1\0' + payload)
            p = Permit(**obj)
            require(p.request_id == rid and type(p.session_id) is str and str(UUID(p.session_id)) == p.session_id
                    and p.release_sha == self.release and digest(p.operation) and digest(p.prompt_sha)
                    and digest(p.wire) and type(p.expires) is int and self.clock() < p.expires, 'permit_scope')
            return p
        except (FileNotFoundError, ValueError, TypeError, KeyError, InvalidSignature) as error:
            raise RefusedBeforeClaim() from error

    def permit(self, rid, cid, prompt, wire, review):
        p = self._read(rid)
        if not self.available(review) or p.values()[1:6] != (rid, cid, prompt, wire, review):
            raise RefusedBeforeClaim()
        return p

    def prepare(self, permit, cancel):
        if cancel.is_set() or not self.available(permit.release_sha) or self._read(permit.request_id) != permit:
            raise RefusedBeforeClaim()

        def active():
            if cancel.is_set() or not startup_gate.opened():
                return False
            try:
                return self._read(permit.request_id) == permit
            except RefusedBeforeClaim:
                return False

        # Block a second acquisition even if Windows carrying the first lease loses its reply.
        self.held = permit
        try:
            lease = self.backend.prepare(permit, cancel, active)
        except RefusedBeforeClaim:
            self.held = None
            raise
        require(lease.operation.operation_id == permit.operation and lease.request_id == permit.request_id
                and lease.wire == permit.wire and lease.release_sha == permit.release_sha and lease.cancel is cancel,
                'native_binding')
        return OwnedLease(lease, self)


def create_native_owner(spec, release, data):
    release, data = Path(release), Path(data)
    manifest = decode(load_pinned(release / 'release-manifest.json', spec['manifest_sha256']))
    files = {row['path']: row['sha256'] for row in manifest['files']}
    require(len(files) == len(manifest['files']), 'manifest')
    profile = decode(load_pinned(release / PROFILE, files[PROFILE]))
    require(type(profile) is dict and set(profile) == {'schema', 'approval_key', 'backend'}
            and profile['schema'] == 'localbrain.qwen4-native-deployment/1'
            and type(profile['backend']) is dict, 'runtime_profile')
    pin = profile['approval_key']
    require(digest(pin), 'approval_public_key')
    verifier = approval_verifier(release, files, pin)
    approvals = startup_gate.safe(data / 'runtime/qwen4-approved')
    require(approvals.is_dir(), 'approval_root')
    path = release / BACKEND
    source = load_pinned(path, files[BACKEND])
    namespace = {'__name__': 'localbrain_qwen4_windows_backend', '__file__': str(path)}
    exec(compile(source, str(path), 'exec', dont_inherit=True), namespace)
    backend = namespace['open_runtime'](profile['backend'], spec, release, data, files)
    require(all(callable(getattr(backend, k, None)) for k in ('available','prepare')), 'backend_contract')
    return RuntimeOwner(spec['manifest_sha256'], approvals, verifier, backend)
