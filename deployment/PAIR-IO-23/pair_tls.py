"""R3 pair-only TLS adapter. No host approval, model, gateway, or diagnostic frames.
Production entry is fixed Windows CPython; _cloud_selftest uses Linux memory BIOs only.
"""
import ctypes as C
import os
import sys
import time
from _sha2 import sha256

_DLLS = (
    ("libcrypto-3-x64.dll", "3d8a08ff0dd5f1f30c8eaa655ee98a02d91f4e78580ab5609feb7b5779c30958"),
    ("libssl-3-x64.dll", "4ab4ea65de21af120f0087e1776ddccd9037cc043ed1d76265760309014b9461"),
)
_P, _I, _L, _Z, _U, _S = C.c_void_p, C.c_int, C.c_long, C.c_size_t, C.c_uint64, C.c_char_p
_PROP = b"provider=default"
_IP = b"127.0.0.1"
_TLS13 = 0x0304

class PairError(RuntimeError):
    pass

def _need(ok, tag):
    if not ok:
        raise PairError(tag)

def _func(lib, name, result, *args):
    try:
        f = getattr(lib, name)
    except AttributeError:
        raise PairError("ABI_MISSING") from None
    f.restype, f.argtypes = result, args
    return f

def _env_check():
    for key in os.environ:
        upper = key.upper()
        _need(not (upper.startswith(("OPENSSL_", "SSL_CERT_")) or
                   upper in ("SSLKEYLOGFILE", "RANDFILE")), "EXTERNAL_TLS_ENV")

def _windows_libs():
    _need(sys.platform == "win32" and C.sizeof(_P) == 8 and
          sys.version_info[:3] == (3, 12, 15) and sys.implementation.name == "cpython" and
          sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode,
          "FIXED_PYTHON_REQUIRED")
    _env_check()
    import msvcrt
    k = C.WinDLL("kernel32.dll", winmode=0x800, use_last_error=True)
    close = _func(k, "CloseHandle", _I, _P)
    create = _func(k, "CreateFileW", _P, C.c_wchar_p, C.c_uint32, C.c_uint32, _P,
                   C.c_uint32, C.c_uint32, _P)
    proc = _func(k, "GetCurrentProcess", _P)
    enum = _func(k, "K32EnumProcessModules", _I, _P, C.POINTER(_P), C.c_uint32,
                 C.POINTER(C.c_uint32))
    getproc = _func(k, "GetProcAddress", _P, _P, _S)
    pathname = _func(k, "GetModuleFileNameW", C.c_uint32, _P, C.POINTER(C.c_wchar), C.c_uint32)
    executable=C.create_unicode_buffer(32768)
    count=pathname(None,executable,len(executable))
    _need(0<count<len(executable) and
          os.path.normcase(os.path.abspath(executable.value))==
          os.path.normcase(os.path.abspath(sys.executable)) and
          not (os.lstat(sys.executable).st_file_attributes&0x410),"PYTHON_LOADED_PATH")
    modules = (_P * 2048)()
    size = C.c_uint32()
    _need(enum(proc(), modules, C.sizeof(modules), C.byref(size)) and
          0 < size.value <= C.sizeof(modules) and size.value % C.sizeof(_P) == 0,
          "MODULE_INVENTORY")
    for i in range(size.value // C.sizeof(_P)):
        _need(not getproc(modules[i], b"OpenSSL_version_num") and
              not getproc(modules[i], b"SSL_CTX_new"), "OPENSSL_PRELOADED")
    directory = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "DLLs")
    cur = directory
    while cur:
        _need(not (os.lstat(cur).st_file_attributes & 0x400), "DLL_REPARSE")
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    files, loaded = [], []
    def digest(f):
        f.seek(0)
        h = sha256()
        for b in iter(lambda: f.read(65536), b""):
            h.update(b)
        return h.hexdigest()
    try:
        for name, expected in _DLLS:
            path = os.path.join(directory, name)
            _need(not (os.lstat(path).st_file_attributes & 0x410), "DLL_LEAF")
            h = create(path, 0x80000000, 1, None, 3, 0x00200000, None)
            _need(h not in (None, _P(-1).value), "DLL_LOCK")
            try:
                fd = msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                close(h)
                raise
            try:
                f = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            files.append(f)
            _need(digest(f) == expected, "DLL_SHA")
        for (name, expected), f in zip(_DLLS, files):
            path = os.path.join(directory, name)
            lib = C.CDLL(path, winmode=0x100 | 0x800)
            out = C.create_unicode_buffer(32768)
            length = pathname(lib._handle, out, len(out))
            _need(0 < length < len(out) and
                  os.path.normcase(os.path.abspath(out.value)) ==
                  os.path.normcase(os.path.abspath(path)) and
                  os.path.samestat(os.fstat(f.fileno()),os.stat(out.value,follow_symlinks=False)) and
                  digest(f) == expected,
                  "LOADED_DLL_IDENTITY")
            loaded.append(lib)
        prohibited=os.path.join(directory,".r3-no-external-provider")
        _need(not os.path.lexists(prohibited),"PROVIDER_PATH")
        return loaded, os.fsencode(prohibited)
    finally:
        for f in files:
            f.close()

