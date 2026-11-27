"""Bounded, strict result parsers for the approved runner protocols.

Never execute report contents. Only normalized counts and case outcomes escape
this module; error messages never echo raw runner output.
"""

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Any

from aeo_contracts.verification import (
    MAX_REPORT_BYTES,
    MAX_TESTS,
    ParsedTestResult,
    TestCaseResult,
    TestCounts,
    TestStatus,
)
from pydantic import ValidationError


class InvalidTestReport(ValueError):
    pass


def parse_json_bytes(payload: bytes, *, max_bytes: int) -> Any:
    if not isinstance(payload, bytes) or not payload or len(payload) > max_bytes:
        raise InvalidTestReport("JSON payload is missing or oversized")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise InvalidTestReport("Duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(_value):
        raise InvalidTestReport("Nonfinite JSON value")

    def bounded_int(value):
        if len(value) > 32:
            raise InvalidTestReport("JSON integer exceeds parser limit")
        return int(value)

    try:
        result = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
            parse_int=bounded_int,
        )
    except (UnicodeError, ValueError, RecursionError) as error:
        raise InvalidTestReport("Malformed JSON payload") from error
    # Bound traversal without recursion; also reject overflowed floating numbers.
    pending = [(result, 0)]
    nodes = 0
    while pending:
        value, depth = pending.pop()
        nodes += 1
        if depth > 32 or nodes > 50_000:
            raise InvalidTestReport("JSON structure exceeds parser limits")
        if isinstance(value, dict):
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth + 1) for item in value)
        elif isinstance(value, float) and not (-float("inf") < value < float("inf")):
            raise InvalidTestReport("Nonfinite JSON value")
    return result


def counts_from_cases(cases: tuple[TestCaseResult, ...]) -> TestCounts:
    counts = Counter(case.status for case in cases)
    return TestCounts(
        total=len(cases),
        passed=counts[TestStatus.PASSED],
        failed=counts[TestStatus.FAILED],
        errors=counts[TestStatus.ERROR],
        skipped=counts[TestStatus.SKIPPED],
        xfailed=counts[TestStatus.XFAILED],
        xpassed=counts[TestStatus.XPASSED],
    )


def parse_structured_report(payload: bytes) -> ParsedTestResult:
    """Canonical JSON object: {counts: {...}, cases: [{case_id,status}, ...]}."""
    try:
        return ParsedTestResult.model_validate(
            parse_json_bytes(payload, max_bytes=MAX_REPORT_BYTES)
        )
    except (ValidationError, InvalidTestReport) as error:
        raise InvalidTestReport("Invalid structured test result") from error


# Deliberately support a strict subset of JUnit rather than treating unknown
# outcome conventions, retries, disabled tests or vendor-specific tags as PASS.
_CASE_ATTRS = {"name", "classname", "time", "file", "line", "url"}
_SUITE_ATTRS = {
    "name",
    "tests",
    "failures",
    "errors",
    "skipped",
    "disabled",
    "time",
    "timestamp",
    "hostname",
    "id",
    "package",
}
_OUTCOMES = {
    "failure": TestStatus.FAILED,
    "error": TestStatus.ERROR,
    "skipped": TestStatus.SKIPPED,
}
_MAX_XML_DEPTH = 12
_MAX_XML_NODES = 25_000


def _validate_leaf(element: ET.Element) -> None:
    if len(element):
        raise InvalidTestReport("Unexpected nested XML report element")


def _validate_aux(element: ET.Element) -> None:
    if element.tag == "properties":
        for child in element:
            if child.tag != "property":
                raise InvalidTestReport("Unsupported XML property element")
            _validate_leaf(child)
    else:
        _validate_leaf(element)


def _declared_count(element: ET.Element, attribute: str) -> int | None:
    value = element.attrib.get(attribute)
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]{1,6}", value) or int(value) > MAX_TESTS:
        raise InvalidTestReport("Invalid declared XML test count")
    return int(value)


