# Action Storage V5 P0 审计

## 范围与进度

日期为 2026-12-01。此文为 P0 工作底稿，已记录实测空间与存量，恢复责任和写入路径仍需闭合。审计输出保存在同级隔离任务目录的 `data` 子目录。只读连接访问正式 SQLite 和已关闭的恢复库。本轮迄今未变更生产配置、部署绑定、Master、历史备份或商品业务数据。

最终保护复核以子目录 `debug/storage-v5-protected-payload-final.json` 留证。14 份受保护恢复文件合计 26,043,637,760 字节，Windows 文件身份、文件大小及全文件 SHA-256 均与初始盘点一致。生产部署清单 SHA-256 同样一致。

## 版本与生产身份

| 对象 | 已核实提交 | 相对远端 main |
|---|---|---|
| 远端 main | `d54f7e99869a2343279b0925592584cc08a63b47` | 基线 |
| 本机生产 | `9e2d1ee40e309e206e818085461e68d8491a67ec` | 由 `runtime/deployment/active.json` 绑定 |
| 统一备份池开发分支 | `b36047aad225e650a7e01a6fe8ca3d0690b5eb7d` | +1 提交、10 个文件 |
| 任务备份复用开发分支 | `94e1cbfa5e73ae21bd23f58bb2c4d2a88979986b` | +2 提交、27 个文件 |
| Kopia 开发分支 | `a32ca03353b6d2798785c62762e5a9f347af67c4` | +3 提交、35 个文件 |
| 15GB 开发分支 | `475c762fc838a8ed77d8882cb3af63a8c195a3f7` | +23 提交、74 个文件 |

上述 Git 远端身份已执行 `ls-remote` 并重新 fetch。从 `origin/main` 创建了独立分支 `codex/action-backup-v5-recovery-20261201`。15GB 分支差异横跨存储、历史导出和字段 QA。审计保留逐分支提交、文件差异和 API 调用位置。后续只选择验证过的存储实现。

正式 PRIMARY 的 SQLite 只读 HEAD 为 `2026-11-30_research_repair16_apply_20261130_e48137af5183`。观察到主文件 2,032,427,008 字节、WAL 16,834,352 字节、SHM 32,768 字节。表空间探针使用 11 月 30 日关闭的恢复库，HEAD 为 `2026-11-30_catalog_owner_omission2_apply_20261130_94def2379e6c`，与生产当前 HEAD 相差最后一个修复提交。生产 Python 自带的 SQLite 3.49.1 未编译 dbstat，此任务改用自带 dbstat 的 SQLite 3.53.1 执行只读空间统计。

## 写入入口初步清单

| 业务 | 已定位入口 | 下一步核验 |
|---|---|---|
| Production Run / Daily Update | `operations/entry.py`、`orchestrator/daily.py`、`database/production.py:ProductionWriter.commit` | 校验所有分支的事务入口和备份调用，含恢复及受限事实提交 |
| 中文修复和 Apply | `scripts/run_current_localization_review.py`、`database/production.py:apply_approved_localization_patches` | 审批、修订候选、正式 Apply 各自是否单独提交 |
| 详情修复 | `scripts/run_official_detail_evidence_apply.py`、`database/production.py:apply_detail_corrections` | 核验所有 retry、归档回填和批量入口 |
| 价格修复 | `scripts/run_verified_original_price_clear.py` | 核验历史价格及清理入口的读写范围 |
| 历史修复 | `scripts/run_historical_localization_pilot.py`、`database/production.py:apply_localization_correction` | 确认正式路径和候选路径的区分 |
| 角色切换与 Schema | `database/production.py:promote_database_role`、`database/schema.py` | 用独立迁移协议处理 Schema 变化 |
| 其他 | Registry、TM、图片 manifest 导入、SQLite 兼容导出登记 | 核对这些事务是否更改同一文件并登记治理入口 |

调用扫描记录覆盖生产、main、四个开发分支的 `src` 与 `scripts`。这份文本索引只是审查输入。仓库内直接 `sqlite3.connect` 的调用也可能用于审计、短命测试库或一致性快照，不能按字符串命中直接认定为业务绕过。已定位需逐条判定的普通读写连接包括 `database/production.py` 中初始化及复制路径，以及候选脚本和 Registry/TM 读连接。待完成其调用者、路径和 SQL 验证。

## 备份调用链

- 生产日更的 BACKUP 步骤调用 `operations.backup.backup_sqlite`，进入 `storage_foundation.verified_backup`，经 SQLite Online Backup API 生成全量数据库副本。
- 中文修复和价格／详情修复调用 `localization.history_audit.verified_backup`。该包装审查逻辑指纹，使用相同的底层完整备份，然后执行隔离恢复演练。现有正常演练路径会在 `finally` 删除本次临时恢复目录。
- 现有手动工具、Kopia 归档及迁移候选入口需分别核实，防止将正式恢复资产与测试库混计。

## 已从候选源码复核的缺陷

