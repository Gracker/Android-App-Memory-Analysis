#!/usr/bin/env python3

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def find_adb():
    executable = 'adb.exe' if os.name == 'nt' else 'adb'
    candidates = [shutil.which(executable)]
    for variable in ('ANDROID_HOME', 'ANDROID_SDK_ROOT'):
        if os.environ.get(variable):
            candidates.append(Path(os.environ[variable]) / 'platform-tools' / executable)
    if sys.platform == 'darwin':
        candidates.append(Path(__file__).with_name('adb'))
    return next((str(path) for path in candidates if path and os.access(path, os.X_OK)), executable)


def process_name(value):
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.]*(?::[A-Za-z0-9_.]+)?', value):
        raise ValueError('Invalid Android process name')
    return value


def run_adb_command(adb_path, arguments, timeout=30):
    try:
        result = subprocess.run(
            [find_adb() if adb_path == 'adb' else adb_path, *arguments],
            capture_output=True,
            text=True, errors="replace",
            timeout=timeout,
        )
        stdout = result.stdout if result.stdout else ""
        stderr = result.stderr.strip() if result.stderr else ""
        return stdout, result.returncode, stderr
    except subprocess.TimeoutExpired:
        return "", -1, f"timeout ({timeout}s)"
    except Exception as error:
        return "", -1, str(error)


def run_adb_shell(adb_path, command, timeout=30):
    return run_adb_command(adb_path, ['shell', command], timeout)


def read_first_successful_shell_output(adb_path, commands, timeout=60):
    last_error = ""
    for command in commands:
        output, return_code, stderr = run_adb_shell(adb_path, command, timeout)
        if return_code == 0 and output.strip():
            return output, ""
        if stderr:
            last_error = stderr
        elif output.strip():
            last_error = output.strip()
    return "", last_error


def smaps_shell_commands(pid):
    return [
        f'cat /proc/{pid}/smaps',
        f'su -c "cat /proc/{pid}/smaps"',
        f'su 0 cat /proc/{pid}/smaps',
    ]


def read_smaps_with_shell(shell_executor, pid, timeout=60):
    last_error = ""
    for command in smaps_shell_commands(pid):
        output, return_code = shell_executor(command, timeout)
        if return_code == 0 and output.strip():
            return output, ""
        if output.strip():
            last_error = output.strip()
    return "", last_error


def read_smaps_with_adb(adb_path, pid, timeout=60):
    return read_first_successful_shell_output(adb_path, smaps_shell_commands(pid), timeout)


def dmabuf_shell_commands():
    return [
        'cat /sys/kernel/debug/dma_buf/bufinfo',
        'su -c "cat /sys/kernel/debug/dma_buf/bufinfo"',
        'su 0 cat /sys/kernel/debug/dma_buf/bufinfo',
    ]


def read_dmabuf_with_adb(adb_path, timeout=60):
    return read_first_successful_shell_output(adb_path, dmabuf_shell_commands(), timeout)


def read_dmabuf_with_shell(shell_executor, timeout=60):
    last_error = ""
    for command in dmabuf_shell_commands():
        output, return_code = shell_executor(command, timeout)
        if return_code == 0 and output.strip():
            return output, ""
        if output.strip():
            last_error = output.strip()
    return "", last_error


def parse_ps_processes(ps_output):
    processes = []
    lines = ps_output.splitlines()
    if not lines:
        return processes
    header = lines[0].split()
    if 'PID' not in header:
        return processes
    pid_col = header.index('PID')
    name_col = next((header.index(key) for key in ('NAME', 'CMD', 'COMMAND', 'CMDLINE', 'ARGS') if key in header), None)
    if name_col is None:
        return processes
    user_col = next((header.index(key) for key in ('USER', 'UID') if key in header), None)
    for line in lines[1:]:
        parts = line.split()
        if len(parts) <= max(pid_col, name_col) or not parts[pid_col].isdigit():
            continue
        user = parts[user_col] if user_col is not None and user_col < len(parts) else ''
        processes.append((int(parts[pid_col]), user, parts[name_col]))
    return processes


def list_processes_with_adb(adb_path):
    for command in ('ps -A', 'ps'):
        output, return_code, _ = run_adb_shell(adb_path, command, timeout=30)
        if return_code != 0 or not output.strip():
            continue
        return parse_ps_processes(output)
    return []


def resolve_process_with_shell(shell_executor, package_name, selected_pid=None):
    process_name(package_name)
    output, code = shell_executor(f'pidof {package_name}', 20)
    pids = output.split()
    if code == 0 and pids and all(pid.isdigit() for pid in pids):
        exact = [(int(pid), package_name) for pid in pids]
        if selected_pid is None or any(pid == selected_pid for pid, _ in exact):
            return _select_process(exact, selected_pid)
    for command in ('ps -A', 'ps'):
        output, code = shell_executor(command, 30)
        entries = parse_ps_processes(output)
        if code == 0 and entries:
            matches = [(pid, name) for pid, _, name in entries
                       if name == package_name or name.startswith(package_name + ':')]
            if selected_pid is None:
                exact = [item for item in matches if item[1] == package_name]
                matches = exact or matches
            return _select_process(matches, selected_pid)
    raise ValueError('Could not read device process list')


def _select_process(matches, selected_pid):
    if selected_pid is not None:
        matches = [item for item in matches if item[0] == selected_pid]
        if not matches:
            raise ValueError(f'PID {selected_pid} does not match the requested process')
    if len(matches) > 1:
        raise ValueError(f'Multiple matching processes: {matches}; select a PID explicitly')
    return matches[0] if matches else (None, None)


def resolve_pid_with_shell(shell_executor, package_name, selected_pid=None):
    return resolve_process_with_shell(shell_executor, package_name, selected_pid)[0]


def resolve_pid_with_adb(adb_path, package_name):
    def shell_executor(command, timeout):
        output, return_code, _ = run_adb_shell(adb_path, command, timeout)
        return output, return_code

    return resolve_pid_with_shell(shell_executor, package_name)
