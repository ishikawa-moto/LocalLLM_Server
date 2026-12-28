"""Authenticated restricted LAN dispatch. No sockets are opened on import."""
import ssl
from control_gateway import Handler,ROOT,CONFIG,APPROVAL_OWNER,TLS,LOOPBACK,site_value
from chat_ocr import Mailbox
from ingress import SlackIngress
import startup_gate

class RestrictedFront(Handler):
    timeout=15
    def do_GET(self):
        return self.dispatch_restricted()
    def do_POST(self):
        return self.dispatch_restricted()
    def dispatch_restricted(self):
        if not self.allowed():return self.send_json(403,{'error':'denied'})
        if self.command=='GET' and self.path=='/v4/front/activity':
            return activity(self)
        if not startup_gate.opened():return self.send_json(503,{'error':'activation_held'})
        if self.path.startswith('/v1/slack/'):
            if getattr(self.server,'dedicated_slack',False):
                return self.send_json(403,{'error':'local_only'})
            if self.path in ('/v1/slack/status','/v1/slack/cancel','/v1/slack/capabilities'):
                with self.server.ingress.admission.settle() as allowed:
                    if not allowed:return self.send_json(503,{'error':'held'})
                    return self.server.ingress.route(self)
            return self.server.ingress.route(self)
        if self.path.startswith('/v1/chat-ocr/'):
            if self.headers.get_all('X-LocalBrain-Data-Class',[]):
                return self.send_json(403,{'error':'wrong_class'})
            if self.command=='GET' and self.path=='/v1/chat-ocr/readiness':
                return self.ocr_readiness()
            if self.path in ('/v1/chat-ocr/next','/v1/chat-ocr/update') and len(
                    self.headers.get_all('X-LocalBrain-Approval-Owner',[]))!=1:
                return self.send_json(403,{'error':'identity'})
            admission=self.server.ingress.admission
            finishing=self.path in ('/v1/chat-ocr/update','/v1/chat-ocr/status','/v1/chat-ocr/cancel')
            with (admission.settle() if finishing else admission.enter()) as allowed:
                if not allowed:return self.send_json(503,{'error':'held'})
                return self.chat_ocr_request()
        if self.headers.get_all('X-LocalBrain-Data-Class',[]):
            return self.send_json(403,{'error':'wrong_class'})
        if self.path.startswith('/v1/control/') or self.path in ('/health','/control/status'):
            return control(self)
        if self.path in ('/v1/chat/completions','/v1/model/chat/completions','/v1/models','/models'):
            with self.server.ingress.admission.enter() as allowed:
                if not allowed:return self.send_json(503,{'error':'held'})
                return editor(self)
        if self.path.startswith(('/v1/brain/','/brain/')):
            with self.server.ingress.admission.enter() as allowed:
                if not allowed:return self.send_json(503,{'error':'held'})
                if self.command=='GET' and self.path=='/v1/brain/status':
                    from control_gateway import site_port
                    return self.proxy_internal(site_port('brain'),'/health',model=False,body=b'')
                if self.command=='POST':
                    if any(len(self.headers.get_all(h,[]))>1 for h in (
                            'Content-Length','X-LocalBrain-Approval-Owner','X-LocalBrain-Request-Id')):
                        return self.send_json(400,{'error':'ambiguous_headers'})
                    return self.brain_request()
        return self.send_json(404,{'error':'not_found'})

def compose(server,transport,codec,publisher,audit):
    # Called during held initialization before server activation.
    if server.RequestHandlerClass is not RestrictedFront or not startup_gate.qwen4_bound():
        raise ValueError('binding')
    peer=site_value('client_address','localbrain-client',ROOT)
    if peer not in CONFIG.allowed_ips:raise ValueError('host')
    def ready():
        from qwen4_chat import MODEL,CONTEXT
        d=transport.request('gateway','/v4/qwen4/health',timeout=3)
        return dict(accepting_jobs=d.get('model')==MODEL and d.get('context')==CONTEXT
            and d.get('ready_for_request') is True and d.get('model_loaded') is False)
    admission=startup_gate.Admission('front')
    box=Mailbox.from_root(ROOT,peer,APPROVAL_OWNER)
    if box is None:
        raise ValueError('disabled')
    receiver=startup_gate.qwen4_slack_receiver()
    slack_ip,slack_owner=peer,APPROVAL_OWNER
    if receiver is not None:
        slack_owner,slack_pin=receiver
        if LOOPBACK not in CONFIG.allowed_ips or slack_owner!=APPROVAL_OWNER or slack_pin in (box.host_pin,box.chat_pin):
            raise ValueError('slack_receiver_identity')
        slack_ip=LOOPBACK
    ingress=SlackIngress(ROOT,transport,codec,publisher,slack_ip,slack_owner,ready,audit,admission)
    if ingress.service.policy.get('enabled') is not True:
        raise ValueError('disabled')
    if box.host_pin!=ingress.service.policy.get('host_certificate_sha256'):
        raise ValueError('host_pin')
    if receiver is not None:
        ingress.service.policy['host_certificate_sha256']=slack_pin
    context=ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(TLS/'server.pem',TLS/'server-key.pem')
    context.load_verify_locations(TLS/'ca.pem')
    context.verify_mode=ssl.CERT_REQUIRED
    server.dedicated_slack = receiver is not None
    server.editor=(transport,codec,publisher,box.host_pin)
    server.ingress=ingress
    server.slack_service=ingress.service
    server.chat_ocr_service=box
    server.socket=context.wrap_socket(server.socket,server_side=True,do_handshake_on_connect=False)