1. `TaskBackupManager.ensure_locked` 以任务 owner 和 task manifest 查找恢复基准。跨任务无法以稳定的数据库恢复周期证明共享基准。
2. `TaskConnection` 的 TEMP Trigger 捕获实际行变化，可作为后续验证基础。候选显式拒绝主键突变，排除 `sqlite_%` 表，因此当前日志并不能覆盖 AUTOINCREMENT 序列和全部可重放边界。
3. 候选先写 PREPARED 再 COMMIT，并有回执补偿，但 `TaskBackupManager.transaction_outcome` 通过业务 HEAD 与行镜像推断。代码明确存在前后态互相不能区分时阻断的分支。尚未证明跨任务持久事务序列、原子恢复 HEAD 和 20 Commit 重放。
4. 候选已有 Kopia 阶段、校验、恢复及受控清理机制。其实际去重率、20 次写入的峰值、维护和异常恢复须用真实大小隔离库验证。
5. 5 GiB／4 GiB 限额配置只作用于自己的备份池，15 GB 示例有不同的全局根和控制范围。两份方案均未成为当前正式写入路径。V5 的 10 GB 预算应单独建立测量边界，包含 PRIMARY、WAL/SHM、归档、暂存与恢复并发预留。

## 已知增长量与条件预测

此前按现存文件 ID 去重核实 14 份采集恢复资产共 26.04 GB，排除正式主库和独立选品学习库。11 月 30 日六批完整修复恢复库是 12.19 GB，另有当日日更恢复点约 1.98 GB。这些数字是已核实子集，分散副本的全量覆盖正在审计。

假设持续使用旧入口且库维持 **2.03 GB**，新增量约为每天完整备份数乘以 2.03 GB。若每天 6 个修复和 1 个日更，增量约 14.21 GB／日，30 日约 426.3 GB。若每天共 20 次写入均生成完整备份，约 40.6 GB／日，30 日约 1.218 TB。预测未扣除清理，也不代表 Kopia 去重结果。

## 完成条件

P0 完成前需核对表空间 CSV 与文件页数之和、补齐备份资产台账的 SHA-256 和恢复责任证据、区分历史恢复点和临时残留、核实每项写入入口及绕接点，并取得实际内容重复量。初始审计未取得 Kopia 仓库的完整现时库存。P1 两路线实验尚未执行。


## 已验证的表空间和历史重复量

空间 CSV 按对象、对象类型和页面类别记录分配字节、payload、页内未用空间和单元数。关闭的恢复库大小为 2,032,271,360 字节，496,160 页，每页 4,096 字节。dbstat 识别 153 个对象、496,159 页，共 2,032,267,264 字节。未归入对象的差额为 1 页；SQLite freelist 为 0。表空间包括业务表 1,821,507,584 字节、索引 210,714,624 字节、SQLite 内部对象 45,056 字节。按页面类型分别为叶页 1,553,027,072 字节、Overflow 页 471,875,584 字节、内部页 7,364,608 字节。

| 对象 | 行数 | 表页字节 |
|---|---:|---:|
| observations | 500,343 | 36,155,392 |
| product_fact_versions | 331,876 | 713,199,616 |
| source_fact_versions | 0 | 4,096 |
| run_evidence | 442 | 232,251,392 |
| commit_batches | 789 | 286,720 |
| price_history | 21,573 | 3,198,976 |
| event_history | 37,112 | 6,262,784 |
| translation_revisions | 66,021 | 304,275,456 |
| translation_revision_events | 101,452 | 38,367,232 |
| localization_patch_events | 121,851 | 75,821,056 |
| category_backlog_events | 573 | 180,224 |

对 fact version 以 SKU 和记录自带的内容 Hash 分组，规范化事实得到 29,599 组，跨不同 run 的重复行量为 302,277。原始事实得到 36,238 组，跨 run 重复行量为 295,638。该统计依赖数据库保存的归一化和原始 Hash，历史重复的商超观测本身可承担追溯责任，数据删减不在本任务范围内。

六个 11 月 30 日恢复文件逐个读取并以同位置 1 MiB 块比较。五对相邻副本分别有约 60.22%、86.89%、97.63%、87.56%、96.74% 的字节落在未变化块里。相邻文件未变化块测量既不预测 Kopia 内容定义分块结果，也不证明两个业务提交等价。

## 明确的旁路与覆盖边界

- `database/production.py` 的初始化兼容路径直接打开目标文件，能够执行 Schema 相关 SQL。V5 启用时，这条路径需要迁移级门禁。
- `database/production.py` 的数据库复制路径直接用 SQLite Backup API 打开源、目的及校验连接。它对应回放／候选复制，须强制校验目的地为隔离路径，并从运行库接管覆盖证明中单列。
- `database/provenance_closure.py`、`database/immutable_patches.py`、`database/price_correction.py`、`localization/registry/repository.py` 以及 `persist_image_manifest` 说明正式数据库事务范围超出 `ProductionWriter.commit` 和修复脚本。审计须继续闭合调用者和运行时数据库路径。
- 历史导出恢复分支 `fix/history-daily-recovery-20261103` 已核对为 main 祖先，`main...分支` 为 3／0，不存在需要整体移植的存储变化。

