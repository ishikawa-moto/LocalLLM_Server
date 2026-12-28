"""Qwen4 text-only Browser Chat adapter. Caller supplies the pinned Control codec and authenticated Gateway."""
import hashlib
import json
import time

from chat_service import ChatError
from chat_ocr import strict_json

CONTEXT = 131072
SLACK = 8
MODEL = 'Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS'
ROUTE = '/v4/qwen4'


def render(codec, messages, declarations=None):
    from serve.frontend import literal_tags, mark_think_literals, unmark_think_literals
    tokenizer, template, options, _, _ = codec
    tags = literal_tags(getattr(tokenizer, 'control_tokens', ()))
    if declarations:
        from editor_tools import render_messages
        messages=render_messages(messages)
    marked, tools, changed = mark_think_literals(messages, declarations or [], tags)
    text = template.render(marked, tools=tools, **options({
        'enable_thinking': True, 'preserve_thinking': True,
    }))
    plain = ()
    if changed:
        text, plain = unmark_think_literals(text, tags)
    return tokenizer.encode(text, parse_special=True, plain=plain)


def parse_stream(response, job, deadline, prompt_count, limit):
    finished = False
    emitted = False
    counted = False
    size = 0
    while True:
        job.check()
        if time.monotonic() >= deadline:
            raise ChatError('Qwen timeout', 504)
        line = response.readline(1 << 20)
        job.check()
        if time.monotonic() >= deadline:
            raise ChatError('Qwen timeout', 504)
        size += len(line)
        if not line.endswith(b'\n') or size > 8 << 20:
            raise ChatError('Qwen stream interrupted')
        if not line.strip() or line.startswith(b':'):
            continue
        if not line.startswith(b'data:'):
            raise ChatError('Invalid stream')
        raw = line[5:].strip()
        if raw == b'[DONE]':
            if not (finished and emitted and counted):
                raise ChatError('Incomplete response')
            return
        try:
            event = strict_json(raw.decode('utf8'))
        except (ValueError, UnicodeError):
            raise ChatError('Invalid stream') from None
        if type(event) is not dict or 'error' in event:
            raise ChatError('Invalid stream')
        choices = event.get('choices')
        if type(choices) is not list or len(choices) > 1 or counted:
            raise ChatError('Invalid choices')
        if choices:
            item = choices[0]
            if finished or type(item) is not dict or type(item.get('index')) is not int or item['index'] != 0:
                raise ChatError('Invalid choice')
            delta = item.get('delta')
            if type(delta) is not dict or delta.get('role','assistant') != 'assistant' or delta.get('tool_calls') or delta.get('function_call'):
                raise ChatError('Unsupported response')
            if item.get('finish_reason') not in (None, 'stop'):
                raise ChatError('Generation incomplete')
            content = delta.get('content')
            if content is not None and type(content) is not str:
                raise ChatError('Invalid content')
            if content:
                emitted |= bool(content.strip())
                yield content
            finished = item.get('finish_reason') == 'stop'
        usage = event.get('usage')
        if usage is not None:
            if not finished or type(usage) is not dict:
                raise ChatError('Invalid usage')
            p, c = usage.get('prompt_tokens'), usage.get('completion_tokens')
            if type(p) is not int or p != prompt_count or type(c) is not int or not 0 < c <= limit:
                raise ChatError('Token mismatch')
            job.metadata['usage'] = {'prompt_tokens':p, 'completion_tokens':c}
            counted = True


