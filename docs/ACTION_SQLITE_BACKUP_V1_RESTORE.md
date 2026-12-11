# Action SQLite Backup V1 恢复

正式 PRIMARY 损坏时，先停止写入并保护原数据库及其 WAL、SHM。备份 CLI
通过显式配置绑定源库、归档根和独立恢复目录。恢复成功的基线仍需后续重放及切换验收。

```text
python -m action_tracker backup --config settings.yaml verify
python -m action_tracker backup --config settings.yaml restore-preview --name recovered.sqlite3
python -m action_tracker backup --config settings.yaml restore --name recovered.sqlite3
python -m action_tracker backup --config settings.yaml recovery-plan
python -m action_tracker backup --config settings.yaml restore-replay --name replayed.sqlite3
```

恢复读取已发布且在保留范围内的指定快照。程序验证归档 SHA-256，在独立目录流式写入
候选，并重新验证比特级一致性、SQLite 完整性、外键、database_id、Schema、Commit、
账本水位和关键业务表指纹。校验完成后才以独占方式发布候选。已存在的目标及关联的
WAL、SHM 或 rollback journal 会阻断发布。源库、正式部署指针和 Master 保持原样。

基线恢复状态为 `BASELINE_RESTORED`。完整重放从归档快照界定已覆盖批次，
按独立提交凭证核对原批次、源版本、证据摘要、父 Commit 与连续序号。
凭证缺失或链条不一致时阻断重放。主库仍可读时，可以用 `reconcile` 从账本补发凭证。
数据库和归档是独立文件系统，SQL 提交成功而凭证尚未落盘时存在状态不确定窗口。
若主库在该窗口中损坏，保留批准暂存并人工查证。

隔离恢复程序调用原有业务写入函数重放。普通中文人工批准所依赖的不可变补丁和
审批事件可以由暂存凭证补回，并重新通过原门禁。委托审批的原始授权文本、有效期、
注册表与证据摘要保留。证据文件按原 SHA-256 归档，即使原路径不可读也能验证相同字节。
过期授权、源版本漂移或者找不到可信证据，仍然阻断恢复重放。

回放完成后再次校验完整性、外键及恢复后的账本水位，从 SQLite 候选库重建
中西语 Master 六张核心表及 known/offline。回执绑定该候选的 Commit、行数与每份文件
的 SHA-256。原 Excel 中只有外部历史附件才具备的附加页需要另行保留，恢复程序不猜造。
真实大小实验库的投影可重建并校验，两张 CURRENT 表 SKU 顺序相同。
候选仍须完成正式回退演练并获单独授权后才能切换。
`cleanup-preview` 仅验证批次覆盖，清理权限由独立授权流程管理。

旧版 `COMMIT_BUNDLE` 没有记录确定性的商品创建时间。自动重放遇到该版本时会
以 `RECOVERY_LEGACY_BUNDLE_REQUIRES_EVIDENCE_REVIEW` 停止，不能将新产生的时间
视为原始事实。若要恢复此类批次，需要先从可信、同提交的备份中获取与批次和哈希绑定的
原始时间证据，在隔离候选库执行受控核对，并与可信业务指纹比对；缺少证据时继续待核。
新版批次绑定创建时间来源并标识恢复格式，恢复时使用同一批次时间。


## 本地化字段回退事故

`backup prepare-localization-incident` 仅从覆盖正式当前 HEAD 的有效快照创建候选。
可信旧快照的三份原始材料随事故批次归档。候选修复、事务记录、隔离投影和候选备份独立恢复
完成后形成报告，仍需单独批准才能替换正式运行路径。详细限制见
[ACTION_SQLITE_BACKUP_V1_INCIDENT_RECOVERY.md](ACTION_SQLITE_BACKUP_V1_INCIDENT_RECOVERY.md)。
