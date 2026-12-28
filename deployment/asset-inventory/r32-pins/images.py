"""Offline diagnostic image set. Origin R19/R20, held through owner cleanup."""
from pathlib import Path
from hashlib import sha256, file_digest
import os, stat
ARCHIVE_LOG='bddf6245f38a5785cc4d649e15cb52b836c0a64edd8cc342b9d3c170b49f024b'
FEED_RESULT='52cab569f75ba86c00fff56bf9e131571c89418cc3bb69e37cf2d9af4ad0a70e'
ZIP='31a75738cb7ec5e8c2d9c4a82d8bbfa553a66edc0e58296b18787b66cbb78fde'

def entries(inv):
    raw=(inv/'r19/archive.log').read_bytes()
    proof=(inv/'r20-origin/result.json').read_bytes()
    if sha256(raw).hexdigest()!=ARCHIVE_LOG or sha256(proof).hexdigest()!=FEED_RESULT or ZIP.encode() not in proof:
        raise ValueError("ORIGIN")
    items={}
    for row in raw.decode('utf-8-sig').splitlines():
        if row.startswith('member '):
            _,key,h,n=row.split()
            items[key]=(h,int(n))
    if len(items)!=4: raise ValueError("COUNT")
    return items

class HeldImages:
    def __init__(self,stack,wiring):
        self.r3=wiring.r3
        inv=Path(__file__).absolute().parent.parent
        self.parent=inv.parent/'components/control/0.1.82-windows-x86_64/python/python.exe'
        self.child=inv.parent/'control/python/python.exe'
        if self.parent!=wiring.PARENT_PYTHON or self.child!=self.r3.PYTHON:
            raise ValueError("DISTRIBUTION")
        manifest=entries(inv)
        self.refs=[]
        for exe in (self.parent,self.child):
            for key,(digest,n) in manifest.items():
                path=exe.parent.parent/key
                if exe==self.parent and path.parent!=exe.parent:continue
                f=stack.enter_context(self.r3.locked_file(path))
                self.refs.append((path,f,digest,n))
        self.check()
        self.child_paths=tuple(path for path,_,_,_ in self.refs if self.child.parent in path.parents)
        self.parent_paths=(self.parent,self.parent.with_name('python312.dll'))
        if len(self.child_paths)!=4 or len(self.refs)!=6: raise ValueError("IMAGE_COUNT")

    def check(self):
        for path,f,digest,n in self.refs:
            self.r3.plain_path(path)
            st=os.fstat(f.fileno())
            if not (stat.S_ISREG(st.st_mode) and st.st_size==n
                    and os.path.samestat(st,path.stat())):
                raise ValueError("IMAGE_ID")
            f.seek(0)
            if file_digest(f,'sha256').hexdigest()!=digest or not os.path.samestat(st,path.stat()):
                raise ValueError("IMAGE_SHA")
        return True