统计证据名为 `table-space.csv`、`table-counts.csv`、`backup-space-meta.json`、`content-duplicates.json`、`snapshot-block-reuse.csv`。正式 PRIMARY 与关闭的恢复库分别留证。

## 本轮本地资产盘点与写入量对照

已扫描 `asset-scope.json` 列出的 7 个根及既有盘点中的已知路径。按文件身份去重后，`backup-assets.csv` 登记 255 份 SQLite 备份、历史副本和演练候选，合计分配 26,113,368,064 字节（26.11 GB）。此项合计排除正在使用的 PRIMARY 和独立商品学习数据库。

| 用途 | 数量 | 已分配字节 |
|---|---:|---:|
| 日更备份 | 2 | 3,919,073,280 |
| 手动或 Apply 备份 | 2 | 3,654,447,104 |
| 修复／作业恢复库 | 8 | 16,012,410,880 |
| 历史或工作副本 | 22 | 1,723,666,432 |
| 演练或临时副本候选 | 221 | 803,770,368 |

同一文件内容按 SHA-256 比对，21 组重复哈希的额外文件共分配 14,577,664 字节，属于测试或小型副本。此次观察到的大文件主要是不同写入前的完整恢复点，尽管相邻完整备份有大比例内容相同，整文件 SHA-256 通常不同。38 份有完整性检查记录，另 217 份恢复验证未知。完整性检查记录仍须与独立恢复演练对账。

11 月 30 日的六个中文 Apply 共修正 568 字段。改后中文正文合计 47,732 字节；此数字只计 UTF-8 正文。修复前恢复副本合计 12,188,749,824 字节。仅改了 2 个字段、改后正文共 59 字节的 Apply，对应恢复副本 2,032,254,976 字节。对照关系由 `commit_batches.event_count` 和 `event_history` 中的 PATCH_APPLIED 事件核实。持久化元数据、索引、审计记录和 WAL 变化不计入正文宽度。

正式库有 WAL 的只读 dbstat 全表查询在 150 秒保护窗口内中断。当前活库已核实文件尺寸、提交身份和页计数。逐表和索引分项使用关闭的最近恢复库，报告不将这组数字冒充为活库的精确表空间。可见的 Kopia 仓库为历史隔离开发演练，`kopia-inventory.csv` 记录三个目录，各 56,232 字节。当前尚缺对所有已部署历史恢复引用和任务工作区的闭合核验。

## 扩展盘点与当前 HEAD 统计

补查 68 个 Action 采集、版本、发布及任务目录。检索范围位于 `expanded-roots.txt`，匹配路径位于 `expanded-sqlite-paths.txt`，按 SQLite 文件头、业务 Schema、文件身份和 SHA-256 复核。排除 V5 新建的实验参考副本后，登记 310 个文件，实际分配 **26,149,568,512 字节**。扩展盘点新增的历史和工作副本合计约 36.2 MB。发现 25 组完全相同 SHA-256，重复文件额外分配 16,424,960 字节。演练和临时副本候选 223 个、804,499,456 字节，占扩展盘点的 3.08%。该目录标签本身不能作为删除依据。

`backup-asset-obligations.csv` 将扩展台账与部署绑定、部署保留策略、历史恢复回执绑定。2 份有匹配 SHA-256、Commit、完整性和外键校验的恢复演练回执，55 份有完整性记录，253 份历史恢复验证未知。2 份资产直接绑定当前部署，另 6 份落在明确的禁止自动清理范围内。剩余 302 份没有已证实的恢复责任解除，不进入清理名单。SHA 缺失条目保留原因。范围依赖已知项目现场、目录及可见本地仓库，未查询可能存在的未登记远端仓库。

已通过 SQLite Online Backup API 从 `mode=ro` 生产连接取得稳定的当前 HEAD 快照。在 2,032,427,008 字节的关闭副本上独立复查完整性、外键、提交身份与 Schema，再运行 dbstat。生产源的主文件和 WAL 签名在复制前后一致。新结果在 `reference-space/table-space.csv` 和 `reference-space/table-counts.csv`。表页 1,821,634,560 字节、索引 210,743,296 字节、SQLite 内部对象 45,056 字节。叶页 1,553,182,720 字节，Overflow 471,875,584 字节，内部页 7,364,608 字节，总和与 496,198 页之间差 1 页。该状态空闲页为 0，单独现场观察的 WAL 为 16,834,352 字节，SHM 为 32,768 字节。

`repeated-fields.json` 中，66,021 条历史翻译修订按 SKU、字段名和中文正文 UTF-8 字节 SHA-256 独立分组，得到 61,145 个不同组合和 4,876 条相同正文的后续修订。重复正文仅 246,700 字节。修订可能承担不同来源、审批或取证责任。

补审正式写入点确认 Registry 可绑定同一 PRIMARY 路径，Apply 以外的登记、TM、图片和 export_sync 都需统一纳管。另有 `INSERT OR REPLACE` 写入出现在交付资产、旧基线导入及运营事件登记。任何增量实现都要处理冲突替换隐含的删除，同时核对递归触发器设置是否改变现有业务行为。DDL、复制、清理和线上读取必须保留显式入口和独立证明。
