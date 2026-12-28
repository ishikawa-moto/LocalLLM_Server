"""Runtime-owner boundary around the independently reviewed Windows acquisition."""
import ctypes
import hashlib
import json
import os
import sys
from ctypes import wintypes
from pathlib import Path
from threading import Lock

import startup_gate
from qwen4_frames import require
from qwen4_issuer import RefusedBeforeClaim, ReleasedLowMemory


def require_standard_token(advapi, close_handle, token, size):
    elevation = wintypes.DWORD()
    require(advapi.GetTokenInformation(token, 20, ctypes.byref(elevation),
                                      ctypes.sizeof(elevation), ctypes.byref(size))
            and not elevation.value, 'runtime_elevated_or_unknown')
    create_sid = advapi.CreateWellKnownSid
    create_sid.argtypes = [ctypes.c_int, wintypes.LPVOID, wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD)]
    admin = ctypes.create_string_buffer(68)
    size.value = ctypes.sizeof(admin)
    require(create_sid(26, None, admin, ctypes.byref(size)), 'runtime_admin_sid')
    duplicate = advapi.DuplicateToken
    duplicate.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.HANDLE)]
    membership = advapi.CheckTokenMembership
    membership.argtypes = [wintypes.HANDLE, wintypes.LPVOID, ctypes.POINTER(wintypes.BOOL)]
    impersonation = wintypes.HANDLE()
    require(duplicate(token, 2, ctypes.byref(impersonation)), 'runtime_token_duplicate')
    try:
        member = wintypes.BOOL()
        require(membership(impersonation, admin, ctypes.byref(member))
                and not member.value, 'runtime_admin_or_unknown')
    finally:
        close_handle(impersonation)


def process_sid(*, standard=False):
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    token = wintypes.HANDLE()
    access = 0x000A if standard else 0x0008
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), access, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        if standard:
            require_standard_token(advapi, kernel.CloseHandle, token, size)
            size.value = 0
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not 0 < size.value <= 65536:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents
        text = wintypes.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


def check_runtime_profile(profile, sid=None):
    py = startup_gate.safe(Path(sys.executable))
    st = py.stat()
    require(os.name == 'nt' and ctypes.sizeof(ctypes.c_void_p) == 8 and sys.flags.isolated
            and sys.flags.no_site and sys.dont_write_bytecode
            and str(py).casefold() == profile['interpreter'].casefold()
            and st.st_nlink == 1, 'runtime_identity')
    actor = process_sid(standard=True)
    require(actor == profile['owner_sid'] and (sid is None or sid() == actor), 'runtime_identity')
    with py.open('rb') as stream:
        require(hashlib.file_digest(stream, 'sha256').hexdigest() == profile['interpreter_sha256'],
                'interpreter_pin')


class RetainedLease:
    def __init__(self, lease, release):
        self._lease, self._release = lease, release
        self._closed = False

    def __getattr__(self, name):
        return getattr(self._lease, name)

    def release_if_confirmed(self):
        if self._closed or self._lease.release_if_confirmed() is not True:
            return False
        self._closed = True
        self._release()
        return True


class WindowsRuntime:
    def __init__(self, profile, spec, data, open_attempt, sid=None):
        self.profile, self.review = profile, spec['manifest_sha256']
        self.root = startup_gate.safe(Path(data) / 'runtime/qwen4-native')
        require(self.root.is_dir(), 'runtime_root')
        self.open_attempt, self.sid = open_attempt, sid
        self.reservation = self.root / 'active.json'
        self.lock = Lock()

    def check_runtime(self):
        check_runtime_profile(self.profile, self.sid)

    def available(self, review):
        return review == self.review and not self.reservation.exists()

    def prepare(self, permit, cancel, active):
        with self.lock:
            self.check_runtime()
            if permit.release_sha != self.review or not active() or not self.available(permit.release_sha):
                raise RefusedBeforeClaim()
            record = json.dumps({
                'operation': permit.operation, 'request': permit.request_id,
                'release': permit.release_sha, 'wire': permit.wire,
            }, sort_keys=True, separators=(',', ':')).encode('utf-8')
            try:
                stream = self.reservation.open('xb')
            except FileExistsError as error:
                raise RefusedBeforeClaim() from error
            with stream:
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
            # Archive the reservation only after the same retained owner confirms release.
            pinned = self.reservation.stat()

            def allowed():
                return active() and self.reservation.stat().st_ino == pinned.st_ino and self.reservation.read_bytes() == record

            def retire():
                require(self.reservation.stat().st_ino == pinned.st_ino and self.reservation.read_bytes() == record,
                        'native_reservation_changed')
                self.reservation.rename(self.root / ('released-' + permit.operation + '.json'))

            # The deployment driver prepares the actual suspended creation path, resource
            # monitor and cancellation event from its reviewed projection. It cannot dispatch.
            try:
                lease = self.open_attempt(permit, cancel, allowed)
            except ReleasedLowMemory:
                retire()
                raise
            except RefusedBeforeClaim as error:
                # A subordinate response after the reservation cannot certify no preparation.
                raise RuntimeError('native_preparation_unconfirmed') from error
            return RetainedLease(lease, retire)


def open_runtime(profile, spec, release, data, files):
    require(set(profile) == {'owner_sid', 'interpreter', 'interpreter_sha256', 'driver'}
            and type(profile['driver']) is str, 'runtime_profile')
    name = profile['driver']
    require(name == 'deployment/qwen4_reviewed_acquisition.py' and name in files, 'reviewed_acquisition_missing')
    path = startup_gate.safe(Path(release) / name)
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == files[name], 'reviewed_acquisition_pin')
    namespace = {'__name__': 'localbrain_reviewed_acquisition', '__file__': str(path)}
    exec(compile(raw, str(path), 'exec', dont_inherit=True), namespace)
    factory = namespace['open_acquisition'](spec, release, data)
    require(callable(factory), 'native_acquisition_contract')
    native = WindowsRuntime(profile, spec, data, factory)
    return bind_shared(native, "gateway", release, files)



