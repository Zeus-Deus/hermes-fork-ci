"""Hosted pytest layout: each upstream per-file attempt owns its disk temp root."""
import os
from pathlib import Path


def pytest_load_initial_conftests(early_config, args):
    # Don't allow a controller option to redirect pytest's recursive base cleanup to a shared dir.
    raw = os.environ.get('PYTEST_DEBUG_TEMPROOT', '')
    root = Path(raw).resolve()
    if (not raw or not root.is_dir() or root.name[:2] not in ('r-', 'p-')  # one file's attempt, or one pooled batch
            or root.parent != Path('/var/tmp') / ('hermes-pytest-' + str(os.getuid()))
            or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077):
        raise ValueError('missing private per-attempt test directory')
    base = root / 'pytest'
    if base.exists() or base.is_symlink() or any(a.startswith('--basetemp') for a in args):
        raise ValueError('test base already occupied')
    # pytest otherwise adds redundant user/run directories inside the private per-attempt directory.
    args.extend(['--basetemp', str(base)])
