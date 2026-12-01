# Action Storage V5 操作手册

当前命令用于已登记的隔离候选。范围必须由现有 Storage Foundation 创建，工作目录须为范围的直接子目录。Kopia 也须指向同一容量范围内的本地仓库，密码通过既有环境变量传递。Windows 需 Python 3.12、SQLite 3.37 以上和可用的本地 Kopia。以下命令由开发分支运行。

| 工作 | 命令 |
| --- | --- |
| 查看容量 | `python -m action_tracker storage-v5 --scope <候选根> capacity` |
| 查看预计任务占用 | `python -m action_tracker storage-v5 --scope <候选根> capacity --peak-bytes <峰值增量> --final-bytes <最终增量>` |
| 初始化独立工作库 | `python -m action_tracker storage-v5 --scope <候选根> initialize --workspace <任务目录> --database-id <数据库身份>` |
| 核对当前链与归档延迟 | `python -m action_tracker storage-v5 --scope <候选根> check --workspace <任务目录>` |
| 演练本地指定 Commit | `python -m action_tracker storage-v5 --scope <候选根> restore --workspace <任务目录> --target restore-canary.sqlite3 --commit-id <提交号>` |
| 归档活动周期 | `python -m action_tracker storage-v5 --scope <候选根> archive --workspace <任务目录> --repository <目录> --repository-id <仓库身份> --kopia-executable <程序路径>` |
| 从归档独立恢复 | `python -m action_tracker storage-v5 --scope <候选根> restore-archive --workspace <新任务目录> --receipt <归档回执> --target restore-canary.sqlite3 --sequence <序号> --repository <目录> --repository-id <仓库身份> --kopia-executable <程序路径>` |
| 以恢复回执预览保留 | `python -m action_tracker storage-v5 --scope <候选根> retention-preview --workspace <任务目录> --restore-proof <独立演练回执>` |
| 人工保护关键恢复点 | `python -m action_tracker storage-v5 --scope <候选根> place-retention-hold --workspace <任务目录> --epoch-id <周期> --sequence <序号> --authorization-reference <授权记录>` |
| 完整维护及复核 | `python -m action_tracker storage-v5 --scope <候选根> maintenance --workspace <任务目录> --repository <目录> --repository-id <仓库身份> --kopia-executable <程序路径>` |
| 检查周期阈值 | `python -m action_tracker storage-v5 --scope <候选根> rotation-plan --workspace <任务目录>` |
| 确认并轮换候选 | `python -m action_tracker storage-v5 --scope <候选根> rotate --workspace <任务目录> --expected-epoch-id <前序周期> --repository <目录> --repository-id <仓库身份> --kopia-executable <程序路径>` |
| 释放前一周期本地阶段基准 | `python -m action_tracker storage-v5 --scope <候选根> release-local-baseline --workspace <任务目录> --prior-receipt <前序归档回执> --independent-restore-proof <前序独立恢复回执> --repository <目录> --repository-id <仓库身份> --kopia-executable <程序路径>` |

`initialize` 操作已存在的候选 `working.sqlite3`。复制生产库的工作由单独的只读和验证流程完成。归档在候选根使用专用 Kopia 会话目录，内容和元数据缓存分别预设 64、32 MiB；索引和其他会话文件也纳入容量计数。当前 CLI 使用同一仓库身份校验，给出恢复周期、基准、Journal 尾、最后已归档序号和尚未归档的事务数量。归档回执只代表经过 Kopia 内容读回。独立恢复成功的回执单独保留。

`check` 显示最近未确认的归档尝试，包含失败状态或中断待确认状态。已创建两个 Kopia 快照但尚未发布归档回执时，可用 `archive --resume-only` 复用已验证事务链上最新的未完成前缀。已有新事务提交时，该前缀仍保留原事务序号。若缺少其中一个快照，使用普通归档完成上传。Kopia 单条命令缺省上限为 1,800 秒，可用 `--timeout-seconds` 调整。

Kopia 命令全部验证成功且断开确认后，CLI 在容量锁内释放本次私有会话的缓存，结果记录释放字节及状态。未确认身份、路径含重解析点或释放失败时，保留文件供审查。仓库、归档回执和恢复用 SQLite 仍按各自生命周期保留。

备份估算以原文件、临时写入和缓存的保守上限准入。范围达到 10,000,000,000 字节时拒绝新增任务，同时保留现存资产。当前是应用级准入控制。过长路径、非合作外部写入、文件系统异常及某些 SQLite/Kopia 内部瞬时写入仍需在压力验收审查。全部范围尽量放在同一应用工作目录，不能用整个 F 盘空间替代。容量不足时先核对超限字节，再使用上表的保留预览命令和已有独立恢复回执查看候选及保护原因。候选没有足够证据时继续保留。Preview 候选仍需有独立恢复替代、责任及引用审批。这里的命令不执行历史文件淘汰。