from http.server import BaseHTTPRequestHandler

class SlackOnly(BaseHTTPRequestHandler):
    timeout=15
    allowed=Handler.allowed
    send_json=Handler.send_json
    def log_message(self,*args):pass
    def do_POST(self):
        if self.client_address[0]!=LOOPBACK or not self.path.startswith('/v1/slack/'):
            return self.send_json(403,{'error':'restricted'})
        return self.server.ingress.route(self)
    do_GET=do_POST

def activate_local(local, ingress, authority_der, server_tls):
    if (local.server_address!=(LOOPBACK,28444) or local.RequestHandlerClass is not SlackOnly
            or ingress.ip!=LOOPBACK or not authority_der):
        raise ValueError('local_binding')
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version=ssl.TLSVersion.TLSv1_2
    context.verify_mode=ssl.CERT_REQUIRED
    context.load_verify_locations(cadata=authority_der)
    context.load_cert_chain(server_tls/'server.pem',server_tls/'server-key.pem')
    local.ingress=ingress
    local.slack_service=ingress.service
    local.socket=context.wrap_socket(local.socket,server_side=True,do_handshake_on_connect=False)
    local.server_bind()
    local.server_activate()

def serve(codec,publisher):
    import threading,os,socket
    from http.server import ThreadingHTTPServer
    from chat_service import DEFAULTS,Upstream
    from control_gateway import audit,ANY_ADDRESS
    # Only a separate standard-user signing process may enter here.
    if CONFIG.port!=8443 or not startup_gate.qwen4_bound():
        raise ValueError('port')
    import json
    cfg=json.loads((ROOT/'config/chat.json').read_text(encoding='utf8'))
    transport=Upstream(ROOT,dict(DEFAULTS,tls_server_name=cfg.get('tls_server_name',DEFAULTS['tls_server_name'])))
    class Server(ThreadingHTTPServer):
        daemon_threads=False
        allow_reuse_address=False
        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            super().server_bind()
    with Server((ANY_ADDRESS,CONFIG.port),RestrictedFront,bind_and_activate=False) as server:
        compose(server,transport,codec,publisher,audit)
        server.server_bind()
        server.server_activate()
        threading.Thread(target=startup_gate.run_after_open,args=(server.chat_ocr_service.maintenance,),daemon=True).start()
        if not server.dedicated_slack:
            return server.serve_forever()
        # A single selector owns both listeners. Admission, drain and storage stay shared.
        import selectors
        with Server((LOOPBACK,28444),SlackOnly,bind_and_activate=False) as local:
            activate_local(local,server.ingress,startup_gate.slack_authority(),TLS)
            with selectors.DefaultSelector() as ready:
                for listener in (server,local):
                    listener.timeout=0.5
                    ready.register(listener,selectors.EVENT_READ)
                while True:
                    for key,_ in ready.select():
                        key.fileobj.handle_request()


