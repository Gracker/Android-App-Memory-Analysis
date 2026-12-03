"""Transfer complete Android heap dumps without exposing a partial local file."""
import os
from pathlib import Path
import struct
import tempfile
import time
import uuid


def complete_heap_dump(path):
    with open(path, 'rb') as handle:
        size = os.fstat(handle.fileno()).st_size
        header = handle.read(19)
        if not header.startswith(b'JAVA PROFILE 1.0.') or not header.endswith(b'\0'):
            return False
        fields = handle.read(12)
        if len(fields) != 12 or int.from_bytes(fields[:4], 'big') not in (4, 8):
            return False
        saw_heap = segmented = False
        while handle.tell() < size:
            record = handle.read(9)
            if len(record) != 9:
                return False
            tag, _, length = struct.unpack('>BII', record)
            if length > size - handle.tell():
                return False
            handle.seek(length, os.SEEK_CUR)
            if tag in (0x0c, 0x1c):
                saw_heap = True
                segmented = tag == 0x1c
            elif tag == 0x2c:
                if length:
                    return False
                segmented = False
        return saw_heap and not segmented


def capture_heap(pid, destination, shell, pull, timeout):
    """Return an error description, or None after an atomic successful transfer."""
    pid = int(pid)
    if pid <= 0:
        raise ValueError("Expected a positive Android PID")
    destination = Path(destination)
    remote = f'/data/local/tmp/memory-{uuid.uuid4().hex}.hprof'
    with tempfile.TemporaryDirectory(dir=str(destination.parent)) as staging:
        partial = Path(staging) / 'heap.hprof'
        try:
            output, code, error = shell(f'am dumpheap {pid} {remote}', timeout)
            if code or output.lstrip().lower().startswith(('error:', 'exception')):
                return error or output or 'am dumpheap failed'
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                remaining = max(1, int(deadline - time.monotonic()))
                if pull(remote, str(partial), remaining) and complete_heap_dump(partial):
                    os.replace(partial, destination)
                    return None
                time.sleep(1)
            return 'Timed out waiting for a complete Android heap dump'
        finally:
            shell(f'rm -f {remote}', 10)
