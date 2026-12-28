"""Fixed PC70 Browser tokenizer. No model manager, downloads or inference."""
import hashlib
import json
from pathlib import Path
import sys
from startup_gate import safe
from site_settings import qwen4_model_root

TOKENIZER_PINS = {
    "chat_template.jinja": "fa5c7fb06ab489f810663114f507c0473460162d89721c3b6b85081a1b65da4f",
    "merges.txt": "080cf95432173729d160346b7882bd2a644b07f7a3813a3eb73f4e66787bfde9",
    "token_type.json": "4b6efcb1612066847b5ad7522d44908d311484f022bd521f470daa621c29db36",
    "tokenizer.json": "3fb7a67360ce4d41c7092eb6411f8f4925bed65ea99cbe57ed19f2ffe4ae7ea5",
    "vocab.json": "4ba64f0332abcfb0b600b7df1537d1e836e68009d5fb7cdb77339738dc6365c4"
}
CODE_PINS = {
    "serve/server.py": "91b94dc0535cde64db9e0ed90692682454267bf5df714241f9c703a14c33ca7e",
    "serve/frontend.py": "004cca90237f1837d005e3810a42959a597392c11e4e4bc710d7d1f0b3fc7955",
    "serve/qwen4_dialect.py": "700a53a0d7f7a235bdf15145c1e6e68d997a5c95247c5e1c19525822723380e6",
    "tools/strata_tokenizer.py": "d6718ae30c29242ab73c86e7e33d89370c010b3e39534aad3900bebf703b215c",
    "serve/toolformat.py": "2bd63326a122ea447ff91ad4de7bef0742a693bd22df0e4af8ffe9cbc3bb0730",
}


def pinned(path, expected):
    raw = safe(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("PIN_MISMATCH")
    return raw


def load_codec():
    executable = safe(Path(sys.executable))
    CONTROL = executable.parents[1]
    if CONTROL.name != '0.1.82-windows-x86_64' or CONTROL.parent.name != 'control':
        raise RuntimeError('CONTROL_PATH')
    pinned(executable,'6838b41832b559227c3caced094c6a764e7272596634a66f7772bd3347e07667')
    if Path(sys.executable) != CONTROL / "python/pythonw.exe" or not (
        sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    ):
        raise RuntimeError("CONTROL_PYTHON_REQUIRED")
    for name, pin in CODE_PINS.items():
        pinned(CONTROL / name, pin)
    if {"serve", "strata_tokenizer"} & sys.modules.keys():
        raise RuntimeError("CONTROL_MODULE_PRELOADED")
    sys.path[:0] = [str(CONTROL), str(CONTROL / "tools"), str(CONTROL / "python/Lib/site-packages")]
    from serve.frontend import ChatTemplate
    from serve.qwen4_dialect import template_kwargs
    from strata_tokenizer import Tokenizer

    for module, rel in [('serve.frontend','serve/frontend.py'),('serve.qwen4_dialect','serve/qwen4_dialect.py'),('strata_tokenizer','tools/strata_tokenizer.py')]:
        if Path(sys.modules[module].__file__) != CONTROL / rel:
            raise RuntimeError('CONTROL_ORIGIN')
    folder = qwen4_model_root() / 'pack' / 'tokenizer'
    files = {name: pinned(folder / name, pin) for name, pin in TOKENIZER_PINS.items()}
    vocab = json.loads(files["vocab.json"])
    tokens = [None] * len(vocab)
    for token, index in vocab.items():
        tokens[index] = token
    cfg = json.loads(files["tokenizer.json"])
    merges = files["merges.txt"].decode().replace("\r\n", "\n").split("\n")
    tokenizer = Tokenizer(tokens, merges, json.loads(files["token_type.json"]),
                          cfg["pre"], cfg.get("special_ids") or None,
                          normalizer=cfg.get("normalizer"))
    template = ChatTemplate(folder / "chat_template.jinja")
    if not template._is_qwen4 or template.source != files["chat_template.jinja"].decode().replace("\r\n", "\n"):
        raise ValueError("TEMPLATE")
    return tokenizer, template, template_kwargs, len(tokens), vocab
