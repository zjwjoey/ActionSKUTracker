# 六表 SQLite 隔离接入

此分支沿用现有采集器、生命周期计算、访问限制、字典、翻译 QA、图片校验和导出器。只在独立测试根目录启用。生产入口及旧库继续使用原配置。

## 入口和边界

本地开发版允许逐字段代理审批。数字、单位、类目、尺码、适用人群和型号变化仍标记风险，但无需本人逐条确认。代理必须核对原文含义和同一商品的上下文。只有语义一致、证据充分且没有冲突的字段可通过。对照方式见 [文件版审批](FILE_PIPELINE_PILOT.md)。该变更尚未部署到生产。

以已有文件版隔离配置为基础，另设 `file_pipeline.lite_database: true`。保留 `file_pipeline.enabled: true`、`storage.mode: EXCEL_PRIMARY`、`sqlite_backup_v1.enabled: false`。EXCEL_PRIMARY 在这里选择兼容的采集及工作簿生成器，六表库中的 runs 记录决定哪个批次已发布。隔离配置中的 history_sources_path、字典和审批基线必须与被验证的来源相符。

从仓库根目录运行，设置 PYTHONPATH 指向本工作树的 src，ACTION_TRACKER_PROJECT_ROOT 及 ACTION_TRACKER_CONFIG_PROFILE 分别指向独立根目录和对应配置。禁止指向生产、历史原件及正式导出目录。

- 已有封存文件批次时，运行 `python -m action_tracker.lite import-file`。先验证批次文件摘要、真实采集、完整观测、QA、采集质量及日期，再导入。新环境第一次采集则由 `python -m action_tracker data-update --date YYYY-MM-DD` 直接发布首批。
- 一次性历史迁移用 `python -m action_tracker.lite capture --source OLD_DB`。只接受已静止的源库。有未并入主库的 WAL 或回滚日志时停止。在报告中核对来源提交后，用 `python -m action_tracker.lite merge --source ARCHIVE` 追加历史。ARCHIVE 为隔离目录 runtime/file_pipeline/lite/legacy-business.json.gz，同目录需有校验文件。归档覆盖迁移使用的业务字段，不能替代旧库的灾难恢复备份。
- `python -m action_tracker.lite cache --source OLD_IMAGES` 只读复用已有图片。仅接受 SKU、网址、原图哈希、尺寸、内容及原 QA 一致的本地 WebP。当前库只存路径和摘要。旧原图目录仍为依赖，不能清理。用 `image-sync --date YYYY-MM-DD` 增量同步，隔离库可重复传入 `--sku` 限定范围。
- `python -m action_tracker.lite verify` 核对当前批次、工作簿、状态、来源和批准信息、完整性、外键。用 `python -m action_tracker.lite backup` 手动生成当天唯一压缩包，内含 SQLite 和两份恢复 CSV，解包回读核验。不会自动启动计划任务或删除备份。
- 字典及翻译沿用 dictionary-enrich、dictionary-coverage、localization-audit、localization-enrich。审批沿用 localization-apply，必须指定 --commit、--run-id、--file-approval 和 --approval-sha256。审批人、来源、原值、目标值、字典、冻结项、风险分级、字段 QA 及新版本回读都需通过。不得补造旧批准时间。
- 导出沿用 export、export-history 和 export-template1。普通清单是预览。严格中文及 Template 1 使用 --research-release，拒绝发布时不会降级为正式文件。

## 六张表和恢复

products 保存西语、链接、当前价格和图片引用。sku_state 记录生命周期和最近一次在售批次。translations 只按官方 SKU、字段和来源版本存译文。price_events 和 events 保留历史变化，用日期内序号区分同日真实事件。runs 保存日更提交及来源凭证。current_es 和 current_zh 是视图，后者只显示来源一致的有效审批。ACTIVE 状态不单独决定当天在售。

日更先产生封存证据。首批用私有 SQLite 文件建库校验后发布，后续日更和翻译各自用 BEGIN IMMEDIATE 单事务写入。旧文件版 current.json 只供初次导入。生产写入器不读取本库。被打断的未提交文件不得当作已发布状态。恢复到独立目录后保留同批封存证据、引用的配置及图片目录，再执行 verify。当前版本仍需要这些库外文件做核对和下一日兼容输入。

该方案未自动替换生产，未开启旧资产淘汰。正式切换前仍需验证跨日连续运行、历史保留与实际磁盘增长。
