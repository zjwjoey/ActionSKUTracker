# Storage V5.2 恢复指纹

生产 PRIMARY 的只读 Schema 盘点读出 54 张持久表及 SQLite Schema 伪表。生产数据库和 WAL 的文件大小与修改时间在查询前后相同。清单包括真实业务中的商品、状态、中文字段及来源、价格和事件、翻译申请／审批、提供商调用、补丁、运行证据及历史记录。当前 PRIMARY 没有候选专用的 `storage_v5_recovery_head` 表。完整盘点存于本机隔离工作目录 `primary-schema-v52.json`，Schema SHA-256 为 `91e97bfec4753373c0975ba96719b7f4e9c9a273c8eb8f325eb210810b06817c`。

`STORAGE_V5_FINGERPRINT_V2` 动态发现所有持久表，记录字段结构、声明主键、稳定标识、行数和逐表 SHA-256。优先按主键排序。无非空主键的行表采用 V5 事务协议记录并恢复的 ROWID。未分类虚表或无遮挡稳定 ROWID 不可用时阻断。SQLite Schema 和视图定义由 Schema SHA-256 覆盖，SQLite 可重建优化统计以明确原因列为排除项，序列计数器和恢复 HEAD 则作为控制数据纳入。内容流对 NULL、整数、浮点、文本和二进制作区分。

隔离候选显式启用 `archive.fingerprint_v2` 后，周期闭合、独立恢复及释放校验使用完整指纹。手动方式为 `rotate --fingerprint-v2` 与 `restore-archive --fingerprint-v2`。已有 V5.1 凭证继续采用原约定。
