"""G1 helper bootstrap. No standalone main and no released execution profile."""
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from _sha2 import sha256
import math
import os
from pathlib import Path
import re
import sys
import time
from types import ModuleType

# Reviewed tuples are compiled into a release, never supplied on the command line.
# (operation_id, deadline_basis_sha256). No approved release at build time.
_RELEASES = frozenset([('be0fcb7237bb9296abdbd5c38c91f7754bee4086228b325b774371ae30005a40', 'e0a6da36e2853e78cb1f15ce49d1bc221efbb3abc5f800c0a73ee2db2cf431e0')])

def reviewed_args(args):
    if len(args)!=12 or any(type(x) is not str for x in args):
        return False
    return (args[1],args[6]) in _RELEASES
# The parent approves this file independently. These dependencies contain no
# reference back to this file's digest.
_DEPENDENCIES = {
    "offline_owner": "d9b01d1df1adcfdf4c746cee74b7126abbcb9f337e24e24607df2d3fcff249d0",
    "preparation": "a7aecdc048f775b85640d88d49a5428b26d786cc2f007f384eb779e97b11e2c2",
    "g1_limits": "4bb56fa32e4074e496a3f44cf711652bd78bd89c9cd389f861514de9e55ce143",
    "g1_control": "4aed850fd27e5631e149dc43afac45e05762207598e0fd8304d26fb2bcedbbd3",
    "helper_completion": "b93cea3a11e4f24b907d5cbfe85cbe90f01204d37a6ecc17105197a0cdcbaa9f",
    "helper_wiring": "4ad3999450c82c162980eaef4e1f7aa6a683751b65f33ece324bfd53a166cc9e",
    "g1_windows": "52c63d8f62690d472242fb2e40e99f0befa02484fdbeec29f81571cba7b21826",
}


def _dependency_bytes(directory):
    result = []
    for name, digest in _DEPENDENCIES.items():
        path = directory / (name + ".py")
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError("G1_BOOTSTRAP_DEPENDENCY")
        result.append((name, path, raw))
    return result


def _load_fixed():
    sources = _dependency_bytes(Path(__file__).absolute().parent)
    if any(name in sys.modules for name, _, _ in sources):
        raise ValueError("G1_BOOTSTRAP_IMPORT_COLLISION")
    loaded = []
    try:
        for name, path, raw in sources:
            module = ModuleType(name)
            module.__file__ = str(path)
            sys.modules[name] = module
            loaded.append(module)
            exec(compile(raw, str(path), "exec"), vars(module))
    except BaseException:
        for module in reversed(loaded):
            del sys.modules[module.__name__]
        raise
    return loaded  # fixed completion, wiring, then Win32 glue


def _parameters(args):
    from g1_limits import Deadlines

    if len(args) != 12:
        raise ValueError("G1_BOOTSTRAP_ARGS")
    bootstrap, operation, locator, *tail = args
    refs, schedule = tail[:3], tail[3:]
    if (not re.fullmatch("[a-f0-9]{64}", bootstrap) or not re.fullmatch("[a-f0-9]{64}", operation)
            or not re.fullmatch("[a-f0-9]{32}", locator)
            or not all(re.fullmatch("[1-9][0-9]{0,19}", value) for value in refs)):
        raise ValueError("G1_BOOTSTRAP_ARGS")
    refs = tuple(map(int, refs))
    if len(set(refs)) != 3 or not all(value < (1 << 64) - 1 for value in refs):
        raise ValueError("G1_BOOTSTRAP_ARGS")
    return bootstrap, operation, locator, refs, Deadlines.read(operation, schedule)


@contextmanager
def _loopback_pair(wiring, life, deadline):
    """Opened by the child only after the authenticated pipe peer supplies GO."""
    import socket

    def remaining():
        life.check(deadline)
        left = deadline - time.monotonic()
        if not math.isfinite(left) or left <= 0:
            raise TimeoutError("G1_CHILD_SOCKET_DEADLINE")
        return left

    pair = wiring.bridge.child23
    with ExitStack() as sockets:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.settimeout(remaining())
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            client = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            client.settimeout(remaining())
            client.connect(listener.getsockname())
            listener.settimeout(remaining())
            accepted, origin = listener.accept()
            sockets.enter_context(accepted)
            accepted.settimeout(remaining())
            if origin != client.getsockname() or accepted.getsockname() != listener.getsockname():
                raise ValueError("G1_CHILD_SOCKET_ORIGIN")
            pair.inspect_pair(accepted, client)
        yield accepted, client
        pair.inspect_pair(accepted, client)
    if accepted.fileno() != -1 or client.fileno() != -1:
        raise ValueError("G1_CHILD_SOCKET_CLOSE")