class _Api:
    def __init__(self, crypto, ssl, windows, no_modules=b"/nonexistent/lb4-no-provider-modules"):
        self.libs = crypto, ssl
        self.no_modules = no_modules
        def add(lib, signature):
            for line in signature.strip().splitlines():
                name, result, *args = line.split()
                types = {'p':_P,'i':_I,'l':_L,'z':_Z,'u':_U,'s':_S,
                         'v':None,'t':C.c_int64,'ul':C.c_ulong,'n':C.c_uint}
                setattr(self, name, _func(lib, name, types[result], *(types[a] for a in args)))
        add(crypto, """
OpenSSL_version_num ul
OpenSSL_version s i
OSSL_LIB_CTX_new p
OSSL_LIB_CTX_free v p
OSSL_PROVIDER_set_default_search_path i p s
OSSL_PROVIDER_load p p s
OSSL_PROVIDER_unload i p
EVP_PKEY_CTX_new_from_name p p s s
EVP_PKEY_CTX_free v p
EVP_PKEY_keygen_init i p
EVP_PKEY_CTX_set_rsa_keygen_bits i p i
EVP_PKEY_keygen i p p
EVP_PKEY_get_bits i p
EVP_PKEY_free v p
EVP_MD_CTX_new p
EVP_MD_CTX_free v p
EVP_DigestSignInit_ex i p p s p s p p
X509_new_ex p p s
X509_free v p
X509_set_version i p l
X509_get_serialNumber p p
ASN1_INTEGER_set i p l
X509_getm_notBefore p p
X509_getm_notAfter p p
ASN1_TIME_set p p t
X509_set_pubkey i p p
X509_get_subject_name p p
X509_NAME_add_entry_by_txt i p s i s i i i
X509_set_issuer_name i p p
X509V3_EXT_conf_nid p p p i s
X509_add_ext i p p i
X509_EXTENSION_free v p
X509_sign_ctx i p p
X509_STORE_add_cert i p p
X509_VERIFY_PARAM_set1_ip_asc i p s
X509_check_ip_asc i p s n
X509_get_ext_by_NID i p i i
X509_get_ext_d2i p p i p p
OPENSSL_sk_num i p
OPENSSL_sk_value p p i
OBJ_obj2nid i p
EXTENDED_KEY_USAGE_free v p
i2d_X509 i p p
CRYPTO_memcmp i p p z
BIO_s_mem p
BIO_new p p
BIO_free i p
BIO_ctrl_pending z p
BIO_read i p p i
BIO_write i p p i
ERR_clear_error v
""")
        add(ssl, """
OPENSSL_init_ssl i u p
TLS_method p
SSL_CTX_new_ex p p s p
SSL_CTX_free v p
SSL_CTX_ctrl l p i l p
SSL_CTX_set_options u p u
SSL_CTX_set_num_tickets i p z
SSL_CTX_set_max_early_data i p n
SSL_CTX_set_verify v p i p
SSL_CTX_get_cert_store p p
SSL_CTX_use_certificate i p p
SSL_CTX_use_PrivateKey i p p
SSL_CTX_check_private_key i p
SSL_new p p
SSL_free v p
SSL_set0_rbio v p p
SSL_set0_wbio v p p
SSL_set_accept_state v p
SSL_set_connect_state v p
SSL_get0_param p p
SSL_do_handshake i p
SSL_get_error i p i
SSL_get_verify_result l p
SSL_get0_peer_certificate p p
SSL_session_reused i p
SSL_write_ex i p p z p
SSL_read_ex i p p z p
SSL_pending i p
SSL_shutdown i p
SSL_get_shutdown i p
""")
        if windows:
            _need(self.OpenSSL_version_num() == 0x30500090, "DLL_VERSION")
        _need(self.OPENSSL_init_ssl(0x80, None) == 1, "SSL_INIT")

