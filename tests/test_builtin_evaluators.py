import unittest

from pydantic import ValidationError

from evalforge.server.evaluators.builtin import get_builtin_evaluator, list_builtin_evaluators
from evalforge.server.evaluators.execution import evaluate_builtin


class BuiltinExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_regex_can_score_in_a_child_process_from_package_entrypoint(self):
        result, error = await evaluate_builtin("regex", {"pattern": r"工单\d+", "text": "已创建工单42"})
        self.assertIsNone(error)
        self.assertEqual((result.score, result.label), (1.0, "true"))

    async def test_invalid_schema_and_unresolved_references_are_evaluation_errors(self):
        for schema in ({"type": "typo"}, {"$ref": "https://example.invalid/schema.json"}):
            with self.subTest(schema=schema):
                result, error = await evaluate_builtin("json_schema", {"actual": {}, "schema_definition": schema})
                self.assertEqual(error, "评分器或输入无效")
                self.assertIsNone(result.score)


class BuiltinEvaluatorTests(unittest.TestCase):
    def test_registered_rules_expose_input_and_output_definitions(self):
        expected = {
            "contains": ("CATEGORICAL", "MAXIMIZE"),
            "exact_match": ("CATEGORICAL", "MAXIMIZE"),
            "regex": ("CATEGORICAL", "MAXIMIZE"),
            "levenshtein_distance": ("CONTINUOUS", "MINIMIZE"),
            "json_distance": ("CONTINUOUS", "MINIMIZE"),
            "json_schema": ("CATEGORICAL", "MAXIMIZE"),
            "json_subset": ("CATEGORICAL", "MAXIMIZE"),
            "numeric_match": ("CATEGORICAL", "MAXIMIZE"),
            "list_f1": ("CONTINUOUS", "MAXIMIZE"),
            "retrieval_recall_at_k": ("CONTINUOUS", "MAXIMIZE"),
        }
        self.assertEqual({rule.key for rule in list_builtin_evaluators()}, expected.keys())
        for key, (output_type, direction) in expected.items():
            with self.subTest(key=key):
                rule = get_builtin_evaluator(key)
                self.assertTrue(rule.model_json_schema()["required"])
                config, = rule.output_configs()
                self.assertEqual((config["name"], config["type"], config["optimization_direction"]),
                                 (key, output_type, direction))

    def test_text_match_options_and_string_coercion(self):
        cases = (
            ("contains", {"words": "YES, no", "text": "yesterday"}, True),
            ("contains", {"words": "yes,no", "text": "yes", "require_all": True}, False),
            ("contains", {"words": " , ", "text": "yes", "require_all": True}, False),
            ("exact_match", {"actual": "Hello", "expected": "hello"}, False),
            ("exact_match", {"actual": "Hello", "expected": "hello", "case_sensitive": False}, True),
            ("exact_match", {"actual": " hello", "expected": "hello"}, False),
            ("exact_match", {"actual": 123, "expected": "123"}, True),
            ("regex", {"pattern": r"\d+", "text": "ID 42"}, True),
            ("regex", {"pattern": r"\d+", "text": "ID 42", "full_match": True}, False),
        )
        for key, inputs, matched in cases:
            with self.subTest(key=key, inputs=inputs):
                result = get_builtin_evaluator(key).evaluate(inputs)
                self.assertEqual(result.score, float(matched))
                self.assertEqual(result.label, str(matched).lower())

    def test_distance_rules_keep_phoenix_scoring(self):
        cases = (
            ("levenshtein_distance", {"expected": "kitten", "actual": "sitting"}, 3.0),
            ("levenshtein_distance", {"expected": "", "actual": "ab"}, 2.0),
            ("json_distance", {"expected": {"items": [True, 1]},
                               "actual": '{"items": [1, 1.0, null]}'}, 3.0),
            ("json_distance", {"expected": "plain", "actual": "plain", "parse_strings": False}, 0.0),
        )
        for key, inputs, score in cases:
            with self.subTest(key=key, inputs=inputs):
                result = get_builtin_evaluator(key).evaluate(inputs)
                self.assertEqual(result.score, score)
                self.assertIsNone(result.label)

    def test_invalid_input_raises_instead_of_returning_a_score(self):
        with self.assertRaises(ValidationError):
            get_builtin_evaluator("exact_match").evaluate({"expected": "missing actual"})
        with self.assertRaisesRegex(ValueError, "Invalid regex pattern"):
            get_builtin_evaluator("regex").evaluate({"pattern": "[", "text": "hello"})
        with self.assertRaisesRegex(ValueError, "Invalid JSON in 'actual'"):
            get_builtin_evaluator("json_distance").evaluate({"expected": {}, "actual": "plain"})

    def test_json_schema_resolves_local_refs_and_explains_first_failure(self):
        rule = get_builtin_evaluator("json_schema")
        schema = {
            "type": "object",
            "required": ["action"],
            "properties": {"action": {"$ref": "#/$defs/action"}},
            "$defs": {"action": {"enum": ["approve", "reject"]}},
        }
        for actual, score, detail in (
            ('{"action":"approve"}', 1.0, "satisfies"),
            ({"action": "ignore"}, 0.0, "$.action: violates enum"),
            ({}, 0.0, "$.action: violates required"),
            ("NaN", 0.0, "not valid JSON"),
        ):
            with self.subTest(actual=actual):
                result = rule.evaluate({"actual": actual, "schema_definition": schema})
                self.assertEqual(result.score, score)
                self.assertIn(detail, result.explanation)
        self.assertEqual(rule.evaluate({"actual": {}, "schema_definition": False}).score, 0.0)

    def test_json_subset_ignores_only_extra_object_fields(self):
        rule = get_builtin_evaluator("json_subset")
        expected = {"items": [{"name.id": "a"}, None]}
        for actual, score, detail in (
            ('{"items":[{"name.id":"a","extra":1},null],"extra":0}', 1.0, "contains"),
            ({"items": [{}, None]}, 0.0, '$.items[0]["name.id"]: required field is missing'),
            ({"items": [None, {"name.id": "a"}]}, 0.0, "$.items[0]: value or type differs"),
            ({"items": [{"name.id": "a"}, None, None]}, 0.0, "$.items: array length differs"),
            ("plain", 0.0, "not valid JSON"),
        ):
            with self.subTest(actual=actual):
                result = rule.evaluate({"expected": expected, "actual": actual})
                self.assertEqual(result.score, score)
                self.assertIn(detail, result.explanation)
        self.assertEqual(rule.evaluate({"expected": True, "actual": 1}).score, 0.0)
        self.assertEqual(rule.evaluate({"expected": 1, "actual": 1.0}).score, 1.0)
        self.assertEqual(rule.evaluate({"expected": "plain", "actual": "plain", "parse_strings": False}).score, 1.0)
        with self.assertRaises(ValueError):
            rule.evaluate({"expected": "plain", "actual": {}})

    def test_numeric_match_includes_tolerance_boundary_and_keeps_integer_precision(self):
        rule = get_builtin_evaluator("numeric_match")
        for actual, score in ((100.01, 1.0), (99.99, 1.0), (100.011, 0.0)):
            with self.subTest(actual=actual):
                result = rule.evaluate({"expected": 100, "actual": actual, "tolerance": 0.01})
                self.assertEqual(result.score, score)
                self.assertIn("tolerance 0.01", result.explanation)
        self.assertEqual(rule.evaluate({"expected": 10**30, "actual": 10**30 + 1}).score, 0.0)
        for actual, tolerance in ((True, 0), ("100", 0), (float("inf"), 0), (100, -1)):
            with self.subTest(actual=actual, tolerance=tolerance), self.assertRaises(ValidationError):
                rule.evaluate({"expected": 100, "actual": actual, "tolerance": tolerance})

    def test_list_f1_uses_sets_and_handles_empty_lists(self):
        rule = get_builtin_evaluator("list_f1")
        for actual, expected, score in (
            (["refund", "invoice", "refund"], ["refund", "support"], 0.5),
            ([1, 2, 1], [2, 1], 1.0),
            ([42], ["42"], 0.0),
            ([], [], 1.0),
            ([], ["refund"], 0.0),
            (["refund"], [], 0.0),
        ):
            with self.subTest(actual=actual, expected=expected):
                result = rule.evaluate({"actual": actual, "expected": expected})
                self.assertEqual(result.score, score)
                self.assertIsNone(result.label)

    def test_retrieval_recall_cuts_ranking_before_deduplication(self):
        rule = get_builtin_evaluator("retrieval_recall_at_k")
        expected = ["p2", "p7", "p2"]
        actual = ["p2", "p2", "p9", "p7"]
        result = rule.evaluate({"actual": actual, "expected": expected, "k": 3})
        self.assertEqual(result.score, 0.5)
        self.assertEqual(result.explanation, "Recall@3: 1/2. Matched: 'p2'. Missed: 'p7'.")
        self.assertEqual(rule.evaluate({"actual": actual, "expected": expected, "k": 10}).score, 1.0)
        self.assertEqual(rule.evaluate({"actual": [], "expected": expected, "k": 3}).score, 0.0)

    def test_list_rules_require_typed_arrays_and_recall_requires_labels_and_cutoff(self):
        for key, inputs in (
            ("list_f1", {"actual": "[1]", "expected": [1]}),
            ("list_f1", {"actual": [{"id": 1}], "expected": [1]}),
            ("list_f1", {"actual": [True], "expected": [1]}),
            ("retrieval_recall_at_k", {"actual": [], "expected": [], "k": 3}),
            ("retrieval_recall_at_k", {"actual": [], "expected": [1], "k": 0}),
            ("retrieval_recall_at_k", {"actual": [], "expected": [1], "k": 1.5}),
        ):
            with self.subTest(key=key, inputs=inputs), self.assertRaises(ValidationError):
                get_builtin_evaluator(key).evaluate(inputs)
