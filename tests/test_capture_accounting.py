"""End-to-end contracts for heterogeneous Android memory observations."""
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.android_shell_utils import parse_ps_processes, resolve_pid_with_shell
from tools.dmabuf_parser import parse_dmabuf_bufinfo, parse_process_dmabuf
from tools.gfxinfo_parser import GfxinfoParser, graphics_memory
from tools.hprof_capture import complete_heap_dump
from tools.hprof_parser import HprofParser
from tools.live_dumper import LiveDumper
from tools.memory_analyzer import MemoryAnalyzer
from tools.meminfo_parser import MeminfoParser
from tools.smaps_parser import parse_smaps_summary


ROOT = Path(__file__).resolve().parents[1]
PROCESS_DMA = """ example:42
Name Rss Pss nr_procs Inode Exporter
surface 128 kB 64 kB 2 101 system-uncached
another surface 16 kB 8 kB 2 102 system-uncached
PROCESS TOTAL 144 kB 72 kB
dmabuf total: 2000 kB kernel_rss: 128 kB
"""
SYSTEM_DMA = """DMA-BUF per-buffer stats
Dmabuf Inode | Size(bytes) | Exporter Name |
101 | 131072 | system-uncached
102 | 16384 | system-uncached
DMA-BUF exporter stats
system-uncached | 2 | 147456
Total DMA-BUF count: 2, Total DMA-BUF size(bytes): 147456
"""