_API = None
_LOAD_TRIED = False

def _get_api():
    global _API, _LOAD_TRIED
    if _API is None:
        _need(not _LOAD_TRIED, "SSL_LOADER_UNCERTAIN")
        _LOAD_TRIED = True
        (a,b), module_path = _windows_libs()
        _API = _Api(a,b,True,module_path)
    return _API

def _deadline(value, parent=None):
    _need(type(value) is float and 0 < value < float("inf"), "DEADLINE_TYPE")
    if parent is not None:
        _need(value <= parent, "DEADLINE_EXTENSION")
    _need(time.monotonic() < value, "DEADLINE")
    return value

def _opened_api_ready(a):
    # No application or global CA stores are loaded.
    return a.OSSL_LIB_CTX_new()

class _Core:
    """Owns every OpenSSL reference. All methods execute in one caller thread."""
    def __init__(self, a, deadline, test_variant=None):
        self.a, self.deadline = a, deadline
        self.lib = self.provider = None
        self.ids, self.contexts, self.streams, self.bio = [], [], [], []
        self.stop = self.handshake_started = self.ready = False
        self.phase=0
        try:
            self.check(deadline)
            self.lib = _opened_api_ready(a)
            _need(self.lib and a.OSSL_PROVIDER_set_default_search_path(self.lib,a.no_modules)==1,
                  "LIBCTX_PROVIDER_PATH")
            self.provider = a.OSSL_PROVIDER_load(self.lib, b"default")
            _need(self.provider, "PROVIDER")
            now = int(time.time())
            ca = self.identity(1, b"R3 one-run CA", None, 0, now)
            s = self.identity(2, b"R3 server",ca,2 if test_variant=="eku-s" else
                              3 if test_variant=="san" else 4 if test_variant=="no-eku" else
                              5 if test_variant=="wrong-ip" else 1,now)
            c = self.identity(3,b"R3 client",ca,1 if test_variant=="eku-c" else 2,now)
            alt = self.identity(4,b"Test wrong CA",None,0,now) if test_variant in ("ca-c","ca-s") else None
            self.expected = (self.der(c[1]),self.der(s[1]))
            if test_variant=="pin-s":
                self.expected=(self.expected[0],self.expected[0])
            if test_variant=="pin-c":
                self.expected=(self.expected[1],self.expected[1])
            self.make_stream(s,alt if test_variant=="ca-c" else ca,True)
            self.make_stream(None if test_variant=="nocert" else c,alt if test_variant=="ca-s" else ca,False)
        except BaseException:
            self.release()
            raise

    def check(self, limit):
        _need(not self.stop, "CANCEL")
        _deadline(limit)

    def identity(self, serial, name, ca, role, now):
        a=self.a
        self.check(self.deadline)
        kctx=a.EVP_PKEY_CTX_new_from_name(self.lib,b"RSA",_PROP)
        key=_P()
        md=cert=None
        try:
            _need(kctx and a.EVP_PKEY_keygen_init(kctx)>0 and
                  a.EVP_PKEY_CTX_set_rsa_keygen_bits(kctx,3072)>0 and
                  a.EVP_PKEY_keygen(kctx,C.byref(key))>0 and key and
                  a.EVP_PKEY_get_bits(key)==3072,"KEYGEN")
            cert=a.X509_new_ex(self.lib,_PROP)
            _need(cert and a.X509_set_version(cert,2)==1 and
                  a.ASN1_INTEGER_set(a.X509_get_serialNumber(cert),serial)==1 and
                  a.ASN1_TIME_set(a.X509_getm_notBefore(cert),now-60) and
                  a.ASN1_TIME_set(a.X509_getm_notAfter(cert),now+600) and
                  a.X509_set_pubkey(cert,key)==1,"CERT")
            subject=a.X509_get_subject_name(cert)
            _need(subject and a.X509_NAME_add_entry_by_txt(subject,b"CN",0x1000,name,-1,-1,0)==1 and
                  a.X509_set_issuer_name(cert,a.X509_get_subject_name(ca[1]) if ca else subject)==1,
                  "CERT_NAME")
            def ext(nid, text):
                e=a.X509V3_EXT_conf_nid(None,None,nid,text)
                _need(e,"EXTENSION")
                try:
                    _need(a.X509_add_ext(cert,e,-1)==1,"EXTENSION")
                finally:
                    a.X509_EXTENSION_free(e)
            ext(87,b"critical,CA:FALSE" if role else b"critical,CA:TRUE,pathlen:0")
            ext(83,b"critical,digitalSignature" if role else b"critical,keyCertSign,cRLSign")
            if role:
                if role!=4:
                    ext(126,b"clientAuth" if role==2 else b"serverAuth")
                if role in (1,3,4,5):
                    ext(85,b"DNS:127.0.0.1" if role==3 else
                        b"IP:127.0.0.2" if role==5 else b"IP:127.0.0.1")
            md=a.EVP_MD_CTX_new()
            _need(md and a.EVP_DigestSignInit_ex(md,None,b"SHA256",self.lib,_PROP,
                                               ca[0] if ca else key,None)==1 and
                  a.X509_sign_ctx(cert,md)>0,"CERT_SIGN")
            self.check(self.deadline)
            entry=(key,cert)
            self.ids.append(entry)
            key=cert=None
            return entry
        finally:
            a.EVP_MD_CTX_free(md)
            a.EVP_PKEY_CTX_free(kctx)
            a.X509_free(cert)
            a.EVP_PKEY_free(key)

    def make_stream(self, identity, anchor, server):
        a=self.a
        ctx=a.SSL_CTX_new_ex(self.lib,_PROP,a.TLS_method())
        _need(ctx,"TLS_CONTEXT")
        self.contexts.append(ctx)
        flags=(1<<14)|(1<<30)
        _need(a.SSL_CTX_ctrl(ctx,123,_TLS13,None)==1 and
              a.SSL_CTX_ctrl(ctx,124,_TLS13,None)==1 and
              a.SSL_CTX_set_options(ctx,flags)&flags==flags and
              a.SSL_CTX_set_num_tickets(ctx,0)==1 and
              a.SSL_CTX_set_max_early_data(ctx,0)==1 and
              a.X509_STORE_add_cert(a.SSL_CTX_get_cert_store(ctx),anchor[1])==1,
              "TLS_OPTIONS")
        a.SSL_CTX_ctrl(ctx,44,0,None)  # cache OFF
        _need(a.SSL_CTX_ctrl(ctx,45,0,None)==0,"TLS_CACHE")
        a.SSL_CTX_set_verify(ctx,3 if server else 1,None)
        if identity:
            _need(a.SSL_CTX_use_certificate(ctx,identity[1])==1 and
                  a.SSL_CTX_use_PrivateKey(ctx,identity[0])==1 and
                  a.SSL_CTX_check_private_key(ctx)==1,"TLS_IDENTITY")
        ssl=a.SSL_new(ctx)
        _need(ssl,"TLS_STREAM")
        self.streams.append(ssl)
        rb=a.BIO_new(a.BIO_s_mem())
        _need(rb,"MEMORY_BIO")
        a.SSL_set0_rbio(ssl,rb)
        wb=a.BIO_new(a.BIO_s_mem())
        _need(wb,"MEMORY_BIO")
        a.SSL_set0_wbio(ssl,wb)
        self.bio.append((rb,wb))
        if server:
            a.SSL_set_accept_state(ssl)
        else:
            _need(a.X509_VERIFY_PARAM_set1_ip_asc(a.SSL_get0_param(ssl),_IP)==1,"TLS_IP")
            a.SSL_set_connect_state(ssl)

    def der(self, cert):
        a=self.a
        n=a.i2d_X509(cert,None)
        _need(0<n<=65536,"PUBLIC_DER")
        buf=C.create_string_buffer(n)
        p=_P(C.addressof(buf))
        _need(a.i2d_X509(cert,C.byref(p))==n,"PUBLIC_DER")
        return bytes(buf.raw)

    def peer(self, side):
        a=self.a
        ssl=self.streams[side]
        p=a.SSL_get0_peer_certificate(ssl)
        _need(p and a.SSL_get_verify_result(ssl)==0 and a.SSL_session_reused(ssl)==0,"TLS_CHAIN")
        eku=a.X509_get_ext_d2i(p,126,None,None)
        try:
            _need(eku and a.OPENSSL_sk_num(eku)==1 and
                  a.OBJ_obj2nid(a.OPENSSL_sk_value(eku,0))==(130 if side==0 else 129),
                  "TLS_EKU")
        finally:
            a.EXTENDED_KEY_USAGE_free(eku)
        if side:
            _need(a.X509_check_ip_asc(p,_IP,0)==1,"TLS_IP")
        else:
            _need(a.X509_get_ext_by_NID(p,85,-1)==-1,"TLS_CLIENT_SAN")
        x=self.der(p)
        y=self.expected[side]
        _need(len(x)==len(y) and a.CRYPTO_memcmp(x,y,len(x))==0,"TLS_PUBLIC_PIN")

    def take_wire(self, side):
        a=self.a
        w=self.bio[side][1]
        n=min(a.BIO_ctrl_pending(w),16384)
        if not n:
            return b""
        b=C.create_string_buffer(n)
        actual=a.BIO_read(w,b,n)
        _need(actual==n,"BIO_READ")
        return b.raw

    def give_wire(self, side, data):
        if data:
            _need(len(data)<=16384 and
                  self.a.BIO_write(self.bio[side][0],data,len(data))==len(data),"BIO_WRITE")

    def tls_error(self, side, rc):
        _need(self.a.SSL_get_error(self.streams[side],rc) in (2,3),"TLS_FAILED")

    def hello(self, relay, limit):
        _need(not self.handshake_started,"TLS_ALREADY_STARTED")
        self.handshake_started=True
        _deadline(limit,self.deadline)
        finished=[False,False]
        for _ in range(256):
            self.check(limit)
            for side in (1,0):
                if not finished[side]:
                    self.a.ERR_clear_error()
                    rc=self.a.SSL_do_handshake(self.streams[side])
                    if rc==1:
                        finished[side]=True
                    else:
                        self.tls_error(side,rc)
            relay.step(self,limit,not all(finished))
            if all(finished):
                self.peer(0)
                self.peer(1)
                self.check(limit)
                self.ready=True
                return
        raise PairError("TLS_PROGRESS")

    def transfer(self, relay, from_client, payload, limit):
        # True is the one initial authenticated request; False is the one reply.
        # Errors consume/close the live capability, not a new attempt.
        try:
            _need(self.ready and self.phase<2 and type(from_client) is bool and
                  from_client==(self.phase==0),"FRAME_ORDER")
            _need(type(payload) is bytes and len(payload)>0,"FRAME_TYPE")
            if self.phase==0:
                _need(type(limit) is float and limit==self.deadline,"AUTH_DEADLINE_MISMATCH")
            bound=self.deadline if self.phase==0 else None
            self.phase+=1
            self.check(_deadline(limit,bound))
            return self.exchange(relay,from_client,payload,limit)
        except BaseException:
            self.ready=False
            self.stop=True
            raise

    def exchange(self, relay, from_client, payload, limit):
        source=int(from_client)
        dest=1-source
        a=self.a
        output=bytearray()
        for offset in range(0,len(payload),8192):
            part=payload[offset:offset+8192]
            written=C.c_size_t()
            for _ in range(256):
                self.check(limit)
                a.ERR_clear_error()
                rc=a.SSL_write_ex(self.streams[source],part,len(part),C.byref(written))
                if rc!=1:
                    self.tls_error(source,rc)
                relay.step(self,limit,rc!=1)
                if rc==1:
                    _need(written.value==len(part),"TLS_WRITE_SIZE")
                    break
            else:
                raise PairError("TLS_WRITE_PROGRESS")
            left=len(part)
            while left:
                self.check(limit)
                buf=C.create_string_buffer(left)
                n=C.c_size_t()
                a.ERR_clear_error()
                rc=a.SSL_read_ex(self.streams[dest],buf,left,C.byref(n))
                if rc==1:
                    _need(0<n.value<=left,"TLS_READ_SIZE")
                    output.extend(buf.raw[:n.value])
                    left-=n.value
                else:
                    self.tls_error(dest,rc)
                    relay.step(self,limit,True)
            _need(a.SSL_pending(self.streams[dest])==0,"TLS_EXTRA_PLAINTEXT")
        self.check(limit)
        return bytes(output)

    def shutdown(self, relay, limit):
        _need(self.ready and self.phase==2,"TLS_INCOMPLETE")
        self.ready=False
        done=[False,False]
        for _ in range(256):
            self.check(limit)
            for side in (0,1):
                if not done[side]:
                    self.a.ERR_clear_error()
                    rc=self.a.SSL_shutdown(self.streams[side])
                    if rc==1:
                        done[side]=True
                    elif rc<0:
                        self.tls_error(side,rc)
            relay.step(self,limit,not all(done))
            if all(done):
                _need(all(self.a.SSL_get_shutdown(p)&3==3 for p in self.streams),"TLS_CLOSE")
                return
        raise PairError("TLS_CLOSE_PROGRESS")

    def release(self):
        a=self.a
        for s in reversed(self.streams):
            a.SSL_free(s)
        for ctx in reversed(self.contexts):
            a.SSL_CTX_free(ctx)
        for key, cert in reversed(self.ids):
            a.X509_free(cert)
            a.EVP_PKEY_free(key)
        self.streams.clear()
        self.contexts.clear()
        self.ids.clear()
        self.bio.clear()
        if self.provider:
            a.OSSL_PROVIDER_unload(self.provider)
            self.provider=None
        if self.lib:
            a.OSSL_LIB_CTX_free(self.lib)
            self.lib=None

