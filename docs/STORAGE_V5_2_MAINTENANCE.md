# Storage V5.2 候选维护

Kopia 0.23.1 的 `maintenance run --full` 默认使用 full safety，与显式 `--safety=full` 同一安全模式。Snapshot GC 标记不可达内容，随后由原生 pack 压实回收磁盘，回收可能须等待安全时间窗或再次维护。读取完整性核验使用下载、解密和解压校验。参见 [Kopia Maintenance](https://kopia.io/docs/advanced/maintenance/) 和 [命令参数](https://kopia.io/docs/reference/command-line/advanced/maintenance-run/)。

维护候选按整个隔离目录计费，限定原生会话目录并重新测量卷剩余，实际执行与归档共享容量锁。预算先扣除至少 512 MiB 余量，再计算重写可用空间。监控预留一部分给采样间隔的在途写入；容量超限时终止原生进程。可用空间是准入给出的最大工作窗口，仓库压实的真实写入量需要实测。采样窗口与在途预留的有效性以 P5 的原生对照和中断测试为验收依据。

记录仓库逻辑与物理分配、隔离目录最高观测值、会话缓存和前后容量。维护前后分别验证完整快照，后续还须独立还原每个保留恢复点。阶段 P3 验证代码门禁，真实仓库的对照和容量验收属于 P5。
