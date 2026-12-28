"""Typed tool messages for the PC73 editor only. Never execute or authorize a tool."""
import json,re
from chat_ocr import strict_json
def check(value):
    if not value: raise ValueError('editor_tool_contract')
def identifier(value):
    check(type(value) is str and re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',value))
    return value
def definitions(tools):
    check(type(tools) is list and 1<=len(tools)<=128)
    names=set()
    for row in tools:
        check(type(row) is dict and set(row)=={'type','function'} and row['type']=='function')
        fn=row['function']
        check(type(fn) is dict and set(fn)<={'name','description','parameters','strict'})
        name=identifier(fn.get('name'))
        check(name not in names and type(fn.get('description','')) is str and fn.get('strict',False) is False)
        params=fn.get('parameters',{})
        check(type(params) is dict and params.get('type','object')=='object')
        names.add(name)
    return names
def calls(rows,allowed):
    check(type(rows) is list and 1<=len(rows)<=64)
    pending={}
    for row in rows:
        check(type(row) is dict and set(row)=={'id','type','function'} and row['type']=='function')
        key=identifier(row['id'])
        f=row['function']
        check(key not in pending and type(f) is dict and set(f)=={'name','arguments'})
        name=identifier(f['name'])
        check(name in allowed and type(f['arguments']) is str and type(strict_json(f['arguments'])) is dict)
        pending[key]=name
    return pending
def validate(ms,tools):
    names=definitions(tools)
    check(type(ms) is list and 2<=len(ms)<=512)
    seen=set()
    pending={}
    expected='system'
    for m in ms:
        check(type(m) is dict and m.get('role')==expected)
        text=m.get('content')
        if expected=='assistant' and m.get('tool_calls'):
            check(set(m)<={'role','content','tool_calls'} and (text is None or type(text) is str))
            pending=calls(m['tool_calls'],names)
            check(not seen.intersection(pending))
            seen.update(pending)
            expected='tool'
        elif expected=='tool':
            check(set(m)<={'role','content','tool_call_id','name'} and type(text) is str)
            key=identifier(m.get('tool_call_id'))
            check(key in pending and m.get('name',pending[key])==pending[key])
            del pending[key]
            if not pending:expected='assistant'
        else:
            check(set(m)=={'role','content'} and type(text) is str and text.strip())
            expected='assistant' if expected=='user' else 'user'
    check(not pending and expected=='assistant')
def encode(events,tools):
    names=definitions(tools)
    body=''.join(e.text for e in events if e.kind=='content')
    check('<tool_call>' not in body and '<function=' not in body)
    rows=[]
    for event in events:
        if event.kind!='tool_call':continue
        call=event.call
        check(call.name in names and type(call.arguments) is dict)
        rows.append(dict(id=call.id,type='function',function=dict(name=call.name,arguments=json.dumps(call.arguments,ensure_ascii=False,allow_nan=False))))
    if rows:calls(rows,names)
    check(rows or body.strip())
    return json.dumps(dict(content=body,tool_calls=rows),ensure_ascii=False)
def unpack(text,tools):
    item=strict_json(text)
    check(type(item) is dict and set(item)=={'content','tool_calls'} and type(item['content']) is str and type(item['tool_calls']) is list)
    msg=dict(role='assistant',content=item['content'] or None)
    if item['tool_calls']:
        calls(item['tool_calls'],definitions(tools))
        msg['tool_calls']=item['tool_calls']
    else:check(item['content'].strip())
    return msg

def render_messages(messages):
    import copy
    rows=copy.deepcopy(messages)
    for m in rows:
        for call in m.get("tool_calls",[]):
            f=call["function"]
            f["arguments"]=strict_json(f["arguments"])
    return rows
