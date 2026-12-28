"""Pin-based read-only assembly, with no runnable production or trial entry."""
from dataclasses import asdict
import hashlib
import importlib.util
from pathlib import Path
import stat
import sys

HERE = Path(__file__).absolute().parent
INV = HERE.parents[1]
ROOT = INV.parent
WORK = ROOT.parent


def module(name, path, pin):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin or name in sys.modules:
        raise ValueError("MODULE_PIN")
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    try:
        exec(compile(raw, str(path), "exec"), vars(obj))
    except BaseException:
        sys.modules.pop(name)
        raise
    return obj


pre = module("load41_pre", INV / "G0-81-41/preflight.py",
             "732a09474378bfe3539bf6e080fd0792ad6bcbf93971bc949096961dc43d546a")
measure = module("load41_measure", INV / "G0-81-41/measure_preflight.py",
                 "ff34c6a50743dc3cbce7fca96e1ab1f96b722bec870ea306c3ef5e48d25a93d1")
owner = module("load41_owner37", INV / "G0-81-37/owned_attempt.py",
               "7a3ea1b4804c9d04bc6d8a08330b4e7bfb37d8fec6a0ef0748ddf9748ecc4c36")
io = module("load41_pipe35", INV / "G0-81-35/win32_io.py",
            "f5946860a41dad59872f58763ce31d0d8ab1732bb7b7d7ae42c438ab9379a10b")
job = module("load41_job35", INV / "G0-81-35/engine_owner.py",
             "006e626fa0be91e3164912ab84a7fc3bd46c519c39f4240cc2e707ce1e5dbf34")


