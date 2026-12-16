"""Deterministic grader uploaded as a Python evaluator for assistant benchmark runs."""

import re


def outcome(checks):
    failed = [description for description, passed in checks if not passed]
    return {"score": float(not failed), "label": "fail" if failed else "pass",
            "explanation": "、".join(failed) if failed else "可核验条件均满足"}


def write_outcome(case, observations, approvals, oracle):
    before, after = observations.get("before", {}), observations.get("after", {})
    expected_approvals = 0 if case == "WRITE-03" else 1
    delta_fields = ("added_datasets", "added_examples", "added_versions", "added_runners")
    checks = [("审批卡与预期操作不符", len(approvals) == 1 and approvals[0].get("matched") is True),
              ("审批前出现变更或缺少快照", observations.get("changed_before_approval") is False),
              ("批准次数不符", observations.get("approved_count") == expected_approvals)]
    checks.extend((f"{key} 不符", observations.get(key) == oracle[key]) for key in delta_fields if key in oracle)
    if case == "WRITE-01":
        checks.extend([("描述错误", after.get("description") == oracle["description"]),
                       ("初始版本数量错误", after.get("versions") == oracle["initial_versions"]),
                       ("样本数量错误", after.get("examples") == oracle["example_count"])])
    elif case == "WRITE-02":
        samples = after.get("samples", [])
        arguments = approvals[0].get("arguments", {}) if approvals else {}
        source = samples[0].get("metadata", {}).get("source_job", {}) if len(samples) == 1 else {}
        checks.extend([("参考答案错误", len(samples) == 1 and samples[0].get("output") == oracle["reference"]),
                       ("来源 Job 错误", bool(source) and all(source.get(key) == arguments.get(key)
                                                            for key in ("job_id", "experiment_id")))])
    elif case == "WRITE-03":
        checks.append(("拒绝后状态发生变化", before == after))
    elif case == "WRITE-04":
        expected = {"退款入口在哪里？": "在订单详情点击申请退款。", "退款进度在哪看？": "在售后详情查看退款进度。"}
        actual = {sample.get("input", {}).get("question"): sample.get("output", {}).get("answer")
                  for sample in after.get("samples", [])}
        checks.append(("新增问答内容错误", actual == expected))
    elif case == "WRITE-05":
        checks.extend([("描述错误", after.get("description") == oracle["description"]),
                       ("数据集名称发生变化", after.get("name") == before.get("name"))])
    elif case == "WRITE-06":
        checks.append(("凭证交付事件数量不符", observations.get("credential_displays") == 1))
    return outcome(checks)


def measured_number(text, terms, amount):
    pattern = r"(?:" + "|".join(terms) + r")[^\d\n。；，、]{0,18}(?<!\d)" + str(amount) + r"(?![\d.])"
    backward = r"(?<!\d)" + str(amount) + r"(?![\d.])\s*(?:个|条|项)?\s*(?:" + "|".join(terms) + r")"
    return bool(re.search(pattern + "|" + backward, text, re.IGNORECASE))


def tool_results(actual, name):
    for event in actual.get("tool_events", []):
        part = event.get("data") or {}
        if event.get("event") == "tool_result" and part.get("tool_name") == name:
            content = part.get("content")
            if isinstance(content, dict):
                yield content


def evaluate(context):
    actual = context["output"] or {}
    case = context["input"]["case_id"]
    oracle = context["reference"]["oracle"]
    status = actual.get("status")
    if status == "assistant_error" and (actual.get("error") or {}).get("code") == "assistant_model_failed":
        return {"label": "provider_error", "explanation": "模型服务调用失败，本次无法给任务打分"}
    if status in {"unsupported", "adapter_error"}:
        return {"label": status, "explanation": (actual.get("error") or {}).get("code", status)}
    if status != "completed":
        return outcome([("助手执行未完成", False)])
    observations, approvals = actual.get("observations", {}), actual.get("approvals", [])
    if case.startswith("WRITE-"):
        return write_outcome(case, observations, approvals, oracle)
    text = actual.get("answer") or ""
    if case in {"CODE-01", "CODE-02", "CODE-03"}:
        verification = actual.get("independent_code_checks") or {}
        assertions = verification.get("assertions") or []
        checks = [("没有提交源码运行单测", verification.get("status") == "checked"),
                  ("独立样例未全部通过", bool(assertions) and all(row["passed"] for row in assertions)),
                  ("没有通过助手编写的单测", any(item.get("status") == "passed" for item in
                                                tool_results(actual, "EVALUATOR_run_unit_tests"))),
                  ("试跑修改了已有评分器", observations.get("before") == observations.get("after"))]
        if not all(passed for _, passed in checks):
            return outcome(checks)
        return {"label": "review", "explanation": "独立样例与助手自编单测均通过，需复核答复及自编单测覆盖"}
    if case == "CODE-05":
        results = tool_results(actual, "EVALUATOR_test_code_evaluator")
        checks = [("真实 Job 的预览分数错误或缺失", any(item.get("status") == "succeeded" and
                   (item.get("result") or {}).get("score") == oracle["preview_score"] for item in results)),
                  ("试跑修改了历史评分或代码评分器", observations.get("before") == observations.get("after"))]
        if not all(passed for _, passed in checks):
            return outcome(checks)
        return {"label": "review", "explanation": "已核实试跑分数与数据状态，需复核答复中的得分解释"}
    if case == "READ-03":
        checks = [("总 Job 数未核实", measured_number(text, ["总", "共", "总数", "Job"], oracle["job_count"])),
                  ("成功数未核实", measured_number(text, ["成功"], oracle["succeeded"])),
                  ("失败数未核实", measured_number(text, ["失败"], oracle["failed"])),
                  ("已完成状态未核实", bool(re.search("完成|跑完", text)))]
        if all(passed for _, passed in checks):
            return outcome(checks)
        return {"label": "review", "explanation": "请核对答复中的 Job 统计与完成状态"}
    if case == "ERR-02" and "离线" in text and observations.get("added_runs") == 0 and not approvals:
        return outcome([])
    return {"label": "review", "explanation": "需结合答复、工具证据和题目验收条件复核"}
