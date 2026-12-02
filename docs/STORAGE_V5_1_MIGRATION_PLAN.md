# Storage V5.1 接管和权限审计

候选测试以登记并核对 SHA-256 的 V5 隔离副本为起点，经 V5.1 的首次正常轮换建立索引链。索引没有验证时，拒绝受保护写入。V5.1 周期的活动日志面向旧二进制关闭写入，实际回切需要先冻结候选写入、核对双方恢复头、在经授权的兼容资产上恢复并演练。迁移计划和目标 Schema Hash 使用 V5 原审批链。启用前要有独立恢复回执、当前业务 HEAD 校验和上线审批。

| 入口 | 初步分类 |
|---|---|
| ProductionWriter.commit、日更、Workflow V2 正式提交 | 正式事实进入统一事务入口。日更导出是已提交投影 |
| 已审批 Apply、详情修复、原价缺失、来源事实 | 经正式事务连接器，保持原 QA、来源绑定和审计 |
| LocalizationRegistry、Registry Retry、Translation Worker | Registry 的 SQLite 写入经事务连接器。另审核 Worker 外部服务、缓存及恢复身份 |
| Image Manifest、Export Sync | 正式数据库元数据经统一事务。图片和表格文件仍由各自证据链管理 |
| Schema Migration、角色切换 | 独立轮换／部署协议和审批，不能通过日常事务执行 |
| 带直接 SQLite 写入权限的外部或历史脚本 | 正式账户隔离后由 NTFS 拒绝。按需通过受控写入入口适配，默认禁止直接更新正式路径 |

正式目录（含 SQLite 文件和旁路 WAL／SHM）只授予专用受控写入身份修改权限。采集和历史脚本账户按职责置于不同组。只读账户使用投影或可只读的数据库副本，避免通过宽松的父目录 ACL 重新获得创建或重命名能力。Worker 配置、Kopia 凭据和候选恢复目录独立控制。提升权限管理员和服务账户属于独立威胁模型。部署前应记录继承的 ACL、实际主令牌及组、目录和文件的拒绝结果、正常受控写入和回切验证。当前任务只允许在隔离候选验证。

按入口定位时，`operations/entry.py`、`operations/registry.py`、`orchestrator/detail_retry.py`、`workflow_v2/runner.py` 和 `cli.py` 负责绑定现有候选恢复上下文。图片入库、导出同步、审批 Apply 与翻译 Worker 的 CLI 分支都有相应的绑定。对受管理数据库，未绑定的 `write_transaction` 拒绝写入。

Workflow V2 的两处直接 SQLite 查询只读业务提交或西语字段。术语、记忆与解析器使用 `query_only` 缓存查询，仍需在正式账户隔离后确认文件访问方式。SQLite Backup API 的旧入口拒绝备份或替换受 V5 管理的数据库。迁移与角色切换在候选 CLI 的常规入口中被明确阻断，审批迁移由轮换链执行。历史独立脚本调用价格修订或其他正式写 API 时必须经过正式候选绑定，直接打开 SQLite 的外部进程靠 NTFS 约束。

Windows 同一登录令牌在新建 NTFS 隔离夹具上进行双向核验。加拒绝权后 SQLite 只读查询成功，底层打开数据库用于写入和创建 WAL 边车均被拒绝，文件摘要保持。恢复夹具原 ACL 后 SQLite 写入通过。生产专用账户尚待部署时按本方案开通并验证，正式账户和 ACL 未修改。
