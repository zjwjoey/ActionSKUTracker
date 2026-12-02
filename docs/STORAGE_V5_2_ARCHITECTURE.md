# Storage V5.2 隔离候选架构

业务写入沿用 V5.1 的事务级增量协议。Archive Worker 仍负责归档、周期轮换和旧本地副本的证明式释放。仅在压力回落且当前链归档完成时，Worker 才在候选开关允许的情况下生成仓库级保留预览。候选淘汰需要同一预览的清场授权，维护使用容量锁和维护锁。后置治理状态单独附在 Worker 状态，失败时保持已经提交的业务事务。

| 职责 | 入口 |
| --- | --- |
| 仓库级预览 | `storage-v5 retention-preview --repository-wide` |
| 确认来源引用与授权 | `storage-v5 retention-clearance --preview-hash ... --confirmed-no-business-references --authorization-reference ...` |
| 按原计划淘汰 | `storage-v5 retire --repository-wide --clearance ...` |
| 继续原计划 | 重复提交同一清单和清场授权 |
| 容量受控维护 | `storage-v5 maintenance --lifecycle-v52` |
| 周期与独立恢复指纹 | `rotate --fingerprint-v2`、`restore-archive --fingerprint-v2` |
| 配置 | `config/storage_v5_candidate.example.yaml` |

原生 Kopia 操作全程限定在已登记的隔离候选范围内，保留元数据和审计痕迹。生产连接、历史备份以及调度仍按原路径管理。
