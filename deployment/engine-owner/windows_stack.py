"""Bind the PC70 Windows monitor and fixed Strata entry to a deployment manifest."""
from hashlib import sha256
from itertools import chain
from pathlib import Path
from types import ModuleType, SimpleNamespace
import json
import os
import re
import sys

import startup_gate
from qwen4_frames import require

ROOT_NAME = 'deployment/engine-owner/'
MODULE_NAMES = (
    'g1_limits', 'g1_control', 'g1_review', 'helper_completion',
    'helper_wiring', 'g1_windows', 'g1_parent', 'g1_resources', 'g1_provenance', 'mtp_guard',
    'ple_mode', 'g1_engine',
)
OFFLINE = {'STRATA_OFFLINE', 'STRATA_NO_ACQUIRE', 'STRATA_NO_BUNDLED_ENGINE',
           'STRATA_REQUIRE_SIGNED_COMPONENTS'}
WRITABLE_DIRS = {
    'APPDATA', 'CUDA_CACHE_PATH', 'LOCALAPPDATA', 'STRATA_DATA_DIR', 'STRATA_HOME',
    'STRATA_INSTALL_DIR', 'STRATA_PROFILE_DIR', 'STRATA_RUNTIME_DIR', 'STRATA_WORKSPACE',
    'TEMP', 'TMP',
}
SETTINGS = {'STRATA_SETTINGS_FILE', 'STRATA_TERMINAL_SETTINGS_FILE'}
ASSET_DIRS = {'STRATA_COMPONENTS_DIR', 'STRATA_CONTROL_DIR', 'STRATA_MODELS_DIR'}


def check_environment(environment, runtime):
    require(type(environment) is dict
            and set(environment) == OFFLINE | WRITABLE_DIRS | SETTINGS | ASSET_DIRS | {'STRATA_RAM_KEEP_GIB'}
            and all(type(value) is str and value and '\x00' not in value for value in environment.values()),
            'engine_environment')
    require(all(environment[name] == '1' for name in OFFLINE), 'engine_offline')
    runtime = startup_gate.safe(runtime)
    require(runtime.is_dir() and not runtime.drive.startswith('\\'), 'native_runtime_location')
    for name in sorted(WRITABLE_DIRS | SETTINGS):
        path = Path(environment[name])
        require(path != runtime and path.is_relative_to(runtime) and '..' not in path.parts
                and all(':' not in part for part in path.parts[1:]),
                'engine_write_outside_runtime')
        if name in SETTINGS:
            require(startup_gate.safe(path.parent).is_dir(), 'engine_settings_directory')
            try:
                path.lstat()
            except FileNotFoundError:
                pass
            else:
                require(startup_gate.safe(path).is_file(), 'engine_settings_path')
        else:
            require(startup_gate.safe(path).is_dir(), 'engine_writable_directory')
    for name in sorted(ASSET_DIRS):
        path = startup_gate.safe(Path(environment[name]))
        require(path.is_dir() and not path.drive.startswith('\\'), 'engine_assets_directory')


def load_verified_modules(sources):
    """Execute the checked source bytes without resolving these modules on disk again."""
    require(not set(sources) & sys.modules.keys(), 'windows_stack_name_collision')
    loaded = {}
    try:
        for name, (path, raw) in sources.items():
            require(name not in sys.modules, 'windows_stack_name_collision')
            module = ModuleType(name)
            module.__file__ = str(path)
            loaded[name] = sys.modules[name] = module
            exec(compile(raw, str(path), 'exec', dont_inherit=True), vars(module))
    except BaseException:
        for name, module in loaded.items():
            if sys.modules.get(name) is module:
                del sys.modules[name]
        raise
    return loaded