"""Shared one-engine guard. A verified deployment must supply one immutable scope to all roles."""
from hashlib import sha256
from pathlib import Path
from threading import Lock
import os,json,re,stat
from qwen4_issuer import RefusedBeforeClaim,ReleasedLowMemory
from startup_gate import safe

def check(test,code):
    if not test:raise RuntimeError(code)
def identity(path):
    st=safe(path).stat()
    check(st.st_ino and stat.S_ISDIR(st.st_mode),'not_directory')
    return (st.st_dev,st.st_ino)
def directory(path,expected):
    check(type(expected) is tuple and path.is_absolute() and identity(path)==expected,'scope_changed')

class EngineGuard:
    def __init__(self,backend,role,scope,scope_id,roles):
        check(set(roles)=={'gateway','ssd','cache0'} and role in roles,'role')
        self.role,self.backend,self.roles=role,backend,dict(roles)
        self.scope,self.scope_id=Path(scope),scope_id
        self.marker=self.scope/'engine.busy'
        self.root=backend.root
        self._verify()
    def check_runtime(self):
        self._verify()
        return self.backend.check_runtime()
    @property
    def open_attempt(self):
        self._verify()
        return self.backend.open_attempt
    def _verify(self):
        directory(self.scope,self.scope_id)
        check(len({x[0] for x in self.roles.values()})==3,'alias')
        for key,(root_id,release) in self.roles.items():
            check((key!=self.role or re.fullmatch('[a-f0-9]{64}',release)) and root_id!=self.scope_id,'review')
        own,review=self.roles[self.role]
        directory(self.backend.root,own)
        check(self.backend.root==self.root and self.backend.review==review and
              self.backend.reservation==self.root/'active.json','backend')
    def available(self,review):
        self._verify()
        try:self.marker.lstat()
        except FileNotFoundError:return self.backend.available(review)
        return False
    def prepare(self,permit,cancel,active):
        self._verify()
        if cancel.is_set() or active() is not True or not self.available(permit.release_sha):
            raise RefusedBeforeClaim()
        check(re.fullmatch('[a-f0-9]{64}',permit.operation) and re.fullmatch('[a-f0-9]{64}',permit.wire),'binding')
        raw=json.dumps(dict(role=self.role,op=permit.operation,wire=permit.wire,
            release=permit.release_sha,request=permit.request_id),sort_keys=True,separators=(',',':')).encode()
        done=self.scope/('released-'+sha256(permit.operation.encode()).hexdigest())
        try:done.lstat()
        except FileNotFoundError:pass
        else:raise RefusedBeforeClaim()
        try:stream=self.marker.open('xb')
        except FileExistsError as exc:raise RefusedBeforeClaim() from exc
        with stream:
            check(stream.write(raw)==len(raw),'write')
            stream.flush()
            os.fsync(stream.fileno())
            st=os.fstat(stream.fileno())
        def verify():
            self._verify()
            cur=safe(self.marker).stat()
            check(cur.st_nlink==1 and cur.st_ino and os.path.samestat(st,cur) and
                  self.marker.read_bytes()==raw,'guard_changed')
        def guarded():
            verify()
            return not cancel.is_set() and active() is True
        def retire():
            verify()
            check(self.backend.available(permit.release_sha) is True,'native_still_owned')
            self.marker.rename(done) # Windows refuses replacing an existing receipt.
        verify()
        try:done.lstat()
        except FileNotFoundError:pass
        else:raise RuntimeError('replayed_operation')
        try:
            lease=self.backend.prepare(permit,cancel,guarded)
        except (ReleasedLowMemory,RefusedBeforeClaim):
            retire()
            raise
        return GuardLease(lease,retire)

class GuardLease:
    def __init__(self,lease,retire):
        self._inner,self._retire=lease,retire
        self._lock=Lock()
        self._retired=False
    def __getattr__(self,name):
        return getattr(self._inner,name)
    def release_if_confirmed(self):
        with self._lock:
            if self._retired or self._inner.release_if_confirmed() is not True:return False
            self._retired=True
            self._retire()
            return True




def bind_shared(native, role, release, files):
    name="deployment/engine-scope.json"
    path=startup_gate.safe(Path(release)/name)
    raw=path.read_bytes()
    require(len(raw)<4096 and sha256(raw).hexdigest()==files.get(name),"guard_pin")
    def unique(items):
        row=dict(items)
        require(len(row)==len(items),"guard_duplicate")
        return row
    doc=json.loads(raw,object_pairs_hook=unique)
    require(set(doc)=={"schema","scope","identity","roles"} and doc["schema"]=="localbrain-engine-scope/1","guard_schema")
    def ident(seq):
        require(type(seq)==list and len(seq)==2 and all(type(x)==int and x>0 for x in seq),"guard_id")
        return tuple(seq)
    roots={key:ident(val) for key,val in doc["roles"].items()}
    shared=ident(doc["identity"])
    require(role in roots and shared not in roots.values(),"guard_scope")
    # Each release verifies its own manifest. The shared descriptor contains no circular manifest hashes.
    roles={key:(value,native.review if key==role else None) for key,value in roots.items()}
    return EngineGuard(native,role,Path(doc["scope"]),shared,roles)
