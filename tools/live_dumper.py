#!/usr/bin/env python3
# -*- coding:utf-8 -*-
"""
Android 内存全景 Dump 工具

一键从手机采集所有内存相关数据：
- hprof: Java 堆快照
- smaps: 进程内存映射
- showmap: 进程内存映射摘要
- meminfo: dumpsys meminfo 输出（含 Native Allocations）
- gfxinfo: dumpsys gfxinfo 输出（GPU/Graphics）
- Android 17: exit-info 与 memory-limiter raw evidence

在同一诊断窗口按顺序采集，并记录各来源结果。
"""

import argparse
import os
import sys
import re
import tempfile
from datetime import datetime


if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.android_shell_utils import (
    find_adb,
    process_name,
    run_adb_command,
    parse_ps_processes,
    read_smaps_with_shell,
    resolve_pid_with_shell,
    resolve_process_with_shell,
)
from tools.hprof_capture import capture_heap
from tools.dmabuf_parser import collect_system_dmabuf, parse_process_dmabuf
from android_memory_ai.capture_manifest import build_capture_manifest, write_capture_manifest


class LiveDumper:
    """一键内存数据采集器"""

    def __init__(self, adb_path=None, serial=None):
        self.adb = adb_path or find_adb()
        self.serial = serial or os.environ.get('ANDROID_SERIAL')
        serial_value, code, error = self._adb(['get-serialno'], 10)
        if code == 0 and serial_value.strip() not in ('', 'unknown'):
            self.serial = serial_value.strip()
            state, code, error = self._adb(['get-state'], 10)
            self.device_connected = code == 0 and state.strip() == 'device'
        else:
            self.device_connected = False
        if not self.device_connected:
            print(error or 'Device unavailable. Use --serial to select an authorized device.', file=sys.stderr)

    def _adb(self, args, timeout):
        target = ['-s', self.serial] if self.serial else []
        return run_adb_command(self.adb, target + args, timeout)

    def _adb_shell(self, cmd, timeout=30):
        output, code, error = self._adb_shell_full(cmd, timeout)
        return output or error, code

    def _adb_shell_full(self, cmd, timeout=30):
        return self._adb(['shell', cmd], timeout)

    def _adb_shell_with_error_output(self, cmd, timeout=30):
        """Adapt full shell results for fallback readers without discarding stderr."""
        output, return_code, error = self._adb_shell_full(cmd, timeout=timeout)
        return output if output.strip() else error, return_code

    def _adb_pull(self, remote_path, local_path, timeout=60):
        """拉取文件到本地"""
        _, code, _ = self._adb(['pull', remote_path, local_path], timeout)
        return code == 0

    def get_pid(self, package_name, selected_pid=None):
        return resolve_pid_with_shell(self._adb_shell, package_name, selected_pid)

    def _write_artifact(self, output_path, content):
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(content)

    def _write_collection_error(self, error_path, command, detail):
        if not error_path:
            return
        message = detail.strip() if detail and detail.strip() else "command returned no usable output"
        self._write_artifact(error_path, f"command: {command}\n{message}\n")

    def _preserve_error_result(self, results, files, artifact_type):
        error_key = f'{artifact_type}_error'
        error_path = files.get(error_key)
        if error_path and os.path.isfile(error_path):
            results[error_key] = error_path

    def _read_artifact_value(self, path):
        if not path or not os.path.exists(path):
            return ""
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                return f.read().strip()
        except OSError:
            return ""

    def dump_shell_artifact(self, command, output_path, timeout=30, error_path=None):
        """Dump raw shell output. Failures are archived but do not stop collection."""
        output, ret, stderr = self._adb_shell_full(command, timeout=timeout)
        if output.strip() or ret == 0:
            self._write_artifact(output_path, output)
        if ret != 0 and error_path:
            error = stderr.strip() or output.strip() or f"command failed: {command}"
            self._write_artifact(error_path, error + "\n")
        return ret == 0 and bool(output.strip())

    def dump_device_context(self, files):
        """Collect stable device context before PID-dependent artifacts."""
        results = {}
        context_commands = {
            'build_fingerprint': 'getprop ro.build.fingerprint',
            'android_release': 'getprop ro.build.version.release',
            'android_sdk': 'getprop ro.build.version.sdk',
            'page_size': 'getconf PAGE_SIZE',
        }
        for name, command in context_commands.items():
            if self.dump_shell_artifact(command, files[name]):
                results[name] = files[name]
        return results

    def dump_package_context(self, package_name, files):
        """Collect package/process context even if the target process is gone."""
        results = {}
        package_commands = {
            'package_uid': f'cmd package list packages -U {package_name}',
            'processes': 'ps -A',
            'activity_processes': 'dumpsys activity processes',
            'exit_info': f'dumpsys activity exit-info {package_name}',
            'memory_limiter_status': 'am memory-limiter status',
        }
        for name, command in package_commands.items():
            error_path = files.get(f'{name}_error')
            if self.dump_shell_artifact(command, files[name], timeout=30, error_path=error_path):
                results[name] = files[name]
            elif error_path and os.path.exists(error_path):
                results[f'{name}_error'] = error_path
        return results

    def list_running_apps(self):
        """列出正在运行的应用"""
        if not self.device_connected:
            print("错误: 未检测到已连接的设备")
            return []

        output, ret = self._adb_shell('ps -A')
        if ret != 0 or not output.strip():
            output, ret = self._adb_shell('ps')
        if ret != 0:
            print("获取进程列表失败")
            return []

        apps = []
        system_apps = []
        for pid, user, process_name in parse_ps_processes(output):
            if process_name.startswith('[') or process_name.startswith('/'):
                continue
            if 'android.hardware.' in process_name:
                continue
            if process_name.startswith('.'):
                continue
            if '.' not in process_name:
                continue

            is_user_app = re.fullmatch(r'u\d+_a\d+', user)
            if is_user_app:
                apps.append((pid, process_name))
            else:
                system_apps.append((pid, process_name))

        return sorted(apps, key=lambda x: x[1]) + sorted(system_apps, key=lambda x: x[1])

    def dump_showmap(self, pid, output_path, error_path=None):
        """Dump showmap when available."""
        command = f'showmap {pid}'
        output, ret, error = self._adb_shell_full(command, timeout=60)
        if ret == 0 and output.strip():
            self._write_artifact(output_path, output)
            return True
        self._write_collection_error(error_path, command, error or output)
        return False

    def dump_smaps(self, pid, output_path, error_path=None, package=None):
        """Dump smaps"""
        if package:
            out, code, _ = self._adb_shell_full(f'run-as {package} cat /proc/{pid}/smaps', 60)
            if code == 0 and out.strip():
                self._write_artifact(output_path, out)
                return True
        output, error = read_smaps_with_shell(
            self._adb_shell_with_error_output,
            pid,
            timeout=60,
        )
        if output:
            self._write_artifact(output_path, output)
            return True
        self._write_collection_error(error_path, f'cat /proc/{pid}/smaps', error)
        return False

    def dump_process_report(self, command, marker, pid, package, output_path, error_path):
        output, code, error = self._adb_shell_full(command, timeout=30)
        identities = re.findall(marker + r' (\d+) \[([^\]]+)\]', output, re.I)
        if code == 0 and identities == [(str(pid), package)]:
            self._write_artifact(output_path, output)
            return True
        self._write_collection_error(error_path, command, error or 'Expected process identity missing from report')
        return False

    def dump_zram_swap(self, output_path, error_path=None):
        """
        Dump zRAM/Swap 信息
        
        采集:
        - /proc/swaps
        - /sys/block/zram*/disksize
        - /sys/block/zram*/mm_stat
        - /sys/block/zram*/stat
        """
        lines = []
        
        # 采集 /proc/swaps
        lines.append("===== /proc/swaps =====")
        output, ret = self._adb_shell('cat /proc/swaps')
        observed = ret == 0 and 'Filename' in output
        if observed:
            lines.append(output.strip())
        else:
            lines.append("# 无法读取 /proc/swaps")
        lines.append("")
        
        # 查找 zRAM 设备
        output, ret = self._adb_shell('ls -d /sys/block/zram* 2>/dev/null')
        if ret == 0 and output.strip():
            zram_devices = [line.strip().split('/')[-1] for line in output.strip().split('\n') if 'zram' in line]
            
            for device in sorted(zram_devices):
                lines.append(f"===== {device} =====")
                
                # disksize
                ds_output, ds_ret = self._adb_shell(f'cat /sys/block/{device}/disksize')
                if ds_ret == 0 and ds_output.strip().isdigit():
                    observed = True
                    lines.append(f"disksize: {ds_output.strip()}")
                
                # mm_stat (新版本内核)
                mm_output, mm_ret = self._adb_shell(f'cat /sys/block/{device}/mm_stat 2>/dev/null')
                if mm_ret == 0 and mm_output.strip():
                    lines.append(f"mm_stat: {mm_output.strip()}")
                else:
                    # 旧版字段 (兼容)
                    for field in ['orig_data_size', 'compr_data_size', 'mem_used_total']:
                        f_output, f_ret = self._adb_shell(f'cat /sys/block/{device}/{field} 2>/dev/null')
                        if f_ret == 0 and f_output.strip():
                            lines.append(f"{field}: {f_output.strip()}")
                
                # stat (I/O 统计)
                stat_output, stat_ret = self._adb_shell(f'cat /sys/block/{device}/stat 2>/dev/null')
                if stat_ret == 0 and stat_output.strip():
                    lines.append(f"stat: {stat_output.strip()}")
                
                lines.append("")
        else:
            lines.append("# 未检测到 zRAM 设备")
        
        # 写入文件
        if not observed:
            self._write_collection_error(error_path, '/proc/swaps and zram disksize', 'No readable swap statistics')
            return False
        content = '\n'.join(lines)
        self._write_artifact(output_path, content)
        
        return bool(content.strip())

    def dump_dmabuf(self, output_path, error_path=None):
        """Dump DMA-BUF debugfs information when the device exposes it."""
        output, error = collect_system_dmabuf(self._adb_shell_full)
        if output:
            self._write_artifact(output_path, output)
            return True
        self._write_collection_error(error_path, 'DMA-BUF debugfs / dmabuf_dump -b', error)
        return False

    def dump_process_dmabuf(self, pid, package, output_path, error_path):
        command = f'dmabuf_dump {pid}'
        errors = []
        for attempt in (command, f'run-as {package} {command}', f"su -c '{command}'", f'su 0 {command}'):
            output, code, stderr = self._adb_shell_full(attempt, 30)
            if code == 0 and parse_process_dmabuf(output, pid):
                self._write_artifact(output_path, output)
                return True
            errors.append(stderr.strip() or output.strip()[:200] or 'No per-process totals')
        self._write_collection_error(error_path, command, '\n'.join(errors))
        return False

    def dump_proc_meminfo(self, output_path, error_path=None):
        """Dump /proc/meminfo (系统内存信息)"""
        command = 'cat /proc/meminfo'
        output, ret, error = self._adb_shell_full(command)
        if ret == 0 and output.strip():
            self._write_artifact(output_path, output)
            return True
        self._write_collection_error(error_path, command, error or output)
        return False

    def write_meta(self, meta_path, package_name, pid, timestamp, results, files, process_status):
        """Save a compact index of evidence files and device/runtime context."""
        with open(meta_path, 'w', encoding='utf-8') as f:
            f.write(f"Package: {package_name}\n")
            f.write(f"PID: {pid or ''}\n")
            f.write(f"ProcessStatus: {process_status}\n")
            f.write(f"Timestamp: {timestamp}\n")
            f.write(f"PageSize: {self._read_artifact_value(files.get('page_size'))}\n")
            f.write(f"AndroidRelease: {self._read_artifact_value(files.get('android_release'))}\n")
            f.write(f"AndroidSdk: {self._read_artifact_value(files.get('android_sdk'))}\n")
            f.write(f"BuildFingerprint: {self._read_artifact_value(files.get('build_fingerprint'))}\n")
            f.write("Files:\n")
            for name, path in results.items():
                if name in ('meta', 'dump_dir', 'package', 'pid', 'process_status'):
                    continue
                size = os.path.getsize(path) if os.path.exists(path) else 0
                f.write(f"  {name}: {os.path.basename(path)} ({size} bytes)\n")

    def dump_hprof(self, package_name, output_path, timeout=120, error_path=None):
        pid = int(package_name) if str(package_name).isdigit() else self.get_pid(package_name)
        error = (capture_heap(pid, output_path, self._adb_shell_full, self._adb_pull, timeout)
                 if pid else 'Target process not running')
        if error:
            self._write_collection_error(error_path, 'am dumpheap <pid>', error)
        return error is None

    def dump_all(self, package_name, output_dir, skip_hprof=False, selected_pid=None):
        """
        一键 Dump 所有内存数据

        Args:
            package_name: 应用包名
            output_dir: 输出目录
            skip_hprof: 是否跳过 hprof（hprof dump 较慢）

        Returns:
            dict: 各数据文件的路径
        """
        if not self.device_connected:
            print("错误: 未检测到已连接的设备")
            return None

        process_name(package_name)
        pid, actual_name = resolve_process_with_shell(self._adb_shell, package_name, selected_pid)
        app_package = package_name.split(':')[0]
        package_name = actual_name or package_name
        # 创建输出目录
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        os.makedirs(output_dir, exist_ok=True)
        dump_dir = tempfile.mkdtemp(prefix=f"{package_name}_{timestamp}_", dir=output_dir)

        # 定义输出文件路径
        files = {
            'build_fingerprint': os.path.join(dump_dir, 'build_fingerprint.txt'),
            'android_release': os.path.join(dump_dir, 'android_release.txt'),
            'android_sdk': os.path.join(dump_dir, 'android_sdk.txt'),
            'page_size': os.path.join(dump_dir, 'page_size.txt'),
            'package_uid': os.path.join(dump_dir, 'package_uid.txt'),
            'processes': os.path.join(dump_dir, 'processes.txt'),
            'activity_processes': os.path.join(dump_dir, 'activity_processes.txt'),
            'exit_info': os.path.join(dump_dir, 'exit_info.txt'),
            'exit_info_error': os.path.join(dump_dir, 'exit_info.err'),
            'memory_limiter_status': os.path.join(dump_dir, 'memory_limiter_status.txt'),
            'memory_limiter_status_error': os.path.join(dump_dir, 'memory_limiter_status.err'),
            'showmap': os.path.join(dump_dir, 'showmap.txt'),
            'showmap_error': os.path.join(dump_dir, 'showmap.err'),
            'smaps': os.path.join(dump_dir, 'smaps.txt'),
            'smaps_error': os.path.join(dump_dir, 'smaps.err'),
            'meminfo': os.path.join(dump_dir, 'meminfo.txt'),
            'meminfo_error': os.path.join(dump_dir, 'meminfo.err'),
            'gfxinfo': os.path.join(dump_dir, 'gfxinfo.txt'),
            'gfxinfo_error': os.path.join(dump_dir, 'gfxinfo.err'),
            'hprof': os.path.join(dump_dir, 'heap.hprof'),
            'hprof_error': os.path.join(dump_dir, 'heap.err'),
            'proc_meminfo': os.path.join(dump_dir, 'proc_meminfo.txt'),
            'proc_meminfo_error': os.path.join(dump_dir, 'proc_meminfo.err'),
            'zram_swap': os.path.join(dump_dir, 'zram_swap.txt'),
            'zram_swap_error': os.path.join(dump_dir, 'zram_swap.err'),
            'dmabuf': os.path.join(dump_dir, 'dmabuf_debug.txt'),
            'process_dmabuf': os.path.join(dump_dir, 'process_dmabuf.txt'),
            'process_dmabuf_error': os.path.join(dump_dir, 'process_dmabuf.err'),
            'dmabuf_error': os.path.join(dump_dir, 'dmabuf_debug.err'),
            'manifest': os.path.join(dump_dir, 'manifest.json'),
        }

        results = {}
        print(f"\n开始采集内存数据 -> {dump_dir}")
        print("=" * 50)

        print("\n[context] Dumping device metadata...")
        results.update(self.dump_device_context(files))

        print("\n[context] Dumping package and Android 17 memory-limiter evidence...")
        results.update(self.dump_package_context(app_package, files))

        # 获取 PID
        if not pid:
            print(f"\n警告: 应用 {package_name} 当前未运行")
            print("已保留设备元信息、进程列表、exit-info 和 memory-limiter 状态用于排查最近一次退出。")
            meta_path = os.path.join(dump_dir, 'meta.txt')
            self.write_meta(meta_path, package_name, None, timestamp, results, files, 'not_running')
            results['meta'] = meta_path
            manifest = build_capture_manifest(
                dump_dir, package_name, None, timestamp, results, files, 'not_running', skip_hprof
            )
            write_capture_manifest(files['manifest'], manifest)
            results['manifest'] = files['manifest']
            results['dump_dir'] = dump_dir
            results['package'] = package_name
            results['pid'] = None
            results['process_status'] = 'not_running'
            return results

        print(f"\n找到应用 {package_name} (PID: {pid})")

        # 先快速采集轻量数据（确保时间点接近）
        print("\n[1/8] Dumping showmap...")
        if self.dump_showmap(pid, files['showmap'], files['showmap_error']):
            results['showmap'] = files['showmap']
            print(f"  -> {os.path.basename(files['showmap'])}")
        else:
            self._preserve_error_result(results, files, 'showmap')
            print("  -> 失败或无权限")

        print("\n[2/8] Dumping smaps...")
        if self.dump_smaps(pid, files['smaps'], files['smaps_error'], package_name.split(':')[0]):
            results['smaps'] = files['smaps']
            print(f"  -> {os.path.basename(files['smaps'])}")
        else:
            self._preserve_error_result(results, files, 'smaps')
            print("  -> 失败")

        print("\n[3/8] Dumping meminfo -d...")
        if self.dump_process_report(f'dumpsys meminfo -d {pid}', 'MEMINFO in pid', pid, package_name, files['meminfo'], files['meminfo_error']):
            results['meminfo'] = files['meminfo']
            print(f"  -> {os.path.basename(files['meminfo'])}")
        else:
            self._preserve_error_result(results, files, 'meminfo')
            print("  -> 失败")

        print("\n[4/8] Dumping gfxinfo...")
        if self.dump_process_report(f'dumpsys gfxinfo {pid}', 'Graphics info for pid', pid, package_name, files['gfxinfo'], files['gfxinfo_error']):
            results['gfxinfo'] = files['gfxinfo']
            print(f"  -> {os.path.basename(files['gfxinfo'])}")
        else:
            self._preserve_error_result(results, files, 'gfxinfo')
            print("  -> 失败")

        print("\n[5/8] Dumping /proc/meminfo (系统内存)...")
        if self.dump_proc_meminfo(files['proc_meminfo'], files['proc_meminfo_error']):
            results['proc_meminfo'] = files['proc_meminfo']
            print(f"  -> {os.path.basename(files['proc_meminfo'])}")
        else:
            self._preserve_error_result(results, files, 'proc_meminfo')
            print("  -> 失败")

        print("\n[6/8] Dumping zRAM/Swap...")
        if self.dump_zram_swap(files['zram_swap'], files['zram_swap_error']):
            results['zram_swap'] = files['zram_swap']
            print(f"  -> {os.path.basename(files['zram_swap'])}")
        else:
            self._preserve_error_result(results, files, 'zram_swap')
            print("  -> 失败或无 zRAM")

        print("\n[7/8] Dumping DMA-BUF...")
        if self.dump_dmabuf(files['dmabuf'], files['dmabuf_error']):
            results['dmabuf'] = files['dmabuf']
            print(f"  -> {os.path.basename(files['dmabuf'])}")
        else:
            self._preserve_error_result(results, files, 'dmabuf')
            print("  -> 失败或无权限")

        if self.dump_process_dmabuf(pid, package_name.split(':')[0], files['process_dmabuf'], files['process_dmabuf_error']):
            results['process_dmabuf'] = files['process_dmabuf']
        else:
            self._preserve_error_result(results, files, 'process_dmabuf')

        # hprof 最后 dump（耗时较长）
        if not skip_hprof:
            print("\n[8/8] Dumping hprof (这可能需要较长时间)...")
            if self.dump_hprof(
                pid,
                files['hprof'],
                error_path=files['hprof_error'],
            ):
                results['hprof'] = files['hprof']
                print(f"  -> {os.path.basename(files['hprof'])}")
            else:
                self._preserve_error_result(results, files, 'hprof')
                print("  -> 失败 (可能需要 debuggable 应用或 root 权限)")
        else:
            print("\n[8/8] 跳过 hprof dump")

        print("\n" + "=" * 50)
        print(f"采集完成! 文件保存在: {dump_dir}")
        primary_keys = ['showmap', 'smaps', 'meminfo', 'gfxinfo', 'proc_meminfo', 'zram_swap', 'dmabuf', 'process_dmabuf']
        if not skip_hprof:
            primary_keys.append('hprof')
        primary_successes = sum(1 for key in primary_keys if key in results)
        print(f"核心采集成功: {primary_successes}/{len(primary_keys)}")
        print(f"证据文件总数: {len(results)}")

        # 保存元信息
        meta_path = os.path.join(dump_dir, 'meta.txt')
        self.write_meta(meta_path, package_name, pid, timestamp, results, files, 'running')
        results['meta'] = meta_path
        manifest = build_capture_manifest(
            dump_dir, package_name, pid, timestamp, results, files, 'running', skip_hprof
        )
        write_capture_manifest(files['manifest'], manifest)
        results['manifest'] = files['manifest']
        results['dump_dir'] = dump_dir
        results['package'] = package_name
        results['pid'] = pid
        results['process_status'] = 'running'

        return results