def _case(element: ET.Element) -> TestCaseResult:
    if set(element.attrib) - _CASE_ATTRS:
        raise InvalidTestReport("Unknown testcase attribute")
    if (element.text or "").strip():
        raise InvalidTestReport("Unexpected testcase text")
    name = element.attrib.get("name")
    class_name = element.attrib.get("classname")
    if not name or not name.strip():
        raise InvalidTestReport("Testcase name is missing")
    outcomes = []
    for child in element:
        if (child.tail or "").strip():
            raise InvalidTestReport("Unexpected testcase text")
        if child.tag in _OUTCOMES:
            _validate_leaf(child)
            outcome = _OUTCOMES[child.tag]
            if child.tag == "skipped" and "xfail" in child.attrib.get("type", "").lower():
                outcome = TestStatus.XFAILED
            outcomes.append(outcome)
        elif child.tag in {"system-out", "system-err", "properties"}:
            _validate_aux(child)
        else:
            raise InvalidTestReport("Unknown testcase element")
    if len(outcomes) > 1:
        raise InvalidTestReport("Testcase has multiple outcomes")
    return TestCaseResult(
        case_id=f"{class_name}::{name}" if class_name else name,
        status=outcomes[0] if outcomes else TestStatus.PASSED,
    )


def _suite(element: ET.Element, depth: int) -> list[TestCaseResult]:
    if depth > _MAX_XML_DEPTH or set(element.attrib) - _SUITE_ATTRS:
        raise InvalidTestReport("Unsupported XML suite")
    if (element.text or "").strip():
        raise InvalidTestReport("Unexpected suite text")
    cases: list[TestCaseResult] = []
    for child in element:
        if (child.tail or "").strip():
            raise InvalidTestReport("Unexpected suite text")
        if child.tag == "testsuite":
            cases.extend(_suite(child, depth + 1))
        elif child.tag == "testcase" and element.tag == "testsuite":
            cases.append(_case(child))
        elif child.tag in {"properties", "system-out", "system-err"}:
            _validate_aux(child)
        else:
            raise InvalidTestReport("Unknown XML suite element")
        if len(cases) > MAX_TESTS:
            raise InvalidTestReport("Too many test cases")
    counts = counts_from_cases(tuple(cases))
    actual = {
        "tests": counts.total,
        "failures": counts.failed,
        "errors": counts.errors,
        "skipped": counts.skipped + counts.xfailed,
        "disabled": 0,
    }
    for field, expected in actual.items():
        declared = _declared_count(element, field)
        if declared is not None and declared != expected:
            raise InvalidTestReport("XML suite counts do not reconcile")
    # Every leaf suite must declare its test count; aggregate wrappers may
    # omit counts, but any supplied aggregate totals must match exactly.
    if element.tag == "testsuite" and "tests" not in element.attrib:
        raise InvalidTestReport("XML suite must declare its test count")
    return cases


def parse_junit_report(payload: bytes) -> ParsedTestResult:
    if not isinstance(payload, bytes) or not payload or len(payload) > MAX_REPORT_BYTES:
        raise InvalidTestReport("XML report is missing or oversized")
    try:
        source = payload.decode("utf-8")
        # Disallow declarations (DTD, entities, CDATA, comments) and custom
        # processing instructions. No entity expansion, XInclude or network.
        if "\x00" in source or "<!" in source:
            raise InvalidTestReport("XML declaration or entity is forbidden")
        declaration = re.match(r"^\ufeff?<\?xml\s+[^?]*\?>", source)
        remainder = source[declaration.end() :] if declaration else source
        if "<?" in remainder:
            raise InvalidTestReport("XML processing instruction is forbidden")
        root = ET.fromstring(source)
        if root.tag not in {"testsuites", "testsuite"}:
            raise InvalidTestReport("Invalid JUnit root element")
        pending = [(root, 0)]
        nodes = 0
        while pending:
            node, depth = pending.pop()
            nodes += 1
            if depth > _MAX_XML_DEPTH or nodes > _MAX_XML_NODES:
                raise InvalidTestReport("XML report structure exceeds limits")
            pending.extend((child, depth + 1) for child in node)
        cases = tuple(_suite(root, 0))
        return ParsedTestResult(counts=counts_from_cases(cases), cases=cases)
    except (
        UnicodeError,
        ET.ParseError,
        ValidationError,
        RecursionError,
        InvalidTestReport,
    ) as error:
        raise InvalidTestReport("Invalid JUnit XML result") from error