class _MemoryRelay:
    def step(self, core, limit, wait):
        core.check(limit)
        for side in (0,1):
            core.give_wire(1-side,core.take_wire(side))

class _SocketRelay:
    def __init__(self, sockets):
        import select
        self.select=select.select
        self.sockets=sockets
        self.pending=[b"",b""]
    def step(self, core, limit, wait):
        core.check(limit)
        for i in (0,1):
            if not self.pending[i]:
                self.pending[i]=core.take_wire(i)
        timeout=min(0.05,max(0.0,limit-time.monotonic())) if wait else 0
        r,w,bad=self.select(self.sockets,
            [s for i,s in enumerate(self.sockets) if self.pending[i]],
            self.sockets,timeout)
        _need(not bad,"SOCKET_EXCEPTION")
        for i,s in enumerate(self.sockets):
            if s in w and self.pending[i]:
                core.check(limit)
                try:
                    n=s.send(self.pending[i])
                except BlockingIOError:
                    n=None
                if n is not None:
                    _need(0<n<=len(self.pending[i]),"SOCKET_WRITE")
                    self.pending[i]=self.pending[i][n:]
            if s in r:
                core.check(limit)
                try:
                    received=s.recv(16384)
                except BlockingIOError:
                    continue
                _need(received,"SOCKET_EOF")
                core.give_wire(i,received)
        core.check(limit)

