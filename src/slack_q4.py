"""Restricted publisher process. No browser API, ordinary conversation history or legacy start."""
import contextlib,hashlib,http.client,json,math,threading,time,uuid
from qwen4_chat import render,CONTEXT,SLACK,MODEL,ROUTE,parse_stream
from slack_gateway import Lease,Deferred,SlackService,require
import startup_gate

class Turn:
    def __init__(self,lease,deadline,rid,cid,transport):
        self.lease,self.deadline,self.id,self.cid=lease,deadline,rid,cid
        self.metadata={}
        self.transport=transport
        self.lock=threading.Lock()
        self.sent=self.aborted=False

    def check(self):
        self.lease.check()
        if time.monotonic()>=self.deadline:
            raise TimeoutError()

    def begin(self):
        with self.lock:
            self.check()
            if self.sent or self.aborted: raise InterruptedError()
            self.sent=True

    def abort(self):
        with self.lock:
            if self.aborted:return
            self.aborted=True
            if not self.sent:return
        try:
            with contextlib.closing(self.transport.connect('gateway',3)) as conn:
                conn.request('POST',ROUTE+'/restricted/cancel',json.dumps(dict(request_id=self.id)).encode(),
                             {'Content-Type':'application/json','X-LocalBrain-Data-Class':'slack_restricted'})
                with contextlib.closing(conn.getresponse()) as r:r.read(256)
        except Exception:
            pass # No second request. Cancellation does not establish quiescence.

class Controller:
    def __init__(self,audit):
        self.busy=threading.Lock()
        self.audit=audit
    @contextlib.contextmanager
    def background_job(self,priority):
        if not self.busy.acquire(False):raise Deferred()
        try:yield Lease(priority)
        finally:self.busy.release()

class Model:
    def __init__(self,transport,codec,publisher):
        require(publisher is not None)
        self.transport,self.codec,self.publisher=transport,codec,publisher
    def restricted(self,messages,limit,timeout,lease,request,session,action,index):
        require(math.isfinite(timeout) and 0<timeout<=1800)
        def opaque(*values):
            name=hashlib.sha256('\0'.join(('localbrain/slack/v1',*values)).encode()).digest()
            return str(uuid.UUID(bytes=name[:16],version=5))
        end=time.monotonic()+timeout
        job=Turn(lease,end,opaque('request',request,action,str(index)),opaque('session',session),self.transport)
        lease.register(job)
        job.check()
        if action=='review':
            messages=[dict(role='system',content='Restricted local review only. No tools or external actions.'),*messages]
        require([m['role'] for m in messages]==['system','user'])
        ids=tuple(render(self.codec,messages))
        require(0<len(ids)<=CONTEXT-SLACK-limit and 1<=limit<=1024)
        digest=hashlib.sha256(b''.join(i.to_bytes(4,'little') for i in ids)).hexdigest()
        data=dict(model=MODEL,messages=messages,max_tokens=limit,stream=True,
                  stream_options=dict(include_usage=True),chat_template_kwargs=dict(enable_thinking=True,preserve_thinking=True))
        headers={'Content-Type':'application/json','X-LocalBrain-Data-Class':'slack_restricted',
                 'X-LocalBrain-Request-Id':job.id,'X-LocalBrain-Session-Id':job.cid,'X-LocalBrain-Prompt-SHA256':digest}
        job.check()
        try:
            with contextlib.closing(self.transport.connect('gateway',end-time.monotonic())) as conn:
                job.check()
                self.publisher.publish(job,ids,limit)
                job.begin()
                conn.request('POST',ROUTE+'/restricted/completions',json.dumps(data,ensure_ascii=False).encode(),headers)
                with contextlib.closing(conn.getresponse()) as response:
                    if response.status!=200 or response.getheader('Content-Type','').split(';')[0]!='text/event-stream':
                        raise RuntimeError('unconfirmed')
                    result=''.join(parse_stream(response,job,end,len(ids),limit))
                    job.check()
                    return result
        except Exception:
            job.abort()
            raise

def build(root,transport,codec,publisher,client_ip,owner,resource_status,audit):
    require(callable(resource_status) and callable(audit))
    service=SlackService.from_root(root,Controller(audit),Model(transport,codec,publisher),
                                   client_ip,owner,resource_status)
    service.policy=dict(service.policy,model_cold_start=False)
    return service
