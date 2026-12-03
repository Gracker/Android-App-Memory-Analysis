# Android 应用内存分析架构复查

2026-12-03，以公开仓库提交 `8affebb`、Memory Lab 项目样例和 Android 17 Pixel 6 Pro 为基线。公司内部版本的实现和数据集未参与比较。

## 一次采集应回答什么

当研发问「页面退出后，多出来的 50 MB 在哪里」，首先要能确定手机、Android 进程和采集阶段。其次要保留数字的来源与单位。最后才是资源是否释放、是否由目标对象持有。两个快照可以定位增长方向，一次源间差值无法给出分配栈或引用链。

| 环节 | 旧版可复现的问题 | 1.4 的处理 |
| --- | --- | --- |
| 采集身份 | macOS ADB 被优先选中。同名进程可能属于不同用户。统一入口事后按目录名猜最近一次采集 | 使用主机 SDK 的 ADB，可指定 serial 和 PID。按实际 PID 采集，用本次返回的目录分析 |
| DMA-BUF | 只读一个 debugfs 路径。在 Pixel 上该路径不存在 | 分开采集系统 debugfs 或 sysfs 工具输出，以及目标 PID 的缓冲区引用。系统读取失败时保留命令结果 |
| GPU | gfxinfo 样例里 GraphicBuffer 分配估算为 54,000 KiB，gralloc 导入为 54,432 KiB。旧报告无法同时看到两者 | 单独列出 HWUI 缓存、可回收量、GraphicBufferAllocator 估算、gralloc 导入量。共享 buffer 可能出现在多个视图中 |
| smaps | 结构化解析只保留 PSS、SwapPss 和映射类型 | 同步统计虚拟大小、RSS、私有和共享干净/脏页、匿名页、Swap、Locked，记录各字段的 VMA 覆盖数和内核页大小分布 |
| Native 分配 | 仓库样例没有 Native Allocations 明细，旧报告仍把 78.93 MB 全部标为未追踪 | 对象分配大小和驻留页按各自单位展示。覆盖率字段返回 null。要定位分配点仍需 heapprofd、符号或相应的分配记录 |
| 前后比较 | 没有相同类型输入时返回空的成功报告 | 拒绝无共同来源、明确冲突的进程；比较两次采集中实际观测到的 GPU、DMA 引用和覆盖完整的页指标 |
| AI 与分发 | 分析器修复还需同步到可独立安装的 Evidence Skill | 共享解析器由脚本生成到安装包，测试覆盖源码运行、复制安装和 npx 安装 |

## 怎样看 DMA、GPU 和 smaps

- **系统 DMA-BUF** 描述整机导出的共享 buffer。debugfs 有时提供 attachment 名称，可作设备类型线索；sysfs 工具可按 exporter 汇总。即使能看到 exporter，也不能据此确定是哪一个应用申请的。
- **进程 DMA-BUF** 的 referenced_kb 取自 `dmabuf_dump <pid>` 的 PROCESS TOTAL RSS。相同 buffer 可以被多个进程引用；单 PID 模式的 reported_pss_kb 仅保留工具对可见引用的估算。跨进程去重需要同窗口的 inode 和引用数据。
- **HWUI 与 gralloc** 属于渲染器的资源统计。同一组窗口 buffer 可能同时出现在分配清单、导入清单和 DMA 引用表里。按列看前后变化，避免三列相加。
- **smaps** 描述目标进程的虚拟映射与页驻留。设备侧 buffer 可以只持有 FD、尚未映射，或者因为共享而只在进程 PSS 中体现为一部分。页大小直方图按 VMA 个数统计，字段覆盖数用于识别裁剪的样本。

## 真机回放

Pixel 6 Pro 的 Android 17 普通 shell 无法读取整机 DMA-BUF 清单。同一轮 Memory Lab 采集取得了 10 个可见 buffer，引用总量为 89,180 KiB，其中 89,140 KiB 来自 system-uncached，40 KiB 来自 system。smaps 读到 2,535 个 VMA。ART 的 HPROF 包含带长度的顶层扩展记录 0xa0，解析出 202,036 个实例和 148,593 个数组。这些数字用于复验采集和解析路径，具体占用会随运行场景变化。

## 后续优先级与验收

| 顺序 | 还缺的能力 | 实施依据与验收条件 |
| --- | --- | --- |
| 1 | 更多真实驱动和系统版本样本 | 收集可公开的 Adreno、Mali、不同 Android 版本和 16 KiB 真机输出。每种布局记录权限状态、驱动和手算总数，用同一批样本验证 CLI 和 Skill |
| 2 | 把共享 buffer 的生命周期与业务场景对齐 | 需要同设备、同窗口的多 PID 引用快照，以及可用的 buffer 标识。以相同 buffer 被两个进程引用的案例验收唯一字节数，并显式处理进程重启、inode 复用和采集时间差 |
| 3 | 提供连续的 baseline、操作后、冷却后三阶段时间线 | 将操作次数、冷却时间、进程重启和采集干扰一并记录。用页面退出后资源释放及持续增长两类对照场景验证，缺阶段时只报告已测差值 |
| 4 | 归因 GPU 驱动私有内存和 native 分配调用栈 | 结合驱动支持的每进程计数器、memtrack、具备符号的 heapprofd。先确认设备支持和单位，再判断增长发生在哪层。验收应能用同一业务场景复测修改前后的栈和资源释放 |

以上按证据依赖排序。若内部使用中有更典型的 GPU 或 DMA 输出，可用脱敏的原始格式和预期数字补齐第一项。

参考 [Android dumpsys](https://developer.android.com/tools/dumpsys)、[AOSP dmabuf_dump 实现](https://android.googlesource.com/platform/system/memory/libmeminfo/+/refs/heads/main/libdmabufinfo/tools/dmabuf_dump.cpp) 和 [Perfetto 内存计数器](https://perfetto.dev/docs/data-sources/memory-counters)。
