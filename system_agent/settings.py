"""Read private YAML settings shared by CLI and MCP entry points."""
import os
from pathlib import Path
import yaml


def load(path):
    path=Path(path).expanduser()
    if not path.exists():return {}
    with path.open() as stream:
        stat=os.fstat(stream.fileno())
        if stat.st_uid!=os.getuid() or stat.st_mode & 0o077:
            raise PermissionError('config.yml requires owner-only permissions: chmod 600')
        value=yaml.safe_load(stream) or {}
    if not isinstance(value,dict):raise ValueError('config must be a mapping')
    return value
