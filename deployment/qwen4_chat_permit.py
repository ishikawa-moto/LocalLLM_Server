"""Chat process only. Sign the exact local Qwen4 request once after TLS setup."""
import ctypes as c
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import secrets
import time
from uuid import UUID
import startup_gate
from qwen4_frames import require
from qwen4_windows_runtime import check_runtime_profile
from qwen4_runtime_owner import approval_verifier


def _unprotect(blob):
    class Blob(c.Structure):
        _fields_ = [('size', w.DWORD), ('data', c.c_void_p)]
    require(os.name == 'nt' and 0 < len(blob) < 8192, 'key_container')
    buf = c.create_string_buffer(blob)
    src, dst = Blob(len(blob), c.addressof(buf)), Blob()
    decrypt = c.WinDLL('crypt32', winmode=0x800, use_last_error=True).CryptUnprotectData
    decrypt.argtypes = [c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p,
                        c.c_void_p, w.DWORD, c.POINTER(Blob)]
    decrypt.restype = w.BOOL
    free = c.WinDLL('kernel32', winmode=0x800).LocalFree
    free.argtypes, free.restype = [c.c_void_p], c.c_void_p
    require(decrypt(c.byref(src), None, None, None, None, 1, c.byref(dst)), 'key_unavailable')
    try:
        require(dst.size == 32 and dst.data, 'key_size')
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        return Ed25519PrivateKey.from_private_bytes(c.string_at(dst.data, dst.size))
    finally:
        if dst.data:
            c.memset(dst.data, 0, dst.size)
            require(not free(dst.data), 'key_release')


def open_publisher(spec, release, data, files, backend):
    from site_settings import site_port
    check_runtime_profile(backend)
    require(startup_gate.qwen4_bound(), 'unbound')
    profile = json.loads(startup_gate.safe(release/'deployment/qwen4-runtime.json').read_bytes())
    public = profile['approval_key']
    verifier = approval_verifier(release, files, public)
    if spec.get('signer_location') == 'activation':
        require(Path(spec['activation_go']).parent == release.parent, 'signer_location')
        key_path = startup_gate.safe(release.parent/'qwen4-chat.dpapi')
    else:
        require('signer_location' not in spec, 'signer_location')
        key_path = startup_gate.safe(data/'config/qwen4-chat.dpapi')
    require(key_path.is_file() and key_path.stat().st_nlink == 1, 'key_path')
    with key_path.open('rb') as stream:
        key = _unprotect(stream.read(8192))
    require(key.public_key().public_bytes_raw().hex() == public, 'wrong_signer')
    approvals = startup_gate.safe(data/'runtime/qwen4-approved')
    require(approvals.is_dir(), 'approval_root')
    port = startup_gate.qwen4_port()
    require(port not in (site_port('gateway'), site_port('chat')), 'port_collision')
    return Publisher(key, verifier, approvals, spec['manifest_sha256'])


class Publisher:
    def __init__(self, key, verifier, folder, release):
        self.key, self.verifier = key, verifier
        self.folder, self.release = folder, release
        self.identity = folder.stat()

    def publish(self, job, ids, limit):
        job.check()
        require(startup_gate.qwen4_bound() and startup_gate.opened(), 'activation_held')
        require(all(type(k) is str and str(UUID(k)) == k for k in (job.id, job.cid)), 'chat_ids')
        require(type(limit) is int and 1 <= limit <= 4096 and 0 < len(ids) <= 131072-8-limit
                and all(type(i) is int and 0 <= i < 2**32 for i in ids), 'chat_budget')
        wire = ('GEN '+str(limit)+' '+','.join(map(str,ids))+'\n').encode('ascii')
        prompt = b''.join(i.to_bytes(4,'little') for i in ids)
        # The native deadline may run for 1800 seconds from preparation.
        obj = dict(operation=secrets.token_hex(32), request_id=job.id, session_id=job.cid,
                   prompt_sha=hashlib.sha256(prompt).hexdigest(), wire=hashlib.sha256(wire).hexdigest(),
                   release_sha=self.release, expires=int(time.time())+1830)
        message = b'LocalBrain/Qwen4/runtime-permit/v1\0'+json.dumps(
            obj, sort_keys=True, separators=(',',':'), ensure_ascii=True).encode('ascii')
        signature = self.key.sign(message)
        self.verifier.verify(signature, message)
        raw = json.dumps(dict(permit=obj, signature=signature.hex()), separators=(',',':')).encode('ascii')
        job.check()
        require(os.path.samestat(self.identity, startup_gate.safe(self.folder).stat())
                and startup_gate.opened(), 'approval_directory')
        path = self.folder/(job.id+'.json')
        # Exclusive create. No POST until sync and readback. A partial file blocks reuse.
        with path.open('xb+') as stream:
            require(stream.write(raw) == len(raw), 'write')
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            require(stream.read(len(raw)+1) == raw and os.path.samestat(os.fstat(stream.fileno()),
                    startup_gate.safe(path).stat()), 'readback')
        job.check()
        require(startup_gate.opened(), 'activation_held')
