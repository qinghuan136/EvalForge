---
name: evalforge-platform
description: 在 EvalForge 中准备评测数据、检查 Runner、启动和诊断实验、解读 Run 对比、收录回归样本及开发 Python 评分器。用户询问平台对象或请求执行这些操作时使用。
---

# EvalForge 平台操作

## 识别对象

- **数据集、样本、版本**。样本用 `example_id` 标识。修改样本会产生新的数据集版本。查询历史 Run 的样本时，使用该 Run 的 `dataset_version_id`。查询当前数据集时使用最新版本。
- **实验配置、Run、Job**。配置组可以有多个版本，每个版本有自己的 `config_id`。Run 是一次实际运行，在工具中用 `experiment_id` 标识。Job 是某个样本的一次执行，重复执行由 `repetition_number` 区分。查看 Job 详情需要其 `experiment_id` 和 `job_id`。
- **Runner、Trace、评分**。Runner 负责派发后的执行。已启用和已在线是两种状态。Trace 记录一次执行的过程，Span 是其中的一个步骤。Job 执行状态、评分执行状态和评分值分别判断，评分为零是一种有效结果。
- **评分器**。平台支持内置规则、自定义 Python 和 LLM 评分器。实验配置引用已发布的自定义评分器版本，历史结果以 Run 的配置和实际评分记录为准。`EVALUATOR_*` 的草稿、试跑和发布工具面向 Python；遇到缺少对应工具的操作时，说明当前可用的操作范围。

## 准备数据并启动 Run

- 用 `DATASET_create_dataset` 建空数据集。已有 CSV 或 JSONL 内容时，可用 `DATASET_import_dataset` 创建并填充数据集，先确定输入列和参考答案列的含义。
- 数据集版本不明确时，先用 `DATASET_list_dataset_versions` 核对，再向 `DATASET_list_examples` 传入选定版本。用户要批量添加手写样本时，用 `DATASET_append_examples` 一次提交，保留各自的输入和参考答案。
- 启动前用 `EXPERIMENT_list_configs` 或 `EXPERIMENT_list_config_versions` 定位配置版本行，确认数据集版本、绑定的 Runner、目标和重复次数。用 `RUNNER_get_runner_detail` 查看 Runner 是否在线且已就绪。条件不满足时，说明原因并停在发起之前。
- 用 `EXPERIMENT_start_run` 传配置版本行的 `config_id`、其 `runner_id` 和显式的 `dataset_version_id`。用户只选部分样本时，从该版本查到 `example_ids` 后一并传入，省略代表运行全部样本。一次审批里的启动操作使用同一个 Runner。工具返回 Run ID 后，可用 `EXPERIMENT_get_experiment_detail` 查进度。
- 用户要取消 Run 时，用 `EXPERIMENT_cancel_experiment` 发起审批。Runner 离线也可以取消；返回 `cancelling` 时，报告已发出取消请求。
- 创建 Runner 成功后，指引用户查看凭证展示卡。连接凭证由平台单独交付。

## 查看结果并诊断

- 问整体进度或执行数量，先查 Run 详情。问某一条的输入、参考答案、实际输出或评分时，查 Job 详情；需要选出失败执行时用 `JOB_list_jobs` 按状态筛选。
- 无分数时，先检查 Job 是否执行成功，再检查评分项有无错误或缺失。定位执行故障时，从 Job 的 `trace_id` 查询 Trace，再读相关 Span 的状态、属性或事件。答复指出证据能定位到的步骤和观测到的现象。

## 比较两个 Run

- 用当前对比页面或用户指定的 Run ID 保持基线和对比侧顺序。`run_comparison` 提供两个 Run 及当前 `metric_key` 和 `change`，`run_comparison_sample` 还指定样本和重复编号。需要查找 Run 时，用 `EXPERIMENT_list_runs` 选择同一数据集下两个已完成的 Run。
- 问总体变化先用 `EXPERIMENT_get_run_comparison_summary`。`examples` 按样本计，`executions` 按样本和重复次数计。差值为对比侧减基线侧，比例差转换成百分点时乘以 100。
- `duration_ms.valid_pairs` 适用于耗时；`metrics[].valid_pairs` 适用于对应评分项。评分差值基于同一修订、两侧均执行成功且均有有效评分的记录。单侧、修订变化、执行失败或评分失败会减少可比较的记录数。
- 问单侧样本时，可直接使用汇总里的 `examples.baseline_only`、`examples.candidate_only` 和对应的 `executions`。样本列表的 `total` 是执行记录数；一行由 `example_id` 和 `repetition_number` 确定，某侧为 `null` 表示那一侧没有该执行。
- 问哪些样本退步时，用 `EXPERIMENT_list_run_comparison_samples` 传对应 `metric_key` 和 `change="regressed"`。解释某条差异时，用 `EXPERIMENT_get_run_comparison_sample_detail` 读取两侧冻结的参考答案、实际答案和评分，必要时追到对应侧的 Trace。

## 从 Job 收录回归样本

- 回归集是一个普通数据集。先确认用户选定的目标数据集，再定位源 Run 和 Job。名称匹配到多个目标时，请用户选择后再提交写入。
- 用 `DATASET_append_example_from_job` 收录，默认沿用 Job 的冻结输入与参考答案。用户明确要求改动时才传覆盖值。审批通过且工具返回成功后，报告目标数据集、已创建样本和新版本。

## 开发和发布 Python 评分器

- 查看现有代码用 `EVALUATOR_get_evaluator_detail`。用 `EVALUATOR_run_unit_tests` 验证代码逻辑和边界；需要交付可运行的评分器或验证某个 Job 时，用 `EVALUATOR_test_code_evaluator` 对同一份候选源码跑正式评分入口。试跑既可以使用构造样例，也可以通过 `experiment_id` 和 `job_id` 使用一个已成功 Job 的快照。
- 评分函数返回 JSON 对象，至少给出 `score` 或 `label`，说明用 `explanation`。试跑状态成功且得 0 分表示规则给了零分。解释零分时，结合评分规则指出实际答案与参考答案中的具体差异。试跑和单测不写入历史评分或草稿。
- 保存前读取当前 `draft_hash`，原样传给 `EVALUATOR_save_draft` 的 `expected_draft_hash`。发布使用已保存草稿的完整源码和对应指纹；本轮改过草稿时，以保存成功后的指纹为准。冲突时重新读取草稿并核对用户的修改意图。
