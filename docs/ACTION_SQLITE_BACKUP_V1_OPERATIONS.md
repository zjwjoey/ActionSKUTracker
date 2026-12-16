# Action SQLite Backup V1 运行

启用前填写 `sqlite_backup_v1.source_db`、`archive_root`、`restore_root`
三个绝对路径。生产 F 卷与 E 卷必须由 Windows 物理磁盘检测再次核实。
正式环境启用 `preserve_projection_materials: true`，把与快照同一提交的完整 Master、
known 和 offline 文件以 SHA-256 绑定到备份 ID。任一文件缺失、不一致或未同步时，
拒绝发布新的备份指针或使用该备份作为正式写入基准；已验证的旧备份继续保留。
材料目录仅包含业务投影，不包含额外的 SQLite 全库副本。恢复时报告匹配的基线材料；
如果之后有批次重放，必须重新核对这些材料与恢复后提交的关系。
配置备份调用方使用的实际账户，在 E 卷验证新建、写入、替换、读取及备份后
独立恢复。正式切换前保留旧运行器和有效回退库。

日常计划任务调用 `run_sqlite_backup_job.ps1`。默认安装脚本只输出预览。
选择明确的本地账户和执行时间，显式授权后才使用 `-Install`。
任务默认使用 S4U、低权限、23:30 每日执行。错过计划时由任务计划程序补跑，
异常退出最多重试 3 次。SQLite 备份锁和当前业务日期凭证负责阻止重复备份。
卸载脚本只管理名称、描述和调用入口均与本项目匹配的任务，默认预览。

```text
python -m action_tracker backup --config settings.yaml status
python -m action_tracker backup --config settings.yaml list
python -m action_tracker backup --config settings.yaml run
python -m action_tracker backup --config settings.yaml verify
python -m action_tracker backup --config settings.yaml reconcile
python -m action_tracker backup --config settings.yaml recovery-plan
```

`reconcile` 修复删除旧备份前中断的轮换和从可读 PRIMARY 查到的漏发批次凭证。
正式调度注册、运行账户授权及备份滞后告警需在切换阶段验收。手动强制备份需说明理由，
只有同卷临时文件通过校验后才替换当前有效副本。


## 容量与告警

`backup status` 显示 E 卷剩余可用字节、暂存逻辑字节和配置上限。
`sqlite_backup_v1.max_batch_staging_bytes` 可按现场容量设定。超过时拒绝发布
本次暂存包，已发布的暂存和有效备份继续保留。常规写入检查最新备份的最大滞后。
正式事务和备份目标连接的缓存初值为 16 MiB，备份仍按 256 页分批复制。

调度程序在运行数据的 state 路径下记录最后的成功与失败结果。E 卷离线或拒绝访问时，
失败报告仍可从 state 路径读取，调度以非零退出码提示异常。

使用相同的正式任务账号在授权后运行 `scripts/test_sqlite_backup_archive_access.ps1 -Probe`，
核对源路径、目标路径及 Windows 物理磁盘，执行专用临时文件的创建、写入、原子替换和读回。
省略 `-Probe` 则只读取盘与账号身份。隔离探针结果与正式账号验收分别归档。
