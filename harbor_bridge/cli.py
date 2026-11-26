"""Trusted subprocess boundary. The Runtime interpreter is operator-configured."""
from pathlib import Path
import subprocess


def invoke(command, workspace, *, env, timeout, data=None):
    workspace = Path(workspace).resolve(strict=True)
    if (not workspace.is_dir() or type(command) not in (list, tuple) or not command
            or any(type(arg) is not str or not arg or '\0' in arg for arg in command)
            or not Path(command[0]).is_absolute() or not Path(command[0]).is_file()):
        raise ValueError('Expected an absolute Runtime executable and a workspace')
    return subprocess.run(command, cwd=workspace, env=env, timeout=timeout, input=data,
                          capture_output=True, shell=False)