import _thread
import weakref
_OPEN_GUARD = _thread.allocate_lock()
_USED = weakref.WeakSet()

def _pair_identity(accepted, client):
    import socket
    _need(type(accepted) is socket.socket and type(client) is socket.socket and
          accepted is not client and accepted.fileno()>=0 and client.fileno()>=0 and
          accepted.fileno()!=client.fileno(), "PAIR_SOCKETS")
    for s in (accepted,client):
        _need(s.family==socket.AF_INET and
              s.getsockopt(socket.SOL_SOCKET,socket.SO_TYPE)==socket.SOCK_STREAM,
              "PAIR_FAMILY")
    a,b,c,d=accepted.getsockname(),accepted.getpeername(),client.getsockname(),client.getpeername()
    for addr in (a,b,c,d):
        _need(type(addr) is tuple and len(addr)==2 and addr[0]=="127.0.0.1" and
              type(addr[1]) is int and 0<addr[1]<65536,"PAIR_ENDPOINT")
    _need(a==d and b==c and a!=b,"PAIR_REVERSE_ENDPOINTS")
    return a,b

class _Pair:
    def __init__(self, accepted, client, deadline):
        self.sockets=(accepted,client)
        self.deadline=_deadline(deadline)
        self.close_deadline=self.deadline
        self.owner=_thread.get_ident()
        self.used=self.failed=self.done=self.cancelled=False
        self.core=self.relay=None
        self.modes=[]

    def thread(self):
        _need(_thread.get_ident()==self.owner,"PAIR_OWNER_THREAD")

    def __enter__(self):
        self.thread()
        _need(not self.used,"PAIR_ALREADY_USED")
        self.used=True
        _deadline(self.deadline)
        identities=_pair_identity(*self.sockets)
        with _OPEN_GUARD:
            _need(all(s not in _USED for s in self.sockets),"SOCKET_ALREADY_USED")
            for s in self.sockets:
                _USED.add(s)
        try:
            self.core=_Core(_get_api(),self.deadline)
            _need(_pair_identity(*self.sockets)==identities,"PAIR_CHANGED")
            for s in self.sockets:
                old=s.gettimeout()
                self.modes.append((s,old))
                s.setblocking(False)
            self.relay=_SocketRelay(self.sockets)
            if self.cancelled:
                self.core.stop=True
            self.core.hello(self.relay,self.deadline)
            return self
        except BaseException:
            self.failed=True
            self.restore()
            raise

    def cancel(self):
        # Flag-only. Caller owns cancellation/Job, sockets and underlying stop authority.
        self.cancelled=True
        core=self.core
        if core:
            core.stop=True

    def transfer(self, from_client, payload, deadline):
        self.thread()
        _need(self.core is not None and not self.failed and not self.done,"PAIR_NOT_READY")
        try:
            value=self.core.transfer(self.relay,from_client,payload,deadline)
            self.close_deadline=deadline
            return value
        except BaseException:
            self.failed=True
            raise

    def restore(self):
        self.done=True
        try:
            if self.core:
                self.core.release()
        finally:
            self.core=None
            failed=False
            for s,mode in reversed(self.modes):
                try:
                    # Original sockets remain owned and open in the caller.
                    s.settimeout(mode)
                except Exception:
                    failed=True
            self.modes.clear()
            _need(not failed,"SOCKET_MODE_RESTORE")

    def __exit__(self, typ, value, tb):
        self.thread()
        try:
            if typ is None and not self.failed and not self.cancelled and self.core:
                self.core.shutdown(self.relay,self.close_deadline)
        finally:
            self.restore()
        return False