def main():
    parser = argparse.ArgumentParser(
        description="Android 内存全景 Dump 工具",
        epilog="""
示例:
  # 列出运行中的应用
  python3 live_dumper.py --list

  # Dump 指定应用的所有内存数据
  python3 live_dumper.py --package com.example.app

  # 指定输出目录
  python3 live_dumper.py --package com.example.app -o ./dumps

  # 跳过 hprof（更快）
  python3 live_dumper.py --package com.example.app --skip-hprof
        """,
        formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument('-l', '--list', action='store_true',
                        help='列出正在运行的应用')
    parser.add_argument('-p', '--package', type=str,
                        help='目标应用包名')
    parser.add_argument('-o', '--output', type=str, default='.',
                        help='输出目录 (默认: 当前目录)')
    parser.add_argument('--skip-hprof', action='store_true',
                        help='跳过 hprof dump（更快，但无 Java 堆详情）')
    parser.add_argument('--adb', type=str,
                        help='指定 adb 路径')

    parser.add_argument('--serial', help='ADB device serial')
    parser.add_argument('--pid', type=int, help='Select a PID when a process name is shared')
    args = parser.parse_args()

    dumper = LiveDumper(adb_path=args.adb, serial=args.serial)

    if not dumper.device_connected:
        print("错误: 未检测到已连接的 Android 设备")
        print("请确保:")
        print("  1. 设备已通过 USB 连接")
        print("  2. 已开启 USB 调试")
        print("  3. 已授权此计算机调试")
        sys.exit(1)

    if args.list:
        apps = dumper.list_running_apps()
        if not apps:
            print("未找到正在运行的应用")
            return

        print(f"\n正在运行的应用 ({len(apps)} 个):")
        print("-" * 60)
        print(f"{'PID':<10} {'包名'}")
        print("-" * 60)
        for pid, name in apps:
            print(f"{pid:<10} {name}")
        return

    if not args.package:
        print("请指定包名 (-p/--package) 或使用 --list 查看运行中的应用")
        parser.print_help()
        sys.exit(1)

    results = dumper.dump_all(
        args.package,
        args.output,
        skip_hprof=args.skip_hprof, selected_pid=args.pid
    )

    if results:
        print("\n可以使用以下命令进行分析:")
        if 'hprof' in results and 'smaps' in results:
            print(f"  python3 analyze.py combined -H {results['hprof']} -S {results['smaps']}")
        elif 'smaps' in results:
            print(f"  python3 analyze.py smaps {results['smaps']}")


if __name__ == '__main__':
    main()