归档恢复默认按完整基准、日志及另一份同等大小的重放工作空间预留。经隔离演练核实日志重放峰值后，可为该次恢复显式提供 `--replay-workspace-bytes <字节数>`。此模式按一份已核验基准、日志和指定重放工作空间准入。SQLite 限制目标页数，流程在重放边界和长 SQL 执行期间采样范围用量，超限时回滚当前重放事务。查询结果同时记录准入峰值与观测峰值。短于采样间隔的文件波动仍须在压力试验独立测量。

轮换计划可设置基准年龄、日志大小、事务数和估算重放时间。`rotate --when-due` 使用相同阈值，只在达到阈值后继续进入轮换。当前 HEAD 须先归档。轮换时旧周期继续持有原恢复职责。新 SQLite 基准完成 100% 内容验证后，释放该新周期自己的阶段拷贝，再从仓库重新下载用于独立校验，避免同一新周期同时保留两份完整数据库。确认通过后才在业务库原子改写恢复 HEAD。新的序列从 0 起算，前驱周期和其结束序列保留在不可变交接证据中。

同一管理范围中的数据库按 `database_id` 持久绑定一个 Kopia 仓库身份。首次绑定复核已有归档回执和中断记录，后续归档和轮换发现仓库身份变化时均阻断。绑定文件位于范围根的 `v5-repositories` 目录。

受控 Schema 轮换使用范围内经审定的 UTF-8 JSON 文件。文件内容是 SQL 语句数组，每组最多 64 条。支持创建普通表、创建索引和给现有业务表新增列。既有数据、业务提交登记和恢复元数据继续受保护。涉及数据回填、改名、删表或删列的迁移走单独审批的专用方案。

在独立兼容性样本上应用同一计划，用 `storage_v5_changes.schema_hash` 取得预期 Schema SHA-256。向 `rotation-plan` 提供 `--migration-plan`、`--migration-sha256` 和 `--target-schema-sha256` 三项即可检查计划触发。当前 HEAD 完成归档后，向 `rotate` 提供同一组参数、前序周期标识及 `--migration-workspace-bytes`。此预留须覆盖 Schema 新页、索引构建、SQLite 日志和可能的暂存增长。

轮换先构建并校验候选基准，基准和日志归档后独立回读，最后在同一 SQLite 事务内执行原计划并切换恢复 HEAD。中断后使用同一计划 SHA-256、目标 Schema SHA-256 和前序周期重跑。旧周期仍从原归档恢复，新周期从新基准序列 0 起算。两边的业务提交号在切换点相同。

曾被 Kopia 上传限额中断的轮换，可对同一旧周期重跑。CLI 先验证旧归档回执、未漂移的业务 HEAD、轮换意图、基准证明和暂存文件 SHA-256，再按已暂存的文件重新计算预留。提高 `--max-upload-bytes` 只能在原范围预算内获准，旧归档仍会重新做内容验证。若准入后 HEAD 改变或暂存证明消失，继续阻断。

经过验证的暂存基准反复触及 Kopia 命令上传参数时，可在隔离轮换续跑中使用 `--allow-full-source-scan`。此模式分别计算 Kopia 读取完整源文件所需的参数和范围的物理容量预留。在快照子进程运行期间探测实际占用，预留额外 64 MiB 余量。探测失败只中止本次上传子进程，旧周期恢复点继续承担责任。适用范围仍是应用级容量准入和采样。

前序周期的本地阶段基准可在验证三项证据后释放。当前周期交接已通过，旧归档仍通过 Kopia 100% 内容验证，且旧周期末尾已独立恢复到同一个 HEAD。释放操作只作用于隔离任务目录里的一个已核对 SHA-256 的完整文件，Kopia 的两个恢复资产和本地增量日志继续可用。释放回执可用于失败后安全重试。

隔离 `retire` 需要刚生成的 Preview Hash、已独立恢复的同周期较新前缀、逐资源引用清零和人工授权引用。它使用 Kopia 官方接口删除已绑定的 V5 日志快照，并释放通过 SHA-256 校验的本地日志暂存副本。归档控制记录、正式历史备份和恢复基准继续保留。完整维护另行执行。

预览和退役命令默认处理活动周期，可用 `--epoch-id` 选择旧周期。系统沿已提交的轮换交接向前核对旧周期日志，并复核交接时绑定的归档回执。日、周、月默认保留 7、4、12 份，可分别通过 `--keep-daily`、`--keep-weekly`、`--keep-monthly` 调整，执行时须使用与预览一致的设置。每个周期最后一份归档继续承担恢复职责。人工保护写入绑定到确切回执和恢复 HEAD 的不可变记录，同时使旧预览失效。