def open_stack(root, review, files, runtime):
    prefix = root.parents[1]
    def verified(name):
        path = startup_gate.safe(prefix / name)
        raw = path.read_bytes()
        require(name in files and sha256(raw).hexdigest() == files[name], 'windows_stack_pin')
        return path, raw

    sources = {name: verified(ROOT_NAME + name + '.py') for name in MODULE_NAMES}
    projection, raw = verified(ROOT_NAME + 'projection.json')
    require(sha256(raw).hexdigest() == review['projection'], 'projection_scope')
    plan = json.loads(raw)
    argv = plan['argv_projection']
    require(type(argv) is list and all(type(arg) is str for arg in argv), 'engine_arguments')
    def option(name):
        require(argv.count(name) == 1 and argv.index(name) + 1 < len(argv), 'engine_argument')
        return argv[argv.index(name) + 1]
    require(plan.get('gsq_build') == 'GSQ-RCO-IQ3_XXS'
            and Path(plan.get('resolved_engine', '')).name.lower() == 'strata.exe'
            and option('--max-context') == '131072' and option('--kv') == 'int8'
            and option('--ple-io') == 'direct' and Path(option('--ple-gguf')).drive.upper() == 'D:'
            and '--mmap-experts' in argv, 'engine_configuration')
    check_environment(plan.get('environment_candidate'), runtime)
    pack = Path(option('--pack'))
    roots = {Path(option(name)).name: Path(option(name)) for name in
             ('--native', '--native-dense-gguf', '--ple-gguf', '--expert-profile')}
    assets = plan.get('asset_records')
    require(type(assets) is dict and roots.keys() <= assets.keys()
            and any(name.startswith('pack/') for name in assets), 'asset_inventory')
    bindings = []
    for name, item in assets.items():
        require(type(item) is dict and type(item.get('bytes')) is int and item['bytes'] > 0
                and type(item.get('sha256')) is str and re.fullmatch('[0-9a-f]{64}', item['sha256']), 'asset_pin')
        if name in roots:
            path = roots[name]
        else:
            relative = Path(name)
            require(not relative.is_absolute() and '..' not in relative.parts and relative.parts[0] == 'pack',
                    'asset_relative_path')
            path = pack.joinpath(*relative.parts[1:])
        require(path.is_absolute(), 'asset_path')
        bindings.append((path, item['bytes'], item['sha256']))
    stack = load_verified_modules(sources)
    wiring, engine = stack['helper_wiring'], stack['g1_engine']
    limits, parent = stack['g1_limits'], stack['g1_parent']
    resources, provenance = stack['g1_resources'], stack['g1_provenance']
    bootstrap = startup_gate.safe(parent._BOOTSTRAP)
    bootstrap_name = bootstrap.relative_to(prefix).as_posix()
    _, bootstrap_raw = verified(bootstrap_name)
    require(sha256(bootstrap_raw).hexdigest() == review['bootstrap']
            and provenance.CHILD_PINS['g1_child.py'] == review['bootstrap'], 'bootstrap_scope')
    require(re.fullmatch('[0-9a-f]{64}', review['engine']), 'engine_pin')
    engine.CANDIDATE, engine.CANDIDATE_SHA, engine.ENGINE_SHA = projection, review['projection'], review['engine']
    expected = {key: review[key] for key in ('bootstrap', 'projection', 'engine')}
    dependencies = tuple(ROOT_NAME + name + '.py' for name in MODULE_NAMES)

    retained = []

    def verify_inputs():
        require(len(retained) == 1 + len(bindings) + len(plan['mtp_assets']), 'asset_custody_missing')
        for path, stream, original in retained:
            current = startup_gate.safe(path).stat()
            require(not stream.closed and os.path.samestat(original, current)
                    and os.path.samestat(original, os.fstat(stream.fileno()))
                    and original.st_size == current.st_size and original.st_mtime_ns == current.st_mtime_ns,
                    'asset_custody_drift')
        for name in chain(dependencies, (bootstrap_name, ROOT_NAME + 'projection.json')):
            verified(name)
        return True

    def warm(handles):
        require(not retained, 'already_held')
        def hold(scope, path, pin):
            path = startup_gate.safe(path)
            stream = scope.enter_context(wiring.r3.locked_file(path))
            info = os.fstat(stream.fileno())
            require(path.stat().st_size == info.st_size and os.path.samestat(info, path.stat()),
                    'asset_identity')
            import hashlib
            require(hashlib.file_digest(stream, 'sha256').hexdigest() == pin, 'asset_digest')
            retained.append((path, stream, info))

        hold(handles, Path(plan['resolved_engine']), review['engine'])
        for path, size, pin in bindings:
            require(startup_gate.safe(path).stat().st_size == size, 'asset_length')
            hold(handles, path, pin)
        stack['mtp_guard'].retain_assets(handles, plan, hold)
        verify_inputs()

    def retain_inputs(handles):
        verify_inputs()
        for name in chain(dependencies, (bootstrap_name, ROOT_NAME + 'projection.json')):
            wiring.r3.pin(handles, prefix / name, files[name])

    def claim_once(folder, permit):
        data = json.dumps({
            'operation': permit.operation, 'request': permit.request_id,
            'release': permit.release_sha, 'wire': permit.wire,
        }, separators=(',', ':')).encode('ascii')
        engine.record_once(folder, 'gen-grant.json', data)
        return True

    return SimpleNamespace(
        wiring=wiring, review=stack['g1_review'], deadlines=limits.Deadlines,
        cancellation=stack['g1_control'].OwnerCancellation,
        parent_wiring=parent.parent_wiring, observation=provenance.Observation,
        resources=resources.Resources, await_ready=engine.await_ready,
        owner_record=lambda keep: wiring.r3.pin(keep, wiring.r3.OWNER, wiring._OWNER_PIN, capture=True),
        engine_acquisition=engine.EngineAcquisition, claim_once=claim_once,
        warm=warm, verify_inputs=verify_inputs, retain_inputs=retain_inputs, binding=lambda: dict(expected),
    )

