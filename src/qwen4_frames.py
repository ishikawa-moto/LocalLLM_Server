"""Validate one Engine response. Does not infer token identity or quality from counts."""
import re,math
from hashlib import sha256
def require(ok,why):
    if not ok:raise ValueError(why)
def uint(value):
    require(re.fullmatch(rb'[0-9]{1,19}',value),'COUNT')
    return int(value)
def metric(value):
    require(re.fullmatch(rb'[0-9]{1,19}(?:\.[0-9]{1,9})?',value) and math.isfinite(float(value)),'METRIC')
def receive(lines,*,n,limit,vocab,prefix_limit):
    require(all(type(x)is int for x in (n,limit,vocab,prefix_limit)) and 0<=prefix_limit<=n and 0<n and 0<limit<=4096 and n+limit+8<=131072,'BUDGET')
    phase=0
    tokens=[]
    digest=sha256()
    for raw in lines:
        require(type(raw)is bytes and len(raw)<=4096 and re.fullmatch(rb'[!-~][ -~]*\r?\n',raw),'FRAME')
        digest.update(raw)
        f=raw.split()
        if phase==0:
            require(len(f)==2 and f[0]==b'RESUME','RESUME')
            reused=uint(f[1])
            require(reused<=prefix_limit,'PREFIX')
            phase=1
            progress=-1
        elif phase==1 and f[0]==b'PP':
            require(len(f)==5 and uint(f[2])==n and progress<uint(f[1])<=n,'PP')
            progress=uint(f[1])
            metric(f[3]);metric(f[4])
        elif phase==1:
            require(len(f)==2 and f[0]==b'REUSED' and uint(f[1])==reused,'REUSED')
            phase=2
        elif phase==2 and f[0]==b'T':
            require(len(f)==2 and len(tokens)<limit and uint(f[1])<vocab,'TOKEN')
            tokens.append(uint(f[1]))
        elif phase==2:
            require(f[0]==b'DONE' and len(f) in (18,23),'DONE')
            require(uint(f[1])==len(tokens) and uint(f[2])==n and uint(f[8])==reused,'COUNTS')
            for i in (3,4,13):metric(f[i])
            for i in range(6,len(f)-2):
                if i!=13:uint(f[i])
            require(re.fullmatch(rb'chunk=\d{1,19} experts_streamed=\d{1,19}',b' '.join(f[-2:])),'TAIL')
            reason=f[5].decode('ascii')
            read=uint(f[14])
            require(read<=n-reused and (reason=='cancel' or read==n-reused),'READ')
            phase=3
        else:raise ValueError('EXTRA')
    require(phase==3,'INCOMPLETE')
    return dict(tokens=tuple(tokens),reused=reused,read=read,reason=reason,normal=bool(tokens) and reason=='stop',frames_sha256=digest.hexdigest())