def editor(h):
    import hashlib,hmac,json,time,uuid
    from types import SimpleNamespace
    from chat_ocr import strict_json
    from qwen4_chat import Qwen4Chat,MODEL,CONTEXT,SLACK
    transport,codec,publisher,pin=h.server.editor
    cert=h.connection.getpeercert(binary_form=True)
    if (h.client_address[0]!=h.server.chat_ocr_service.client_ip or not cert or
        not hmac.compare_digest(hashlib.sha256(cert).hexdigest(),pin)):
        return h.send_json(403,dict(error='identity'))
    if h.path in ('/v1/models','/models'):
        if h.command!='GET':return h.send_json(405,dict(error='method'))
        return h.send_json(200,dict(object='list',data=[dict(id=MODEL,object='model',owned_by='localbrain')]))
    try:
        def check(value):
            if not value:raise ValueError()
        check(h.command=='POST' and 'Transfer-Encoding' not in h.headers)
        def single(key):
            values=h.headers.get_all(key,[])
            check(len(values)==1)
            return values[0]
        check(single('Content-Type').split(';')[0].strip().lower()=='application/json')
        rid=uuid.UUID(single('X-LocalBrain-Request-Id'))
        check(rid.version==4)
        n=int(single('Content-Length'))
        check(0<n<=8*1024*1024)
        raw=h.body()
        check(len(raw)==n)
        req=strict_json(raw.decode('utf8'))
        check(type(req) is dict and set(req)<={'model','messages','stream','max_tokens','stream_options','tools','tool_choice'})
        check(req.get('model')==MODEL)
        stream=req.get('stream',False)
        check(type(stream) is bool)
        if 'stream_options' in req:
            opt=req['stream_options']
            check(stream and type(opt) is dict and set(opt)=={'include_usage'} and opt['include_usage'] is True)
        limit=req.get('max_tokens',4096)
        check(type(limit) is int and 1<=limit<=4096)
        ms=req.get('messages')
        check(type(ms) is list and 1<=len(ms)<=512)
        check(type(ms[0]) is dict)
        if ms[0].get('role')=='user':ms=[dict(role='system',content='You are a coding assistant.'),*ms]
        tools=req.get('tools')
        if 'tools' in req:
            from editor_tools import validate
            check(req.get('tool_choice','auto')=='auto')
            validate(ms,tools)
        else:
            check('tool_choice' not in req)
            for m in ms:
                check(type(m) is dict and set(m)=={'role','content'} and type(m['content']) is str and m['content'].strip())
            check(len(ms)%2==0 and all(m['role']==('system' if i==0 else 'user' if i%2 else 'assistant') for i,m in enumerate(ms)))
    except (ValueError,TypeError,OverflowError,RecursionError):
        return h.send_json(400,dict(error='unsupported_text_request'))
    end=time.monotonic()+480
    def deadline():
        if time.monotonic()>=end:raise TimeoutError()
    job=SimpleNamespace(id=str(rid),cid=str(uuid.uuid4()),check=deadline,metadata={})
    try:
        adapter=Qwen4Chat(transport,codec,dict(output_tokens=limit,context_tokens=CONTEXT,generation_timeout=480),publisher)
        from qwen4_chat import render
        count=len(render(codec,ms,tools))
        if count+SLACK+limit>CONTEXT:return h.send_json(413,dict(error='context'))
        job.metadata['context_tokens']=count
        text=''.join(adapter.generate(job,ms,tools))
        usage=job.metadata['usage'].copy()
        usage['total_tokens']=usage['prompt_tokens']+usage['completion_tokens']
        deadline()
        if not text.strip():raise ValueError()
        if tools:
            from editor_tools import unpack
            msg=unpack(text,tools)
        else:msg=dict(role='assistant',content=text)
    except Exception:
        return h.send_json(502,dict(error='generation_unconfirmed'))
    meta=dict(id='chatcmpl-'+rid.hex,created=int(time.time()),model=MODEL)
    finish='tool_calls' if msg.get('tool_calls') else 'stop'
    if not stream:
        return h.send_json(200,dict(meta,object='chat.completion',choices=[dict(index=0,message=msg,finish_reason=finish)],usage=usage))
    if msg.get('tool_calls'):
        msg['tool_calls']=[dict(call,index=i) for i,call in enumerate(msg['tool_calls'])]
    rows=[[dict(index=0,delta=msg,finish_reason=None)],[dict(index=0,delta={},finish_reason=finish)]]
    events=[dict(meta,object='chat.completion.chunk',choices=row) for row in rows]
    if 'stream_options' in req:events.append(dict(meta,object='chat.completion.chunk',choices=[],usage=usage))
    data=(''.join('data: '+json.dumps(event)+'\n\n' for event in events)+'data: [DONE]\n\n').encode()
    h.send_response(200)
    h.send_header('Content-Type','text/event-stream')
    h.send_header('Content-Length',str(len(data)))
    h.end_headers()
    h.wfile.write(data)


