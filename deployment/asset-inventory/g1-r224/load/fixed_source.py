"""One fixed, read-only GPU and final candidate PLE volume acquisition."""
import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
import hashlib
import msvcrt
import os
from pathlib import Path

import assembly
from nvml_identity import identity

CANDIDATE="8c2491d198583b536013593c477e93decb1f5ccf48cb088ab5f2201c478f551e"
SOURCES="e2a282632cbe48e770d7993bd1bf1691b01f55dc9bdecebe7ed083254f8d2d1d"
GPU_RECORD="df2f92a8cc55919010fd1d7ead8b8c5188d5fa54b1dbe6c07d8cb8e487abb850"
VOLUME_RECORD="6bf8dba984521e6f793b4ab4a1bf61d901203b2f31b8f8552b0d44f7a7b49c0f"

def final_ple(candidate,records):
    argv=candidate["argv_projection"]
    if argv.count("--ple-gguf")!=1 or argv.count("--ple-io")!=1 or argv[-2:]!=["--ple-io","direct"]:
        raise ValueError("FINAL_PLE_ARGV")
    index=argv.index("--ple-gguf")
    if index+1>=len(argv):
        raise ValueError("FINAL_PLE_ARGV")
    path=Path(argv[index+1])
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("FINAL_PLE_ARGV")
    matching=[r for r in records["source_results"] if Path(r["source_path"])==path]
    if len(matching)!=1:
        raise ValueError("FINAL_PLE_SOURCE_PIN")
    return path,matching[0]["size_bytes"]

def matching_volume(drive,root,guid,expected):
    if root.upper()!=drive.upper()+chr(92):
        raise ValueError("PLE_VOLUME_MOUNT")
    if hashlib.sha256(guid.upper().encode()).hexdigest()!=expected:
        raise ValueError("PLE_VOLUME_FINGERPRINT")

def volume(path,expected):
    k=c.WinDLL("kernel32",winmode=0x800)
    k.GetVolumePathNameW.argtypes=[w.LPCWSTR,w.LPWSTR,w.DWORD]
    k.GetVolumeNameForVolumeMountPointW.argtypes=[w.LPCWSTR,w.LPWSTR,w.DWORD]
    mount,guid=c.create_unicode_buffer(1024),c.create_unicode_buffer(1024)
    if not k.GetVolumePathNameW(str(path),mount,len(mount)) or not k.GetVolumeNameForVolumeMountPointW(mount.value,guid,len(guid)):
        raise OSError("PLE_VOLUME_QUERY")
    matching_volume(path.drive,mount.value,guid.value,expected)

@contextmanager
def retain_metadata(path):
    before=assembly.metadata(path)
    k=c.WinDLL("kernel32",winmode=0x800,use_last_error=True)
    opening=k.CreateFileW
    opening.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD,c.c_void_p,w.DWORD,w.DWORD,w.HANDLE]
    opening.restype=w.HANDLE
    handle=opening(str(path),0x80,1, None,3,0x00200000,None)
    if handle==c.c_void_p(-1).value:
        raise OSError("PLE_METADATA_OPEN")
    try:
        fd=msvcrt.open_osfhandle(handle,os.O_RDONLY|os.O_BINARY)
    except BaseException:
        k.CloseHandle.argtypes=[w.HANDLE]
        k.CloseHandle(handle)
        raise
    with os.fdopen(fd,"rb") as stream:
        start=os.fstat(fd)
        if identity(start)!=identity(before):
            raise ValueError("PLE_FILE_IDENTITY")
        yield start
        if identity(os.fstat(fd))!=identity(start) or identity(assembly.metadata(path))!=identity(start):
            raise ValueError("PLE_FILE_CHANGED")

_ACQUIRED = object()

class BoundSource:
    def __init__(self, hardware,path,token,size,expected,acquired):
        if acquired is not _ACQUIRED:
            raise ValueError("RESOURCE_SOURCE_UNBOUND")
        self.hardware,self.path,self.token,self.size,self.expected=hardware,path,token,size,expected
        self.active=True

    def verify(self):
        if not self.active:
            raise ValueError("RESOURCE_SOURCE_CLOSED")
        current=assembly.metadata(self.path)
        if identity(current)!=identity(self.token) or current.st_size!=self.size:
            raise ValueError("PLE_FILE_CHANGED")
        volume(self.path,self.expected)
        self.hardware.verify_gpu()

@contextmanager
def fixed_source():
    inp=assembly.pre.pinned
    gpu=inp(assembly.INV/"47-r2/gpu.log",GPU_RECORD)
    disk=inp(assembly.INV/"r180/volume.log",VOLUME_RECORD)
    path,size=final_ple(inp(assembly.INV/"g1-r224/projection.json",CANDIDATE),
                        inp(assembly.INV/"r180/sources.json",SOURCES))
    with retain_metadata(path) as token:
        if token.st_size!=size:
            raise ValueError("PLE_SIZE_DRIFT")
        expected=disk["volume_guid_sha256"]
        volume(path,expected)
        hardware=assembly.new_hardware(None,path.drive,gpu_fingerprint=gpu["gpu_uuid_sha256"])
        source=BoundSource(hardware,path,token,size,expected,_ACQUIRED)
        try:
            source.verify()
            yield source
        finally:
            source.active=False
            hardware.close()


def read_passive(source):
    if type(source) is not BoundSource:
        raise ValueError("RESOURCE_SOURCE_UNBOUND")
    source.verify()
    reading=assembly.resource_reader(source.hardware,process=None)
    source.verify()
    return reading
