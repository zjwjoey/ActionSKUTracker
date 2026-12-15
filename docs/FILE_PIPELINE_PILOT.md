# 无数据库日更分支试验

该配置只在独立数据根启用。初始 Master、known_skus、offline_skus、翻译状态和字典可以从已提交生产输出复制。浏览器使用独立的正常浏览会话，遵守原访问限制。现行生产配置仍使用原入口，这个分支不接管生产。

- 运行 `python -m action_tracker data-update --date YYYY-MM-DD` 执行真实采集。文件模式拒绝 dry-run、no-network 和恢复旧 run。原采集、在售 QA、集合检查、采集完整性规则仍生效。失败快照保留，当前版本继续有效。
- QA 与完整提交通过后，校验中西语 SKU 集合和数量，以单次原子指针切换发布 Master 与 CSV 状态。导出和翻译从同一个经过 SHA-256 核验的文件版本取数。当天成功后重复调用复用已发布版本。
- `extract` 可以从已提交文件查询在售 SKU，支持按名称、编号、类目、价格、发现和在售日期筛选与分页。依赖旧数据库的事件、图片资产状态和保存选择会明确报错。
- 使用原 `export`、`export-template1`、`export-history`。常规交付必须取得通过 QA 的文件提交。严格中文发布还要求字段级翻译审批及源值绑定，并复用原修复审计和研究发布门禁。
- 独立上下架表仍按原始周度在售清单出表。Template 1 的今日列可使用文件版完整日更观测，条件是已封存的 SKU 明细与 Master、Sitemap、Listing 一致且完整观测 QA 通过。此列仅用于 Template 1。
- `localization-audit` 和 `localization-enrich` 继续使用现有翻译引擎、字典与待核清单。试验关闭模型调用。历史字段审批可以用 `scripts/export_file_localization_approvals.py` 一次只读导出，复制到独立根下的 `config/file_approved_localizations.json` 并在配置中固定其 SHA-256。只有源哈希和现有目标同时匹配时，审批才有效。
- 文件版审批写回默认关闭。隔离配置显式启用 `file_pipeline.localization_apply_enabled` 后，可运行 `localization-apply --run-id <run> --commit --file-approval <path> --approval-sha256 <digest>`。审批包绑定当前文件版本、字段源值、当前译文和审核目标；执行时复核冻结清单及原事实和术语 QA。成功后发布一个新的中文版本，原采集快照、旧工作簿、字典和生产入口继续独立。当前版本重放相同审批包会返回 `ALREADY_APPLIED`。
- 新的 `OWNER_AUTHORIZED_PROXY` 审批包在每个字段内记录 `semantic_review`。审核代理独立对照西语后，用 `basis` 写明依据，填写 `verdict=MEANING_MATCH`、`conflict=false`、`evidence_sufficient=true`。记录的 `reviewer` 必须与包内 `approved_by` 相同，使用实际的 `agent:` 身份。另附 `sku`、`field`、`source_hash`、`target_sha256` 和六个西语字段的 `context_hash`（由 `localization_source_hash` 生成）。程序核验这些绑定和原有 QA，禁止从 QA 通过自动推断语义通过。来源损坏、字段冻结、缺失原文及证据不足仍须待核。已有本人批准记录不重写。
- 单元测试、真实采集结果和严格发布结果分别记录。需要迁移的 SQLite 专属能力包括历史提交来源和旧选择登记。文件试验不用于批准清理旧数据库备份。

文件导出重新执行历史采集质量规则；可固定从旧账本只读导出的 30 天历史指标文件。新文件日更也在发布前核对历史指标，并从已发布文件版本接续 Listing 证据。初始工作簿没有旧 Listing 证据时沿用原待核探测，真实验证期间保留源快照和文件版本。
