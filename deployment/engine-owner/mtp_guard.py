"""Hold the MTP files named by the already verified projection."""
import re
from pathlib import Path

from site_settings import qwen4_model_root


def retain_assets(handles, projection, pin):
    args = projection['argv_projection']
    if args.count('--mtp') != 1 or args.index('--mtp') + 1 >= len(args):
        raise ValueError('MTP_OPTION')
    base = qwen4_model_root()
    root = Path(args[args.index('--mtp') + 1])
    if not root.is_absolute() or '..' in root.parts or root == base or not root.is_relative_to(base):
        raise ValueError('MTP_ROOT')
    from startup_gate import safe
    safe(root)
    expected = projection['mtp_assets']
    if type(expected) is not dict or len(expected) != 5:
        raise ValueError('MTP_INVENTORY')
    for name, item in expected.items():
        if (type(name) is not str or not name or Path(name).name != name or name in ('.', '..')
                or ':' in name or type(item) is not dict or set(item) != {'bytes', 'sha256'}
                or type(item['bytes']) is not int or item['bytes'] <= 0
                or type(item['sha256']) is not str or not re.fullmatch('[0-9a-f]{64}', item['sha256'])):
            raise ValueError('MTP_RECORD')
    if {path.name for path in root.iterdir()} != set(expected):
        raise ValueError('MTP_INVENTORY')
    for name, item in expected.items():
        path = safe(root / name)
        info = path.stat()
        if not path.is_file() or info.st_nlink != 1 or info.st_size != item['bytes']:
            raise ValueError('MTP_METADATA')
        pin(handles, path, item['sha256'])
