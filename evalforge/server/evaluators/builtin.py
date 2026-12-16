"""Built-in scoring rules adapted from Phoenix's server evaluators.

Copyright 2025 Arize AI, Inc. All Rights Reserved.
Modified for EvalForge from src/phoenix/server/api/evaluators.py at 14c193cfa.
See third_party/phoenix-server/LICENSE and IP_NOTICE for the upstream terms.
"""

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from decimal import Decimal, localcontext
from itertools import islice
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, FiniteFloat, JsonValue

from evalforge.models import EvaluationResult

# Phoenix casts mapped values for string fields before validating the inputs.
TextInput = Annotated[str, BeforeValidator(str)]


class BuiltinEvaluator(BaseModel, ABC):
    """Validate resolved inputs and score them without external services."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    key: ClassVar[str]
    description: ClassVar[str]
    output_type: ClassVar[Literal["CATEGORICAL", "CONTINUOUS"]]
    optimization_direction: ClassVar[Literal["MAXIMIZE", "MINIMIZE"]] = "MAXIMIZE"
    upper_bound: ClassVar[float | None] = None

    @classmethod
    def output_configs(cls) -> list[dict[str, JsonValue]]:
        if cls.output_type == "CONTINUOUS":
            config: dict[str, JsonValue] = {
                "name": cls.key, "type": cls.output_type,
                "optimization_direction": cls.optimization_direction, "lower_bound": 0.0,
            }
            if cls.upper_bound is not None:
                config["upper_bound"] = cls.upper_bound
            return [config]
        return [{
            "name": cls.key,
            "type": cls.output_type,
            "optimization_direction": cls.optimization_direction,
            "values": [{"label": "true", "score": 1.0}, {"label": "false", "score": 0.0}],
        }]

    @classmethod
    def evaluate(cls, inputs: Mapping[str, JsonValue]) -> EvaluationResult:
        return cls.model_validate(dict(inputs))._score()

    @abstractmethod
    def _score(self) -> EvaluationResult:
        ...


def _match_result(matched: bool, explanation: str) -> EvaluationResult:
    return EvaluationResult(score=float(matched), label="true" if matched else "false",
                            explanation=explanation)


class ContainsEvaluator(BuiltinEvaluator):
    key = "contains"
    description = "Checks whether the text contains any or all of the comma-separated words."
    output_type = "CATEGORICAL"

    words: TextInput
    text: TextInput
    case_sensitive: bool = False
    require_all: bool = False

    def _score(self) -> EvaluationResult:
        words = [word.strip() for word in self.words.split(",") if word.strip()]
        if not words:
            return _match_result(False, "No valid words were provided to check.")

        match_fn = all if self.require_all else any
        if self.case_sensitive:
            matched = match_fn(word in self.text for word in words)
        else:
            text_lower = self.text.lower()
            matched = match_fn(word.lower() in text_lower for word in words)
        condition = "All words" if self.require_all else "At least one word"
        outcome = "found" if matched else "not found"
        return _match_result(matched, f"{condition} required ({outcome}).")


class ExactMatchEvaluator(BuiltinEvaluator):
    key = "exact_match"
    description = "Checks whether the actual text exactly matches the expected text."
    output_type = "CATEGORICAL"

    expected: TextInput
    actual: TextInput
    case_sensitive: bool = True

    def _score(self) -> EvaluationResult:
        if self.case_sensitive:
            matched = self.expected == self.actual
        else:
            matched = self.expected.lower() == self.actual.lower()
        return _match_result(matched, f"expected {'matches' if matched else 'does not match'} actual")


class RegexEvaluator(BuiltinEvaluator):
    key = "regex"
    description = "Checks whether the text matches a regular expression."
    output_type = "CATEGORICAL"

    pattern: TextInput
    text: TextInput
    full_match: bool = False

    def _score(self) -> EvaluationResult:
        match_fn = re.fullmatch if self.full_match else re.search
        try:
            matched = match_fn(self.pattern, self.text) is not None
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern: {exc}") from exc
        match_type = "full match" if self.full_match else "search"
        outcome = "matched" if matched else "did not match"
        return _match_result(matched, f"pattern {outcome} ({match_type})")


def _levenshtein_distance(s1: str, s2: str) -> int:
    if len(s1) < len(s2):
        s1, s2 = s2, s1
    if len(s2) == 0:
        return len(s1)

    previous_row = list(range(len(s2) + 1))
    for i, c1 in enumerate(s1):
        current_row = [i + 1]
        for j, c2 in enumerate(s2):
            insertions = previous_row[j + 1] + 1
            deletions = current_row[j] + 1
            substitutions = previous_row[j] + (c1 != c2)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row

    return previous_row[-1]


class LevenshteinDistanceEvaluator(BuiltinEvaluator):
    key = "levenshtein_distance"
    description = "Calculates the Levenshtein edit distance between two strings."
    output_type = "CONTINUOUS"
    optimization_direction = "MINIMIZE"

    expected: TextInput
    actual: TextInput
    case_sensitive: bool = True

    def _score(self) -> EvaluationResult:
        expected, actual = self.expected, self.actual
        if not self.case_sensitive:
            expected, actual = expected.lower(), actual.lower()
        distance = _levenshtein_distance(expected, actual)
        return EvaluationResult(score=float(distance), explanation=f"Edit distance is {distance}.")


def _json_diff_count(expected: JsonValue, actual: JsonValue) -> int:
    if type(expected) is not type(actual):
        return 1

    if isinstance(expected, dict) and isinstance(actual, dict):
        diff = 0
        all_keys = set(expected.keys()) | set(actual.keys())
        for key in all_keys:
            if key not in expected:
                diff += 1
            elif key not in actual:
                diff += 1
            else:
                diff += _json_diff_count(expected[key], actual[key])
        return diff

    if isinstance(expected, list) and isinstance(actual, list):
        diff = abs(len(expected) - len(actual))
        for i in range(min(len(expected), len(actual))):
            diff += _json_diff_count(expected[i], actual[i])
        return diff

    return 0 if expected == actual else 1


class JSONDistanceEvaluator(BuiltinEvaluator):
    key = "json_distance"
    description = "Counts structural and value differences between two JSON values."
    output_type = "CONTINUOUS"
    optimization_direction = "MINIMIZE"

    expected: JsonValue
    actual: JsonValue
    parse_strings: bool = True

    def _parse(self, value: JsonValue, parameter: str) -> JsonValue:
        if self.parse_strings and isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in '{parameter}': {exc}") from exc
        return value

    def _score(self) -> EvaluationResult:
        expected = self._parse(self.expected, "expected")
        actual = self._parse(self.actual, "actual")
        distance = _json_diff_count(expected, actual)
        return EvaluationResult(score=float(distance),
                                explanation=f"JSON structures have {distance} difference(s).")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _parse_json(value: JsonValue, parse_strings: bool) -> JsonValue:
    if parse_strings and isinstance(value, str):
        return json.loads(value, parse_constant=_reject_json_constant)
    return value


def _json_path_child(path: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    if key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


class JSONSchemaEvaluator(BuiltinEvaluator):
    key = "json_schema"
    description = "Checks whether the output satisfies a JSON Schema (Draft 2020-12)."
    output_type = "CATEGORICAL"

    actual: JsonValue
    schema_definition: dict[str, JsonValue] | bool
    parse_strings: bool = True

    def _score(self) -> EvaluationResult:
        from jsonschema import Draft202012Validator
        from referencing import Registry

        Draft202012Validator.check_schema(self.schema_definition)
        validator = Draft202012Validator(self.schema_definition, registry=Registry())
        try:
            actual = _parse_json(self.actual, self.parse_strings)
        except ValueError:
            return _match_result(False, "$: actual is not valid JSON.")

        error = next(validator.iter_errors(actual), None)
        if error is None:
            return _match_result(True, "Actual satisfies the JSON Schema.")

        path = "$"
        for key in error.absolute_path:
            path = _json_path_child(path, key)
        if error.validator == "required":
            missing_key = next(key for key in error.validator_value if key not in error.instance)
            path = _json_path_child(path, missing_key)
        keyword = error.validator or "false schema"
        return _match_result(False, f"{path}: violates {keyword}.")


def _json_subset_mismatch(expected: JsonValue, actual: JsonValue, path: str = "$") -> str | None:
    if type(expected) is not type(actual):
        # A JSON number can be represented as an integer or a float. Booleans are distinct.
        if type(expected) in (int, float) and type(actual) in (int, float) and expected == actual:
            return None
        return f"{path}: value or type differs."

    if isinstance(expected, dict):
        for key, value in expected.items():
            child_path = _json_path_child(path, key)
            if key not in actual:
                return f"{child_path}: required field is missing."
            mismatch = _json_subset_mismatch(value, actual[key], child_path)
            if mismatch is not None:
                return mismatch
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            return f"{path}: array length differs."
        for index, (expected_item, actual_item) in enumerate(zip(expected, actual)):
            mismatch = _json_subset_mismatch(expected_item, actual_item, _json_path_child(path, index))
            if mismatch is not None:
                return mismatch
    elif expected != actual:
        return f"{path}: value differs."
    return None


class JSONSubsetEvaluator(BuiltinEvaluator):
    key = "json_subset"
    description = "Matches the expected JSON fields and values while allowing extra object fields."
    output_type = "CATEGORICAL"

    expected: JsonValue
    actual: JsonValue
    parse_strings: bool = True

    def _score(self) -> EvaluationResult:
        expected = _parse_json(self.expected, self.parse_strings)
        try:
            actual = _parse_json(self.actual, self.parse_strings)
        except ValueError:
            return _match_result(False, "$: actual is not valid JSON.")
        mismatch = _json_subset_mismatch(expected, actual)
        return _match_result(mismatch is None, mismatch or "Actual contains the expected JSON.")


class NumericMatchEvaluator(BuiltinEvaluator):
    key = "numeric_match"
    description = "Checks whether the absolute difference between two numbers is within the tolerance."
    output_type = "CATEGORICAL"

    expected: int | FiniteFloat
    actual: int | FiniteFloat
    tolerance: Annotated[int, Field(ge=0)] | Annotated[FiniteFloat, Field(ge=0)] = 0

    def _score(self) -> EvaluationResult:
        expected, actual = Decimal(str(self.expected)), Decimal(str(self.actual))
        tolerance = Decimal(str(self.tolerance))
        with localcontext() as context:
            # Preserve small differences and values exactly on the tolerance boundary.
            largest_place = max(expected.adjusted(), actual.adjusted())
            smallest_place = min(expected.as_tuple().exponent, actual.as_tuple().exponent)
            context.prec = max(context.prec, largest_place - smallest_place + 2)
            difference = abs(actual - expected)
        matched = difference <= tolerance
        relation = "within" if matched else "exceeds"
        return _match_result(matched, f"Absolute difference {difference} {relation} tolerance {tolerance}.")


class ListF1Evaluator(BuiltinEvaluator):
    key = "list_f1"
    description = "Computes F1 for two lists of strings or integer IDs, ignoring order and duplicates."
    output_type = "CONTINUOUS"
    upper_bound = 1.0

    actual: list[str | int]
    expected: list[str | int]

    def _score(self) -> EvaluationResult:
        actual, expected = set(self.actual), set(self.expected)
        if not actual and not expected:
            return EvaluationResult(score=1.0, explanation="Both lists are empty.")
        matches = len(actual & expected)
        return EvaluationResult(
            score=2 * matches / (len(actual) + len(expected)),
            explanation=f"Matched {matches} IDs across {len(actual)} predicted and {len(expected)} expected IDs.",
        )


def _id_preview(ids: Iterable[str | int], total: int) -> str:
    parts = []
    for item in islice(ids, 5):
        text = repr(item)
        parts.append(text if len(text) <= 80 else f"{text[:77]}...")
    if total > len(parts):
        parts.append(f"and {total - len(parts)} more")
    return ", ".join(parts) or "none"


class RetrievalRecallAtKEvaluator(BuiltinEvaluator):
    key = "retrieval_recall_at_k"
    description = "Measures how many relevant IDs appear in the first K positions of the ranked retrieval list."
    output_type = "CONTINUOUS"
    upper_bound = 1.0

    actual: list[str | int]
    expected: list[str | int] = Field(min_length=1)
    k: int = Field(gt=0)

    def _score(self) -> EvaluationResult:
        expected = dict.fromkeys(self.expected)
        top_ids = set(self.actual[:self.k])
        matches = len(top_ids.intersection(expected))
        hit = _id_preview((item for item in expected if item in top_ids), matches)
        missed = _id_preview((item for item in expected if item not in top_ids), len(expected) - matches)
        return EvaluationResult(
            score=matches / len(expected),
            explanation=f"Recall@{self.k}: {matches}/{len(expected)}. Matched: {hit}. Missed: {missed}.",
        )


_REGISTRY = {
    evaluator.key: evaluator
    for evaluator in (ContainsEvaluator, ExactMatchEvaluator, RegexEvaluator,
                      LevenshteinDistanceEvaluator, JSONDistanceEvaluator, JSONSchemaEvaluator,
                      JSONSubsetEvaluator, NumericMatchEvaluator, ListF1Evaluator, RetrievalRecallAtKEvaluator)
}


def list_builtin_evaluators() -> tuple[type[BuiltinEvaluator], ...]:
    return tuple(_REGISTRY.values())


def get_builtin_evaluator(key: str) -> type[BuiltinEvaluator]:
    return _REGISTRY[key]