def metadata(path):
    if not path.is_absolute():
        raise ValueError("PATH_ABSOLUTE")
    for item in (path, *path.parents):
        if getattr(item.lstat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("PATH_REPARSE")
    return path.lstat()


def fixed_assets():
    records = pre.pinned(INV / "G0-81-14/gsq-source-evidence.json",
                         "149fa79343916d3cd5ace463c3212b6205d2afafe9f3474338a0613edfc7cca7")
    approved_base = WORK / "lb-pc70-qwen4-20261206/LocalLLM_Server/experiments/qwen4-pc70/data"
    output = {}
    for item in records["source_results"]:
        name, path = item["name"], Path(item["source_path"])
        if not path.is_relative_to(approved_base) or ".." in path.parts:
            raise ValueError("ASSET_SOURCE")
        info = metadata(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != item["size_bytes"]:
            raise ValueError("ASSET_METADATA")
        with path.open("rb") as stream:
            import os
            opened = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino, info.st_size) != (opened.st_dev, opened.st_ino, opened.st_size):
                raise ValueError("ASSET_HANDLE")
            digest = item["current_sha256"]
            if digest:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError("ASSET_SHA")
                mode = "sha256"
            elif path.suffix == ".gguf":
                if stream.read(4) != b"GGUF":
                    raise ValueError("ASSET_GGUF")
                mode = "size_and_magic"
            else:
                mode = "size_only"
            after = os.fstat(stream.fileno())
            if (opened.st_mtime_ns, opened.st_size) != (after.st_mtime_ns, after.st_size):
                raise ValueError("ASSET_CHANGED")
        output[name] = mode
    return output


def check_target_rights():
    import _winapi as w
    runtime = ROOT / "runtime"
    targets = ("workspace", "temp", "logs", "home", "profile", "cache", "appdata", "localappdata", "data", "models")
    for name in targets:
        p = runtime / name
        if not stat.S_ISDIR(metadata(p).st_mode):
            raise ValueError("RUNTIME_TARGET")
        # FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY, OPEN_EXISTING,
        # FILE_FLAG_BACKUP_SEMANTICS (directory open). No write or ACL change.
        handle = w.CreateFile(str(p), 0x6, 7, 0, 3, 0x02000000, 0)
        w.CloseHandle(handle)
    return len(targets)


def resource_reader(hardware, process):
    return measure.read(hardware.gpu_free, hardware.ssd_read, hardware.free, process)


def new_hardware(uuid, drive, *, gpu_fingerprint=None):
    from hardware import Hardware
    from nvml_identity import PIN, load_verified
    return load_verified(PIN,lambda image:Hardware(image,uuid,drive,gpu_fingerprint=gpu_fingerprint))

def make_creator(api23, cap, clock):
    """Bind a real creator for a future authorized owner. No handles are made here."""
    import _winapi as w
    from asyncio.windows_utils import pipe
    from ctypes import WinDLL, wintypes
    from load_only import WindowsCreator

    win = WinDLL("kernel32", winmode=0x800)
    win.GetFileType.argtypes, win.GetFileType.restype = [wintypes.HANDLE], wintypes.DWORD
    allocated = []

    def checked_pipe(**kwargs):
        handles = pipe(**kwargs)
        if any(h in allocated or win.GetFileType(h) != 3 for h in handles) or handles[0] == handles[1]:
            for h in set(handles) - set(allocated):
                w.CloseHandle(h)
            raise ValueError("DEDICATED_PIPE_HANDLE")
        allocated.extend(handles)
        return handles

    native = job.NativeJob(api23, None, None, cap)
    return WindowsCreator(w, checked_pipe, io, owner, native, clock)


def check_readonly(now, confirmed_host):
    candidate, unused = pre.fixed_inputs(
        WORK / "LocalBrain-v4-acceptance/LB4-G0-81-LOAD-20261217-approval.json",
        INV / "G0-81-38/g1-resource-candidate.json", now, confirmed_host)
    result = {"marker_unused": unused}
    argv = candidate["argv_projection"]
    if ("--ple-io" in argv or "--mtp" in argv or "--ple-gguf" not in argv
            or argv[argv.index("--kv") + 1] != "int8"
            or argv[argv.index("--max-context") + 1] != "131072"):
        raise ValueError("GSQ_ARGUMENTS")
    result["ple_requested"] = "direct_default_from_fixed_contract"
    result["ple_effective"] = "unconfirmed"
    try:
        result["owner"] = pre.verify_standard_owner(ROOT / "PAIR-IO-10/pair_auth.py")
        if not result["owner"]:
            return result
        result["engine_pin"] = pre.fixed_image_metadata(candidate["resolved_engine"])
        result["assets"] = fixed_assets()
        result["write_targets_acl"] = check_target_rights()
    except (OSError, ValueError) as exc:
        result["stopped_at"] = type(exc).__name__
    return result


def bind_worker_input(api23, owner_record, cap, clock, env, workdir):
    """Construct the 41 acquisition callback with checks on the actual suspended child."""
    import os
    creator = make_creator(api23, cap, clock)
    config = INV / "G0-81-38/g1-resource-candidate.json"
    specification = pre.pinned(config, pre.CANDIDATE)
    executable = os.path.normcase(os.path.normpath(specification["resolved_engine"]))
    expected_env = specification["environment_candidate"]
    if workdir != expected_env["STRATA_WORKSPACE"] or any(
            env.get(name) != value for name, value in expected_env.items()):
        raise ValueError("FINAL_ENV_PIN")
    if set(env) - set(expected_env) - {"SYSTEMROOT", "WINDIR", "PATH", "COMSPEC"}:
        raise ValueError("FINAL_ENV_EXTRA")
    system = r"C:\Windows"
    expected_path = os.pathsep.join((str(Path(executable).parent), system + r"\System32", system))
    if (env.get("SYSTEMROOT") != system or env.get("PATH", "").casefold() != expected_path.casefold()
            or env.get("WINDIR", system) != system
            or env.get("COMSPEC", system + r"\System32\cmd.exe") != system + r"\System32\cmd.exe"):
        raise ValueError("FINAL_WINDOWS_ENV")

    def verify(process, thread):
        return (process is creator.native.process and thread is creator.native.thread
                and os.path.normcase(os.path.normpath(api23.child_image(process))) == executable
                and api23.owner_matches(owner_record, process) is True)

    def prepare(register):
        return creator.prepare(register, config, env, workdir, verify)

    return prepare


def bind_sampler(hardware, close_by, reserve, baseline_ssd, ssd_budget, record, clock):
    """41 supervisor callback. Preserve structured observations, never stderr."""
    def observe_and_allow(native, deadline):
        cutoff = min(deadline, close_by)
        if clock() >= cutoff:
            return False
        process = native.process if native is not None else None
        observation = resource_reader(hardware, process)
        record(asdict(observation))
        return (clock() < cutoff and
                pre.monitor_permits(sample=observation, reserve=reserve,
                                    initial_ssd_read_bytes=baseline_ssd,
                                    max_ssd_read_bytes=ssd_budget))
    return observe_and_allow