class _Quiet:
    def write(self, value):
        if value:
            raise ValueError("G1_CHILD_UNEXPECTED_OUTPUT")

    def flush(self):
        pass


def checked_open(wiring, child, life, open_sockets, end):
    life.check(end)
    core, api = child._prepared
    if api is None or core._get_api() is not api:
        raise ValueError("G1_TLS_API_CHANGED")
    wiring.bridge.child23.verify_core_dlls(api)
    life.check(end)
    return open_sockets(life, end)


def run_bound(integration, wiring, pipe_names, windows, api, owner_raw, operation, locator, refs,
              phases, *, open_sockets, clock, wall=time.time):
    """Run the isolated child with its original inherited parent reference."""
    from g1_control import ChildLife

    if (not wiring._distinct_handles(*refs) or len(refs) != 3 or phases.operation != operation):
        raise ValueError("G1_CHILD_PHASE_SCOPE")
    parent, _, relay = refs
    life = ChildLife(refs, api.wait, clock)
    owned = list(refs)
    child = writer = None
    code = 1
    life_start_unknown = False
    wiring.owner37.track_pipe_events(api)
    try:
        for handle in refs:
            os.set_handle_inheritable(handle, False)
        life_start_unknown = True
        life.worker.start()
        life_start_unknown = False
        life.check(phases.first)
        relay_pid = wiring.r3.windows_api("kernel32", "GetProcessIdOfThread", wiring.w.DWORD, wiring.w.HANDLE)(relay)
        if (not wiring._original_image_and_owner(wiring._owner_record(owner_raw), parent, parent=True)
                or not relay_pid or relay_pid != api.pid(parent)):
            raise ValueError("G1_CHILD_PARENT_ORIGIN")
        api.live_guard = life
        for index, name in enumerate(pipe_names(locator)):
            life.check(phases.first)
            handle = windows.client_end(name, index)
            if handle in owned:
                raise ValueError("G1_CHILD_CLIENT_ALIAS")
            owned.append(handle)
            if api.peer(handle, parent, local_is_server=False) is not True:
                raise ValueError("G1_CHILD_CLIENT_PEER")
        _, _, _, inbound, outbound, completion, stderr = owned
        child, writer = wiring.bind_child(operation, api, inbound, outbound, completion, parent, owner_raw,
                                          phases=phases, life=life, clock=clock)
        # Inbound remains owned until final cleanup. Cancel pending GO/reply reads
        # without closing a pipe or racing CloseHandle on an already consumed end.
        with life.interrupt(lambda: api.cancel(inbound, None)):
            child.prepare_tls()
            evidence = integration.run_child_once(child, writer, "2 + 2", lambda end: checked_open(wiring, child, life, open_sockets, end),
                                                  monotonic=clock, wall=wall)
        if evidence.error is None and evidence.closed is True and writer.handle is None:
            life.check(child.completion_deadline)
            code = 0
    except Exception:
        code = 1
    finally:
        life.done.set()
        if life_start_unknown:
            # The observer may still reach the inherited handles. Do not
            # cancel/close them here or publish success; observe child exit.
            return 1
        if life.worker.ident is not None:
            life.worker.join(.1)
        if life.worker.is_alive():
            # Keep numeric handles valid for the observer; process-level exit is
            # the remaining cleanup boundary and cannot be reported as success.
            return 1
        if child is not None and child.channel.pipe.outbound is None:
            owned.remove(outbound)
        if writer is not None and writer.handle is None:
            owned.remove(completion)
        for handle in reversed(owned):
            try:
                if handle not in refs and code:
                    api.cancel(handle, None)
                if not api.close(handle):
                    code = 1
            except Exception:
                code = 1
        if api.drain_event_handles() is not True:
            code = 1
    return code


def entry(args):
    if not reviewed_args(args):
        return 1
    if len(args) != 12 or not re.fullmatch("[a-f0-9]{64}", args[0]):
        return 1
    bootstrap = args[0]
    if sha256(Path(__file__).read_bytes()).hexdigest() != bootstrap:
        return 1
    with redirect_stdout(_Quiet()), redirect_stderr(_Quiet()), ExitStack() as pins:
        _, _, _, _, integration, wiring, platform = _load_fixed()
        _, operation, locator, refs, phases = _parameters(args)
        wiring._fixed_runtime()
        r3 = wiring.r3
        owner_raw = r3.pin(pins, r3.OWNER, wiring._OWNER_PIN, capture=True)
        r3.open_dlls(pins)
        return run_bound(integration, wiring, platform.pipe_names, platform.native_windows(),
                         integration.EvidencePipeAPI(clock=time.monotonic), owner_raw, operation, locator,
                         refs, phases, open_sockets=lambda life, until: _loopback_pair(wiring, life, until),
                         clock=time.monotonic)