def activity(h):
    import sqlite3,hashlib,hmac
    from contextlib import closing
    box=h.server.chat_ocr_service
    cert=h.connection.getpeercert(binary_form=True)
    if (h.client_address[0]!='127.0.0.1' or not cert or
        not hmac.compare_digest(hashlib.sha256(cert).hexdigest(),box.chat_pin)):
        return h.send_json(403,{'error':'local_only'})
    try:
        state=startup_gate.metadata('front')
        if not state:raise ValueError()
        adm=h.server.ingress.admission
        before=adm.snapshot()
        slack=h.server.slack_service.activity_snapshot()
        with closing(sqlite3.connect(box.path.as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            db.execute('PRAGMA query_only=ON')
            count=db.execute("SELECT count(*) FROM jobs WHERE state NOT IN ('complete','failed','cancelled','expired','deleted') OR (assigned=1 AND worker_done=0)").fetchone()[0]
        after=adm.snapshot()
        state.update(snapshot_only=True,front=after,ocr_pending=count,slack=slack,
            local_idle=(before==after and after['admission_fenced'] and not after['active_requests']
                        and slack.get('quiescent') is True and count==0))
    except Exception:
        return h.send_json(503,{'error':'activity_unavailable'})
    return h.send_json(200,state)

def memory_ready():
    import ctypes as c
    class Status(c.Structure):
        _fields_=[('length',c.c_uint32),('load',c.c_uint32),('counters',c.c_uint64*7)]
    m=Status()
    m.length=c.sizeof(m)
    read=c.WinDLL('kernel32',winmode=0x800).GlobalMemoryStatusEx
    read.argtypes=[c.POINTER(Status)]
    read.restype=c.c_int
    return bool(read(c.byref(m))) and m.counters[1]>=20<<30

def control(h):
    import hashlib,hmac,uuid,time
    from urllib.parse import urlsplit,parse_qs
    from contextlib import closing
    from qwen4_chat import MODEL,CONTEXT
    from qwen4_release import DATABASE
    from chat_ocr import strict_json
    from control_gateway import LOOPBACK
    if not h.path.startswith('/') or h.path.startswith('//') or '#' in h.path:
        return h.send_json(400,dict(error='path'))
    path=urlsplit(h.path)
    server=h.server
    transport,_,_,pin=server.editor
    ip=h.client_address[0]
    cert=h.connection.getpeercert(binary_form=True)
    local=ip==LOOPBACK
    if ip not in (LOOPBACK,server.chat_ocr_service.client_ip) or not cert or not hmac.compare_digest(
            hashlib.sha256(cert).hexdigest(),server.chat_ocr_service.chat_pin if local else pin):
        return h.send_json(403,dict(error='identity'))
    if h.command=='POST' and not local and h.path in ('/v1/control/heartbeat','/v1/control/client-shutdown'):
        if h.headers.get_all('Content-Length',[])!=['2'] or 'Transfer-Encoding' in h.headers or h.body()!=b'{}':
            return h.send_json(400,dict(error='body'))
        shutdown=h.path.endswith('client-shutdown')
        server.client_signal=(time.monotonic(),shutdown)
        return h.send_json(200,dict(status='acknowledged' if shutdown else 'ok'))
    if h.command!='GET':return h.send_json(404,dict(error='not_found'))
    if path.path=='/v1/control/job-status' and not local:
        try:
            q=parse_qs(path.query,keep_blank_values=True,strict_parsing=True,max_num_fields=1)
            rid=q['request_id'][0]
            u=uuid.UUID(rid)
            if str(u)!=rid or u.version!=4:raise ValueError()
        except (ValueError,KeyError):return h.send_json(400,dict(error='request_id'))
        try:
            with closing(startup_gate.connect(ROOT/DATABASE,timeout=1,read_only=True)) as db:
                record=db.execute('SELECT state FROM qwen4_once WHERE request_id=?',(rid,)).fetchone()
        except Exception:return h.send_json(503,dict(error='unknown'))
        if not record:return h.send_json(404,dict(error='not_found'))
        result=dict(request_id=rid,state=record[0])
        if record[0]=='running':result.update(state='active',notice='処理を開始しました')
        return h.send_json(200,result)
    if h.path not in ('/health','/control/status','/v1/control/status'):
        return h.send_json(404,dict(error='not_found'))
    try:
        info=transport.request('gateway','/v4/qwen4/health',timeout=3)
        work=transport.request('gateway','/v4/qwen4/activity',timeout=3)
        own=startup_gate.metadata('front')
        if (info.get('model')!=MODEL or info.get('context')!=CONTEXT or
            any(work.get(k)!=own[k] for k in ('spec_sha256','manifest_sha256')) or
            work.get('role')!='gateway' or work.get('status')!='ACTIVE'):
            raise ValueError()
        slack=server.slack_service.activity_snapshot()
        front=server.ingress.admission.snapshot()
        idle=(info.get('ready_for_request') is True and info.get('model_loaded') is False
              and work.get('dispatching') is False and work.get('admission_fenced') is False
              and all(type(work.get(k)) is int and work[k]==0 for k in ('unresolved','claims','permits','active_requests'))
              and slack.get('quiescent') is True and front==dict(admission_fenced=False,active_requests=0))
        ready=idle and memory_ready()
    except Exception:
        return h.send_json(503,dict(error='unconfirmed'))
    return h.send_json(200,dict(gateway='ok',model=MODEL,model_loaded=info.get('model_loaded'),
        active_task=None if idle else dict(state='busy_or_unconfirmed'),queue_depth=0 if idle else None,
        restricted_activity=slack,resources=dict(accepting_jobs=ready,snapshot_only=True)))
