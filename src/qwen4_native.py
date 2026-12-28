"""One monitored process per request. Execution and resource admission belong to the owner."""
import hashlib
from dataclasses import dataclass

from qwen4_frames import receive, require


@dataclass(frozen=True)
class Answer:
    request_id: str
    prompt_sha256: str
    content: str
    generated: int
    finish: str
    exit_code: int
    job_empty: bool
    eof: bool
    released: bool


class NativeOwner:
    def __init__(self, codec, supervisor):
        self.codec, self.supervisor = codec, supervisor

    def ready(self):
        return self.supervisor.ready() is True

    def generate(self, rid, ids, limit, cancel, *, tools=None):
        from serve.frontend import OutputParser
        tokenizer, _, _, vocab, specials = self.codec
        require(type(limit) is int and 1 <= limit <= 4096 and 0 < len(ids) <= 131072-limit-8, 'budget')
        require(all(type(n) is int and 0 <= n < vocab for n in ids), 'id')
        pin = hashlib.sha256(b''.join(n.to_bytes(4,'little') for n in ids)).hexdigest()
        wire = ('GEN '+str(limit)+' '+','.join(map(str,ids))+'\n').encode('ascii')
        digest = hashlib.sha256(wire).hexdigest()
        require(not cancel.is_set() and self.ready(), 'unavailable')
        record = self.supervisor.run_once(rid, wire, cancel)
        require(record.request_id == rid and record.wire == digest, 'binding')
        require(record.cleanup is True and record.closed is True and
                record.stderr_eof is True and record.stdout_eof is True, 'cleanup')
        child, = record.owned
        job = child['job']
        require(type(job) in (list,tuple) and len(job)==4 and job[0] is True
                and all(type(v) is int for v in job[1:]) and tuple(job[1:])==(1,0,0), 'job')
        require(type(child['exit']) is int and child['exit'] == 0 and child['released'] is True
                and child['stop'] is False, 'exit')
        row = receive(record.frames, n=len(ids), limit=limit, vocab=vocab, prefix_limit=0)
        require(row['frames_sha256'] == record.frames_sha256 and row['normal'], 'frames')
        tokens = row['tokens']
        stops = {specials[k] for k in ('<|im_end|>', '<|endoftext|>')}
        visible = tokens[:-1] if tokens[-1] in stops else tokens
        require(visible and not stops.intersection(visible), 'terminal')
        text = tokenizer.decode(list(visible), errors='strict')
        from serve.frontend import parser_for_template
        cls=parser_for_template(self.codec[1].source) if tools else OutputParser
        parser = cls(thinking=True, tools=[t["function"] for t in tools or []], recover=False, declared_only=True)
        events = list(parser.feed(text))
        events.extend(parser.finish(None))
        if tools:
            from editor_tools import encode
            return Answer(rid,pin,encode(events,tools),len(tokens),row['reason'],child['exit'],True,True,True)
        require(not any(e.kind == 'tool_call' for e in events), 'tool')
        body = ''.join(e.text for e in events if e.kind == 'content')
        require(body.strip(), 'empty')
        return Answer(rid, pin, body, len(tokens), row['reason'], child['exit'], True, True, True)
