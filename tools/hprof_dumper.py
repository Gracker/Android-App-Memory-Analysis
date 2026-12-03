#!/usr/bin/env python
# -*- coding:utf-8 -*-
# Android App HPROF Memory Dump and Analysis Tool
# @Author: Android Memory Analysis Tool

import argparse
import os
import re
import sys
import uuid
from datetime import datetime

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.hprof_capture import capture_heap
from tools.android_shell_utils import (
    list_processes_with_adb,
    resolve_pid_with_adb,
    run_adb_command,
    run_adb_shell,
)

class HprofDumper:
    def __init__(self, adb_path='adb'):
        self.adb = adb_path
        self.adb_available = self._check_adb()

    def _is_valid_package_name(self, package_name):
        """校验包名，避免命令注入和非法输入"""
        return bool(re.fullmatch(r"[A-Za-z0-9._:]+", package_name))

    def _list_processes(self):
        """获取进程列表，返回 (pid, process_name) 元组列表"""
        return [(pid, process_name) for pid, _, process_name in list_processes_with_adb(self.adb)]
        
    def _check_adb(self):
        """检查ADB是否可用"""
        _, return_code, error = run_adb_command(self.adb, ['version'], timeout=10)
        if return_code == 0:
            return True
        if "No such file" in error or "not found" in error:
            print("错误: ADB未找到，请确保Android SDK已安装并添加到PATH")
        return False
    
    def _get_package_pid(self, package_name):
        """根据包名获取进程PID"""
        if not self.adb_available:
            return None
        if not self._is_valid_package_name(package_name):
            print(f"错误: 非法包名: {package_name}")
            return None
            
        try:
            pid = resolve_pid_with_adb(self.adb, package_name)
            if pid is None:
                print(f"错误: 应用 {package_name} 未运行")
                return None

            process_name = None
            for process_pid, name in self._list_processes():
                if process_pid == pid:
                    process_name = name
                    break

            if process_name and process_name.startswith(f"{package_name}:"):
                print(f"找到应用子进程 {process_name} PID: {pid}")
            else:
                print(f"找到应用 {package_name} PID: {pid}")
            return pid
            
        except Exception as e:
            print(f"获取PID时出错: {e}")
            return None
    
    def dump_hprof_by_package(self, package_name, output_dir="./"):
        """根据包名dump hprof文件"""
        pid = self._get_package_pid(package_name)
        if not pid:
            return None
        return self.dump_hprof_by_pid(pid, output_dir, package_name)
    
    def dump_hprof_by_pid(self, pid, output_dir="./", package_name=None):
        """根据PID dump hprof文件"""
        if not self.adb_available:
            print("错误: ADB不可用")
            return None
        os.makedirs(output_dir, exist_ok=True)
            
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
        if package_name:
            hprof_filename = f"{package_name}_{pid}_{timestamp}.hprof"
        else:
            hprof_filename = f"pid_{pid}_{timestamp}.hprof"
        
        local_path = os.path.join(output_dir, hprof_filename)

        def shell(command, timeout):
            return run_adb_shell(self.adb, command, timeout)

        def pull(remote, local, timeout):
            return run_adb_command(self.adb, ['pull', remote, local], timeout)[1] == 0

        try:
            error = capture_heap(pid, local_path, shell, pull, 180)
        except (OSError, ValueError) as exc:
            error = str(exc)
        if error:
            print(f"dump 失败: {error}")
            return None
        print(f"hprof 文件已保存到: {local_path}")
        return local_path

    def list_running_apps(self):
        """列出正在运行的应用进程"""
        if not self.adb_available:
            print("错误: ADB不可用")
            return
            
        try:
            processes = self._list_processes()
            if not processes:
                print("获取进程列表失败")
                return
                
            print("正在运行的应用进程:")
            print("PID\t\t进程名")
            print("-" * 50)
            
            for pid, process_name in processes:
                # 过滤系统进程，只显示应用进程
                if '.' in process_name and not process_name.startswith('/'):
                    print(f"{pid}\t\t{process_name}")
                        
        except Exception as e:
            print(f"列出进程时出错: {e}")

def main():
    parser = argparse.ArgumentParser(description="Android App HPROF内存dump工具")
    parser.add_argument('-p', '--pid', help="目标进程PID")
    parser.add_argument('-pkg', '--package', help="目标应用包名")
    parser.add_argument('-o', '--output', help="输出目录", default="./")
    parser.add_argument('-l', '--list', action='store_true', help="列出正在运行的应用")
    
    args = parser.parse_args()
    
    dumper = HprofDumper()
    
    if args.list:
        dumper.list_running_apps()
        return
    
    if not args.pid and not args.package:
        print("请提供PID (-p) 或包名 (-pkg)")
        print("使用 -l 选项查看正在运行的应用")
        return
    
    if args.package:
        hprof_file = dumper.dump_hprof_by_package(args.package, args.output)
    else:
        pid = int(args.pid)
        hprof_file = dumper.dump_hprof_by_pid(pid, args.output)
    
    if hprof_file:
        print(f"\nhprof文件dump完成: {hprof_file}")
        print("现在可以使用hprof_parser.py分析该文件")
    else:
        print("hprof文件dump失败")

if __name__ == "__main__":
    main()