class CaptureAccountingTests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "analyze.py"), *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True)

    def test_pid_selection_uses_header_and_requires_disambiguation(self):
        ps = "PID PPID USER NAME\n42 9 u12_a3 com.example:worker\n57 1 u12_a3 com.example\n"
        self.assertEqual((42, "u12_a3", "com.example:worker"), parse_ps_processes(ps)[0])
        child_ps = "PID PPID USER NAME\n42 9 u12_a3 com.example:worker\n"
        self.assertEqual(42, resolve_pid_with_shell(lambda cmd, _: (child_ps, 0) if cmd == 'ps -A' else ('', 1), 'com.example'))
        self.assertEqual(57, resolve_pid_with_shell(lambda cmd, _: (ps, 0) if cmd == 'ps -A' else ('', 1), 'com.example'))
        shell = lambda *_: ('57 77', 0)
        with self.assertRaises(ValueError):
            resolve_pid_with_shell(shell, 'com.example')
        self.assertEqual(77, resolve_pid_with_shell(shell, 'com.example', 77))
        with self.assertRaises(ValueError):
            resolve_pid_with_shell(shell, 'com.example', 42)

    def test_selected_adb_transport_is_pinned(self):
        with patch('tools.live_dumper.run_adb_command', side_effect=[
            ('serial-1\n', 0, ''), ('device\n', 0, ''), ('ok', 0, '')
        ]) as run:
            dumper = LiveDumper('test-adb', 'serial-1')
            self.assertTrue(dumper.device_connected)
            dumper._adb_shell('getconf PAGE_SIZE')
        for call in run.call_args_list:
            self.assertEqual(['-s', 'serial-1'], call.args[1][:2])

    def test_process_and_system_dmabuf_accounting(self):
        system = parse_dmabuf_bufinfo(SYSTEM_DMA)
        self.assertEqual(147456, system.exporters['system-uncached']['size_bytes'])
        self.assertEqual(2, len(system.entries))
        with self.assertRaises(ValueError):
            parse_dmabuf_bufinfo('Unable to read DMA-BUF sysfs stats\n' + SYSTEM_DMA)
        data = parse_process_dmabuf(PROCESS_DMA, expected_pid=42)
        self.assertEqual(144, data['referenced_kb'])
        self.assertEqual(72, data['reported_pss_kb'])
        self.assertEqual(2, data['exporters']['system-uncached']['count'])
        self.assertIsNone(parse_process_dmabuf(PROCESS_DMA, expected_pid=55))
        self.assertIsNone(parse_process_dmabuf(SYSTEM_DMA))

    def test_length_delimited_hprof_extensions_and_incomplete_segments(self):
        header = b'JAVA PROFILE 1.0.3\0' + struct.pack('>IQ', 4, 0)
        extension = struct.pack('>BII', 0xa0, 0, 8) + bytes(8)
        segment = struct.pack('>BII', 0x1c, 0, 0)
        end = struct.pack('>BII', 0x2c, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'heap.hprof'
            for payload, valid in ((struct.pack('>BII', 0x0c, 0, 0), True), (extension + segment + end, True), (extension + segment, False),
                                   (extension[:-1], False)):
                path.write_bytes(header + payload)
                self.assertEqual(valid, complete_heap_dump(path))
                self.assertEqual(valid, HprofParser(str(path), verbose=False).parse_basic())

    def test_gfx_memory_samples_are_separate(self):
        data = GfxinfoParser((ROOT / 'demo/smaps_sample/gfxinfo.txt').read_text()).parse()
        gpu = graphics_memory(data)
        self.assertEqual(54432, gpu['imported_gralloc_kb'])
        self.assertEqual(54000, gpu['allocator_estimate_kb'])
        self.assertEqual(4450992, gpu['hwui_gpu_bytes'])
        self.assertEqual(int(170.62 * 1024), gpu['purgeable_bytes'])
        self.assertIn('Buffer Object', [cache['name'] for cache in gpu['caches']])
        gpu = graphics_memory(GfxinfoParser('Total GPU memory usage: 256 bytes').parse())
        self.assertEqual(256, gpu['hwui_gpu_bytes'])
        self.assertIsNone(gpu['imported_gralloc_kb'])
        self.assertIsNone(gpu['purgeable_bytes'])

    def test_smaps_reports_observed_fields_and_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'smaps'
            path.write_text('1000-2000 rw-p 0000 00:00 0 [heap]\nPss: 4 kB\nRss: 8 kB\nPrivate_Dirty: 0 kB\nKernelPageSize: 4 kB\n'
                            '2000-6000 rw-p 0000 00:00 0\nPss: 16 kB\nRss: 16 kB\nKernelPageSize: 16 kB\n')
            metrics = parse_smaps_summary(path)['page_metrics']
        self.assertEqual({'Rss': 24, 'Private_Dirty': 0}, metrics['observed_kb'])
        self.assertEqual(1, metrics['vmas_reporting']['Private_Dirty'])
        self.assertEqual({4: 1, 16: 1}, metrics['kernel_page_size_kb_vma_counts'])

    def test_legacy_meminfo_and_conflicting_processes(self):
        mem = MeminfoParser(' App Summary\n Java Heap: 24\n Native Heap: 48\n').parse()
        self.assertEqual(24, mem.java_heap_pss)
        self.assertEqual(48, mem.native_heap_pss)
        with self.assertRaises(ValueError):
            MeminfoParser('** MEMINFO in pid 1 [a] **\n** MEMINFO in pid 2 [b] **').parse()

    def test_other_memtrack_is_counted_once_and_separately_from_graphics(self):
        sample = (ROOT / 'demo/smaps_sample/meminfo.txt').read_text()
        line = next(line for line in sample.splitlines() if 'GL mtrack' in line and 'EGL' not in line)
        sample = sample.replace(line, line + '\n' + line.replace('GL mtrack', 'Other mtrack'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'meminfo.txt'
            path.write_text(sample)
            analyzer = MemoryAnalyzer()
            self.assertTrue(analyzer.analyze_meminfo(path))
            graphics = analyzer._graphics_total_kb({'graphics_smaps_total_kb': 0})
            self.assertEqual(54432 + 832, graphics)
            self.assertEqual(graphics + 832, analyzer.meminfo_data['memtrack_total_kb'])

    def test_public_panorama_and_ai_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'process_dmabuf.txt').write_text(PROCESS_DMA)
            (root/'dmabuf_debug.txt').write_text(SYSTEM_DMA)
            for command in ('panorama', 'ai-context'):
                response = self.cli(command, '-d', root, *(['--json'] if command == 'panorama' else []))
                self.assertEqual(0, response.returncode, response.stderr)
                data = json.loads(response.stdout)
                if command == 'panorama':
                    self.assertEqual(144, data['process_dmabuf']['referenced_kb'])
                    self.assertEqual('system', data['dmabuf_context']['scope'])
                    self.assertIsNone(data['native_tracking']['untracked_mb'])
                else:
                    raw = next(a for a in data['evidence']['artifacts'] if a['artifact_type'] == 'process_dmabuf' and a['status'] == 'ok')
                    self.assertEqual(72, raw['metadata']['reported_pss_kb'])

    def test_diff_compares_gpu_and_smaps_domains(self):
        response = self.cli('diff', '-b', ROOT/'demo/smaps_sample', '-a', ROOT/'demo/smaps_sample', '--json')
        self.assertEqual(0, response.returncode, response.stderr)
        rows = {row['name']: row for row in json.loads(response.stdout)['memory_diffs']}
        self.assertEqual(0, rows['Gralloc imported']['diff'])
        self.assertGreater(rows['smaps Rss']['before'], 0)
        self.assertGreater(rows['HWUI GPU']['after'], 0)

    def test_diff_requires_comparable_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertNotEqual(0, self.cli('diff', '-a', tmp, '-b', ROOT/'demo/smaps_sample', '--json').returncode)