class Qwen4Chat:
    durable_cancel = True
    starts_with_request = True
    context_slack = SLACK
    def __init__(self, gateway, codec, config, publisher=None):
        import startup_gate
        if startup_gate.qwen4_bound() and publisher is None:
            raise ValueError('chat_publisher_required')
        self.publisher = publisher
        self.gateway, self.codec, self.config = gateway, codec, config
        self.limit = config['output_tokens']
        if config['context_tokens'] != CONTEXT or type(self.limit) is not int or not 1 <= self.limit <= 4096:
            raise ValueError('Qwen4 budget')
        self.ocr = gateway.ocr

    def browser_health(self):
        result = dict(gateway='unavailable', secondbrain='unavailable', qwen='unknown')
        try:
            state = self.gateway.request('gateway', ROUTE+'/health',timeout=5)
            if state.get('model') == MODEL and state.get('context') == CONTEXT:
                result.update(gateway='ok', qwen='READY' if state.get('ready_for_request') is True else 'BUSY_OR_HELD')
        except (ChatError,OSError,ValueError):
            pass
        try:
            brain = self.gateway.request('brain','/health',timeout=3)
            if isinstance(brain,dict) and not brain.get('error') and brain.get('ok') is not False:
                result['secondbrain']='ok'
        except (ChatError,OSError,ValueError):
            pass
        return result

    def request(self, target, path, *args, **kwargs):
        if target == 'gateway' and path == '/health':
            state = self.gateway.request(target, ROUTE+'/health', *args, **kwargs)
            if (state.get('model') != MODEL or state.get('context') != CONTEXT
                    or state.get('ready_for_request') is not True
                    or state.get('model_loaded') is not False):
                raise ChatError('Qwen4 unavailable')
            return state
        if target != 'brain' or path != '/search':
            raise ChatError('Unapproved Qwen4 route')
        return self.gateway.request(target, path, *args, **kwargs)

    def cancel(self, rid):
        try:
            ack = self.gateway.request('gateway', ROUTE+'/cancel', {'request_id':rid}, timeout=5)
        except (OSError, ChatError):
            return False
        return type(ack) is dict and ack.get('cancel_requested') is True

    def count(self, messages):
        return len(render(self.codec, messages))

    def tokens(self, text):
        return len(self.codec[0].encode(text, parse_special=False))

    def generate(self, job, messages, tools=None):
        job.check()
        ids = render(self.codec, messages, tools)
        if len(ids)+SLACK+self.limit > CONTEXT:
            raise ChatError('Context overflow', 413)
        if len(ids) != job.metadata['context_tokens']:
            raise ChatError('Context changed')
        digest = hashlib.sha256(b''.join(i.to_bytes(4,'little') for i in ids)).hexdigest()
        value = dict(model=MODEL,messages=messages,max_tokens=self.limit,stream=True,
                     stream_options={'include_usage':True},chat_template_kwargs={
                         'enable_thinking':True,'preserve_thinking':True})
        if tools:value['tools']=tools
        timeout = self.config['generation_timeout']
        end = time.monotonic()+timeout
        conn = self.gateway.connect('gateway', timeout)
        job.connection = conn
        try:
            job.check()
            if self.publisher is not None:
                self.publisher.publish(job, ids, self.limit)
                job.check()
            conn.request('POST',ROUTE+('/editor/completions' if tools else '/chat/completions'),json.dumps(value,ensure_ascii=False).encode(),
                         {'Content-Type':'application/json','X-LocalBrain-Request-Id':job.id,
                          'X-LocalBrain-Session-Id':job.cid,'X-LocalBrain-Prompt-SHA256':digest})
            response = conn.getresponse()
            if response.status == 503:
                try:
                    reason = strict_json(response.read(256).decode('utf-8'))
                except (ValueError,UnicodeError):
                    reason = None
                for label,resource in (('ram','RAM'),('vram','VRAM'),('commit','コミット余力'),('disk_free','Dドライブの空き容量')):
                    if reason == {'error':'start_resource_'+label}:
                        raise ChatError('開始時の'+resource+'が不足しています。推論は開始していません。')
                if reason == {'error':'start_ram_margin'}:
                    raise ChatError('開始時の空きRAMが18.5 GiB未満です。推論は開始していません。')
            if response.status != 200:
                raise ChatError({401:'Authentication failed',429:'Queue full',503:'Qwen unavailable'}.get(response.status,'Gateway error'))
            if response.getheader('Content-Type','').split(';')[0].strip().lower()!='text/event-stream':
                raise ChatError('Invalid stream')
            yield from parse_stream(response,job,end,len(ids),self.limit)
            job.metadata['prompt_ids_sha256'] = digest
        finally:
            job.connection = None
            conn.close()
