---
name: scansci-sort
description: 用 ScanSci PDF 整理大型文献清单，归并重复项、核验 DOI 或 arXiv ID，并按开放全文、机构授权来源和待核验项分流。适用于 Excel、BibTeX 和文献列表的分类与下载前准备。
---

# ScanSci Sort

把用户给定的文献清单整理为可核验、可续跑的队列。适用步骤取决于用户需要清单整理、联网分类还是全文下载。

1. 读取原表或原始条目，用 `scansci_pdf_parse_list` 辅助识别。保留原行号或用户编号，把 DOI 和 arXiv ID 规范化后再去重。重复项保留全部来源行。缺标识、有同名候选或版本冲突的条目保留为待核验。
2. 用户要求联网核验时，用 `scansci_pdf_prepare_queue(action="verify")` 核对候选标识，用 `action="resolve_oa"` 查开放位置。按批次保留结果，失败项沿用原编号。超时、限流或服务配置缺失时，记录原因与待重试状态。找到落地页、找到 PDF 链接和取得全文是三个不同状态。
3. 交付带编号、标题、标识、核验状态、已核实链接和建议来源的主清单。按已核实的开放全文或仓储链接、已确认的授权机构来源、待核验分组。只有订阅信息时，记录需要机构授权及其验证状态。
4. 如任务包含下载，按用户批准的来源范围把已核对标识交给 `scansci_pdf_batch_download` 或单篇下载工具。保留批次 ID 和逐篇结果。需要修改原清单时，按用户授权的交付位置写回。

工具参数和故障处理见 [ScanSci PDF 入口](../scansci-pdf/SKILL.md)及[本地技术手册](../../docs/REFERENCE.md)。分流流程参考 [上游 ScanSci Sort](https://github.com/Rimagination/scansci-pdf/blob/7be6a47b82fdce6185ee1f092844138086470ed3/skills/scansci-sort/SKILL.md)，按本地 MCP 工具适配。
