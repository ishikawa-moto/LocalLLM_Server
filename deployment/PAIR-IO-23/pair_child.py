"""R3's single diagnostic child. Runtime work starts only after the parent gate."""
from contextlib import ExitStack
from pathlib import Path
import math
import queue
import re
import sys
import threading
import time


HERE = Path(__file__).absolute().parent
PYTHON = HERE.parent / "control/python/python.exe"
PREFIX = b"REI_PAIR_IO_AUTH_R3 "
DLL_NAMES = ("libcrypto-3-x64.dll", "libssl-3-x64.dll")
# Must be set alongside the parent pin in the independently reviewed integration.
CORE_PIN = "b575475fe6aabe3accb4927218af791f458a23ca5254e70d75c40a317193f3e7"


class Invalid(Exception):
    pass


def need(condition):
    if not condition:
        raise Invalid()


def remaining(deadline):
    left = deadline - time.monotonic()
    if not math.isfinite(left) or left <= 0:
        raise TimeoutError()
    return left


def read_gate(stream):
    match = re.fullmatch(rb"GO ([0-9a-f]{64}) ([0-9]+(?:\.[0-9]+)?)\r?\n",
                         stream.readline(128))
    need(match is not None)
    deadline = float(match[2])
    need(remaining(deadline) <= 25)
    return match[1], deadline


def inspect_pair(accepted, client):
    # Both sides have to describe the same IPv4 connection in opposite directions.
    left, right = accepted.getsockname(), client.getsockname()
    need(accepted.family == client.family == 2 and
         accepted.type == client.type == 1 and
         all(type(addr) is tuple and len(addr) == 2 and addr[0] == "127.0.0.1"
             and type(addr[1]) is int and 0 < addr[1] <= 65535 for addr in (left, right)) and
         left != right and accepted.getpeername() == right and client.getpeername() == left)


def verify_challenge(pair, nonce, deadline):
    from _sha2 import sha256

    challenge = PREFIX + nonce
    remaining(deadline)
    need(pair.transfer(True, challenge, deadline) == challenge)
    return sha256(challenge).hexdigest().upper().encode("ascii")


def wait_done(stdin, deadline):
    result = queue.Queue(maxsize=1)

    def read():
        try:
            result.put(stdin.readline(32) == b"AUTH_DONE\n" and stdin.read(1) == b"")
        except OSError:
            result.put(False)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        need(result.get(timeout=remaining(deadline)))
    except queue.Empty:
        raise TimeoutError() from None
    reader.join(remaining(deadline))
    need(not reader.is_alive())
    remaining(deadline)


def exchange_authenticated(pair, nonce, stdin, stdout, auth_deadline, deadline, set_stage):
    set_stage("FRAME")
    digest = verify_challenge(pair, nonce, auth_deadline)
    remaining(auth_deadline)
    set_stage("PIPE")
    done_deadline = min(deadline, time.monotonic() + 5)
    stdout.write(b"AUTH " + digest + b"\n")
    stdout.flush()
    wait_done(stdin, done_deadline)
    set_stage("REVERSE")
    reverse_deadline = min(deadline, time.monotonic() + 2)
    response = nonce + b" AUTH_DONE"
    remaining(reverse_deadline)
    need(pair.transfer(False, response, reverse_deadline) == response)
    remaining(reverse_deadline)


def verify_core_dlls(api):
    import ctypes as c
    from ctypes import wintypes as w

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetModuleHandleW.argtypes = (w.LPCWSTR,)
    kernel.GetModuleHandleW.restype = w.HMODULE
    kernel.GetModuleFileNameW.argtypes = (w.HMODULE, w.LPWSTR, w.DWORD)
    kernel.GetModuleFileNameW.restype = w.DWORD
    fixed = [(name, PYTHON.parent / "DLLs" / name) for name in DLL_NAMES]

    def check_path(handle, expected):
        buffer = c.create_unicode_buffer(32768)
        n = kernel.GetModuleFileNameW(handle, buffer, len(buffer))
        need(0 < n < len(buffer) and Path(buffer.value) == expected)

    for (name, path), module in zip(fixed, api.libs, strict=True):
        need(kernel.GetModuleHandleW(name) == module._handle)
        check_path(module._handle, path)


def load_core(pin):
    from _sha2 import sha256
    from types import ModuleType

    need(re.fullmatch("[a-f0-9]{64}", pin) is not None)
    path = HERE / "pair_tls.py"
    with path.open("rb") as source:
        raw = source.read(1_048_577)
    need(len(raw) <= 1_048_576 and sha256(raw).hexdigest() == pin)
    module = ModuleType("pair_tls")
    module.__file__ = str(path)
    need(module.__name__ not in sys.modules)
    sys.modules[module.__name__] = module
    exec(compile(raw, str(path), "exec"), vars(module))
    need(callable(getattr(module, "open_pair", None)))
    return module


def run_connection(socket, open_pair, nonce, stdin, stdout, auth_deadline, deadline, set_stage):
    set_stage("SOCKET")
    with ExitStack() as sockets:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.settimeout(remaining(auth_deadline))
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            client = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            client.settimeout(remaining(auth_deadline))
            client.connect(listener.getsockname())
            listener.settimeout(remaining(auth_deadline))
            accepted, addr = listener.accept()
            sockets.enter_context(accepted)
            accepted.settimeout(remaining(auth_deadline))
            need(addr == client.getsockname() and accepted.getsockname() == listener.getsockname())
            inspect_pair(accepted, client)
        set_stage("TLS_OPEN")
        with open_pair(accepted, client, auth_deadline) as pair:
            exchange_authenticated(pair, nonce, stdin, stdout, auth_deadline, deadline, set_stage)
            set_stage("TLS_CLOSE")
        inspect_pair(accepted, client)
    set_stage("SOCKET_CLOSE")
    need(accepted.fileno() == client.fileno() == listener.fileno() == -1)


def main(stdin, stdout):
    start = time.monotonic()
    stage = "GATE"

    def set_stage(value):
        nonlocal stage
        stage = value

    try:
        need(len(sys.argv) == 1 and Path(sys.executable) == PYTHON and
             sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
        need(isinstance(CORE_PIN, str) and re.fullmatch("[a-f0-9]{64}", CORE_PIN))
        nonce, deadline = read_gate(stdin)
        auth_deadline = min(deadline, time.monotonic() + 15)
        stage = "CORE"
        core = load_core(CORE_PIN)
        stage = "DLL"
        api = core._get_api()
        verify_core_dlls(api)
        try:
            stage = "SOCKET"
            import socket

            run_connection(socket, core.open_pair, nonce, stdin, stdout, auth_deadline, deadline, set_stage)
        finally:
            verify_core_dlls(api)
        stage = "PIPE"
        remaining(deadline)
        stdout.write(b"CLOSED " + nonce + b" AUTH_DONE\n")
        stdout.flush()
        return 0
    except Exception as error:
        label = ("TIMEOUT" if isinstance(error, TimeoutError) else
                 "ACCESS" if isinstance(error, PermissionError) else
                 "IO" if isinstance(error, OSError) else
                 "INVALID" if isinstance(error, Invalid) else "OTHER")
        elapsed = min(99_999_999, int((time.monotonic() - start) * 1000))
        try:
            stdout.write(f"FAIL {stage} {label} {elapsed}\n".encode("ascii"))
            stdout.flush()
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    # Binary Windows pipes, without PowerShell or an intermediate console.
    import msvcrt
    import os

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        msvcrt.setmode(stream.fileno(), os.O_BINARY)
    sys.exit(main(sys.stdin.buffer, sys.stdout.buffer))