def open_pair(accepted, client, deadline):
    """Original, exclusive connected IPv4 loopback sockets, absolute monotonic float.
    Only this TLS state is owned. Caller retains socket and process/Job authority.
    """
    _need(sys.platform=="win32","WINDOWS_ONLY")
    return _Pair(accepted,client,deadline)

def _cloud_selftest():
    """Linux-only development suite: ctypes OpenSSL memory BIOs, no socket imports."""
    _need(sys.platform=="linux","CLOUD_ONLY")
    _env_check()
    a=_Api(C.CDLL("/lib/x86_64-linux-gnu/libcrypto.so.3"),
           C.CDLL("/lib/x86_64-linux-gnu/libssl.so.3"),False)
    class CancellingRelay(_MemoryRelay):
        def step(self, core, limit, wait):
            super().step(core,limit,wait)
            core.stop=True
    for case in (None,"ca-s","ca-c","eku-s","eku-c","no-eku","san","wrong-ip","pin-s","pin-c",
                 "nocert","cancel","cancel-during","deadline"):
        deadline=time.monotonic()+20.0
        core=_Core(a,deadline,case)
        relay=CancellingRelay() if case=="cancel-during" else _MemoryRelay()
        try:
            if case=="cancel":
                core.stop=True
            if case=="deadline":
                deadline=time.monotonic()-1.0
            core.hello(relay,deadline)
            _need(case is None,"NEGATIVE_UNEXPECTED_PASS")
            p=b"fixture\x00binary"*1700
            _need(core.transfer(relay,True,p,deadline)==p,"RECEIVE_CLIENT_TO_SERVER")
            p=b"reply\x00bytes"
            _need(core.transfer(relay,False,p,deadline)==p,"RECEIVE_SERVER_TO_CLIENT")
            core.shutdown(relay,deadline)
        except PairError as e:
            expected={"ca-s":"TLS_FAILED","ca-c":"TLS_FAILED","eku-s":"TLS_FAILED",
                      "eku-c":"TLS_FAILED","no-eku":"TLS_EKU","san":"TLS_FAILED",
                      "pin-s":"TLS_PUBLIC_PIN","pin-c":"TLS_PUBLIC_PIN",
                      "nocert":"TLS_FAILED","cancel":"CANCEL","cancel-during":"CANCEL",
                      "wrong-ip":"TLS_FAILED","deadline":"DEADLINE"}
            _need(case in expected and e.args==(expected[case],),"SELFTEST_RESULT")
        finally:
            try:
                core.hello(relay,time.monotonic()+1.0)
                raise PairError("REENTERED")
            except PairError as e:
                _need(e.args==("TLS_ALREADY_STARTED",),"SELFTEST_REUSE")
            core.release()
        print("PASS",case or "both-directions/close-notify")
    # These tests shorten only the first-stage bound after non-network credential
    # setup. The real production call starts it before setup and never reassigns it.
    for case in ("fresh-reverse","expired-reverse","wrong-order","duplicate-first","duplicate-second"):
        setup=time.monotonic()+20.0
        with_core=_Core(a,setup)
        relay=_MemoryRelay()
        try:
            auth=time.monotonic()+0.5
            with_core.deadline=auth
            with_core.hello(relay,auth)
            if case=="wrong-order":
                with_core.transfer(relay,False,b"bad first",time.monotonic()+1.0)
                raise PairError("NEGATIVE_UNEXPECTED_PASS")
            _need(with_core.transfer(relay,True,b"fixture request",auth)==b"fixture request","FIRST")
            if case=="duplicate-first":
                with_core.transfer(relay,True,b"bad repeat",auth)
                raise PairError("NEGATIVE_UNEXPECTED_PASS")
            if case in ("fresh-reverse","expired-reverse"):
                while time.monotonic()<auth:
                    time.sleep(0.005)
                _need(time.monotonic()>=auth,"AUTH_TEST_CLOCK")
            reverse=time.monotonic()-0.01 if case=="expired-reverse" else time.monotonic()+2.0
            _need(with_core.transfer(relay,False,b"fixture reply",reverse)==b"fixture reply","REPLY")
            if case=="duplicate-second":
                with_core.transfer(relay,False,b"bad repeat",reverse)
                raise PairError("NEGATIVE_UNEXPECTED_PASS")
            with_core.shutdown(relay,reverse)
        except PairError as e:
            expected={"expired-reverse":"DEADLINE","wrong-order":"FRAME_ORDER",
                      "duplicate-first":"FRAME_ORDER","duplicate-second":"FRAME_ORDER"}
            _need(case in expected and e.args==(expected[case],),"SELFTEST_PHASE")
        finally:
            with_core.release()
        print("PASS",case)
    print("Cloud OpenSSL",a.OpenSSL_version(0).decode("ascii"))
