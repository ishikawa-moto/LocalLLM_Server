"""Dedicated Browser Chat route. Installed behind the authenticated control handler.
The injected owner runs the pinned native engine and retains its Job until exit.
"""
import contextlib
import hashlib
import json
import sqlite3
import startup_gate
from qwen4_release import connect
import threading
from uuid import UUID

from chat_ocr import strict_json
from qwen4_chat import MODEL, ROUTE, CONTEXT, SLACK, render
from qwen4_supervisor import NotAdmitted, StartMemoryLow


def require(ok):
    if not ok:
        raise ValueError('invalid_request')


def identity(value):
    require(type(value) is str and str(UUID(value)) == value)
    return value


def header(handler, name):
    items = handler.headers.get_all(name, [])
    require(len(items) == 1)
    return items[0]


class Endpoint:
    def __init__(self, database, codec, owner):
        self.database, self.codec, self.owner = database, codec, owner
        self.lock = threading.Lock()
        self.admission = startup_gate.Admission('gateway')
        self.current = None
        if startup_gate.enabled():
            startup_gate.validate_schema(database)
            return
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS qwen4_once (
                request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, prompt_sha TEXT NOT NULL,
                state TEXT CHECK(state IN ('running','complete','cancelled','unknown')) NOT NULL,
                answer_sha TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS qwen4_active
                ON qwen4_once((1)) WHERE state IN ('running','unknown')""")

    @contextlib.contextmanager
    def db(self):
        with contextlib.closing(connect(self.database)) as db:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db

    def health(self):
        with self.db() as db:
            held = db.execute("SELECT 1 FROM qwen4_once WHERE state IN ('running','unknown')").fetchone()
        # A free slot has no resident engine. During an attempt we cannot tell
        # loading, generation and shutdown apart from the ledger alone.
        return dict(model=MODEL, context=CONTEXT, model_loaded=None if held else False,
                    ready_for_request=not self.admission.snapshot()['admission_fenced']
                    and not held and self.owner.ready() is True)

    def activity(self):
        state = self.admission.snapshot()
        with self.lock:
            dispatching = self.current is not None
            with contextlib.closing(startup_gate.connect(self.database,timeout=1,read_only=True)) as db:
                pending,claims,permits = db.execute("""SELECT
                  (SELECT count(*) FROM qwen4_once WHERE state IN ('running','unknown')),
                  (SELECT count(*) FROM browser_claim WHERE state='claimed'),
                  (SELECT count(*) FROM browser_release WHERE state='approved')""").fetchone()
        return dict(state, dispatching=dispatching, unresolved=pending, claims=claims, permits=permits,
                    local_idle=state['admission_fenced'] and state['active_requests']==0
                    and not dispatching and pending==claims==permits==0)

    def handle(self, handler, *, restricted=False,editor=False):
        try:
            size = int(header(handler,'Content-Length'))
            require(0 < size <= 10*1024*1024)
            raw = handler.body()
            require(len(raw) == size)
            item = strict_json(raw.decode('utf8'))
            require(type(item) is dict)
            require(not (editor and restricted))
            tools=None
            if editor:
                require(handler.path==ROUTE+'/editor/completions')
                tools=item.pop('tools')
                from editor_tools import validate
                validate(item['messages'],tools)
            if handler.path == ROUTE+('/restricted/cancel' if restricted else '/cancel'):
                require(set(item)=={'request_id'})
                rid = identity(item['request_id'])
                require(UUID(rid).version==(5 if restricted else 4))
                with self.lock:
                    active = self.current is not None and self.current[0] == rid
                    if active:
                        self.current[1].set()
                    else:
                        with self.db() as db:
                            # A cancel can overtake template rendering or the original POST.
                            db.execute("""INSERT INTO qwen4_once VALUES (?,'','','cancelled',NULL)
                                          ON CONFLICT(request_id) DO NOTHING""",(rid,))
                            active = db.execute("SELECT state FROM qwen4_once WHERE request_id=?",(rid,)).fetchone()[0]=='cancelled'
                return handler.send_json(200 if active else 409,dict(cancel_requested=active))
            require(editor or handler.path == ROUTE+('/restricted/completions' if restricted else '/chat/completions'))
            rid = identity(header(handler,'X-LocalBrain-Request-Id'))
            cid = identity(header(handler,'X-LocalBrain-Session-Id'))
            require(UUID(rid).version==UUID(cid).version==(5 if restricted else 4))
            require(set(item)=={'model','messages','stream','stream_options','chat_template_kwargs','max_tokens'})
            require(item['model']==MODEL and item['stream'] is True)
            opts = item['chat_template_kwargs']
            require(type(opts) is dict and set(opts)=={'enable_thinking','preserve_thinking'} and all(v is True for v in opts.values()))
            options = item['stream_options']
            require(type(options) is dict and set(options)=={'include_usage'} and options['include_usage'] is True)
            limit = item['max_tokens']
            require(type(limit) is int and 1<=limit<=4096)
            ms = item['messages']
            if restricted:
                require(limit<=1024 and type(ms) is list and len(ms)==2)
            if not editor:
                require(type(ms) is list and len(ms)>=2 and len(ms)%2==0)
                for i, m in enumerate(ms):
                    require(type(m) is dict and set(m)=={'role','content'} and type(m['content']) is str)
                    require(m['role']==('system' if i==0 else 'user' if i%2 else 'assistant'))
            ids = tuple(render(self.codec, ms, tools))
            require(0<len(ids)<=CONTEXT-limit-SLACK)
            pin = hashlib.sha256(b''.join(i.to_bytes(4,'little') for i in ids)).hexdigest()
            require(header(handler,'X-LocalBrain-Prompt-SHA256')==pin)
        except (ValueError,TypeError,KeyError,UnicodeError):
            return handler.send_json(400,dict(error='invalid_request'))
        try:
            answer, used = self.execute(rid,cid,ids,pin,limit,tools)
        except StartMemoryLow as error:
            code=error.args[0] if error.args else 'start_ram_margin'
            if code not in ('start_ram_margin','start_resource_ram','start_resource_commit','start_resource_vram','start_resource_disk_free'):
                code='qwen4_unconfirmed'
            return handler.send_json(503,dict(error=code))
        except NotAdmitted:
            return handler.send_json(403,dict(error='not_admitted'))
        except sqlite3.IntegrityError:
            return handler.send_json(409,dict(error='held_or_duplicate'))
        except Exception:
            return handler.send_json(503,dict(error='qwen4_unconfirmed'))
        # No final answer is committed to the browser until the owner confirms exit.
        handler.send_response(200)
        handler.send_header('Content-Type','text/event-stream; charset=utf-8')
        handler.send_header('Cache-Control','no-store')
        handler.send_header('Connection','close')
        handler.end_headers()
        handler.close_connection = True
        def event(**row):
            handler.wfile.write(b'data: '+json.dumps(row,ensure_ascii=False).encode()+b'\n\n')
        for i in range(0,len(answer),8192):
            event(choices=[dict(index=0,delta=dict(content=answer[i:i+8192]),finish_reason=None)])
        event(choices=[dict(index=0,delta={},finish_reason='stop')])
        event(choices=[],usage=dict(prompt_tokens=len(ids),completion_tokens=used))
        handler.wfile.write(b'data: [DONE]\n\n')
        handler.wfile.flush()

    def execute(self,rid,cid,ids,pin,limit,tools=None):
        cancel = threading.Event()
        with self.lock:
            if self.current or self.owner.ready() is not True:
                raise RuntimeError('busy')
            with self.db() as db:
                db.execute("INSERT INTO qwen4_once VALUES (?,?,?,'running',NULL)",(rid,cid,pin))
            self.current = rid,cancel
        state = 'unknown'
        digest = None
        try:
            try:
                result = self.owner.generate(rid,ids,limit,cancel,**({"tools":tools} if tools else {}))
            except NotAdmitted:
                state = 'cancelled'
                raise
            require(result.request_id==rid and result.prompt_sha256==pin and result.released is True)
            require(type(result.exit_code) is int and result.exit_code==0 and result.job_empty is True and result.eof is True)
            with self.lock:
                if cancel.is_set():
                    state = 'cancelled'
                    raise RuntimeError('cancelled')
                require(result.finish=='stop' and type(result.content) is str and result.content.strip())
                require(type(result.generated) is int and 1<=result.generated<=limit)
                digest = hashlib.sha256(result.content.encode()).hexdigest()
                state = 'complete'
                self.current = None
                return result.content,result.generated
        finally:
            with self.lock:
                try:
                    with self.db() as db:
                        changed = db.execute("UPDATE qwen4_once SET state=?,answer_sha=? WHERE request_id=? AND state='running'",(state,digest,rid))
                        require(changed.rowcount==1)
                finally:
                    if self.current and self.current[0]==rid:
                        self.current = None
