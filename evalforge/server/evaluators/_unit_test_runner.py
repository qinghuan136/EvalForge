"""Entrypoint sent to Snekbox alongside an evaluator and its test modules."""

import json
import sys
import traceback
import unittest
from importlib import import_module
from itertools import islice
from pathlib import Path


class TestResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.passed = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1


def _diagnostic(text: str, limit: int) -> str:
    return text[-limit:].replace("\x00", "\\0").encode("utf-8", errors="replace").decode()[-limit:]


def _issues(result: TestResult):
    for kind, records in (("failure", result.failures), ("error", result.errors)):
        for test, message in records:
            yield {"kind": kind, "test": test.id(), "message": message}
    for test in result.unexpectedSuccesses:
        yield {"kind": "failure", "test": test.id(), "message": "An expected failure passed."}


def main() -> None:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    load_errors = []
    for module_name in sys.argv[1:]:
        try:
            suite.addTests(loader.loadTestsFromModule(import_module(module_name)))
        except Exception:
            load_errors.append({"kind": "load_error", "test": module_name, "message": traceback.format_exc()})
    load_errors.extend({"kind": "load_error", "test": None, "message": message} for message in loader.errors)

    result = TestResult()
    if not load_errors:
        suite.run(result)

    report = {
        "tests_run": result.testsRun,
        "passed": result.passed,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": len(result.unexpectedSuccesses),
        "load_errors": len(load_errors),
        "issues": [
            {"kind": issue["kind"],
             "test": _diagnostic(issue["test"], 100) if issue["test"] is not None else None,
             "message": _diagnostic(issue["message"], 600)}
            for issue in islice(load_errors or _issues(result), 6)
        ],
    }
    Path("test_report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
