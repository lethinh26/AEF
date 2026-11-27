import json

import pytest
from aeo_contracts.verification import MAX_REPORT_BYTES
from aeo_contracts.verification import TestStatus as Outcome
from aeo_platform.test_reports import (
    InvalidTestReport,
    parse_junit_report,
    parse_structured_report,
)


def test_junit_reconciles_nested_suites_and_counts():
    result = parse_junit_report(
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<testsuites tests="4" failures="1" errors="1" skipped="1">'
        b'<testsuite name="first" tests="2" failures="1" errors="0" skipped="0">'
        b'<testcase classname="demo" name="ok"/>'
        b'<testcase classname="demo" name="bad"><failure>untrusted output</failure></testcase>'
        b'</testsuite><testsuite name="second" tests="2" failures="0" errors="1" skipped="1">'
        b'<testcase classname="demo" name="exception"><error/></testcase>'
        b'<testcase classname="demo" name="expected_failure"><skipped type="pytest.xfail"/></testcase>'
        b"</testsuite></testsuites>"
    )
    assert result.counts.model_dump() == {
        "total": 4,
        "passed": 1,
        "failed": 1,
        "errors": 1,
        "skipped": 0,
        "xfailed": 1,
        "xpassed": 0,
    }
    assert [case.status for case in result.cases] == [
        Outcome.PASSED,
        Outcome.FAILED,
        Outcome.ERROR,
        Outcome.XFAILED,
    ]
    assert "untrusted output" not in result.model_dump_json()


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b'<testsuite tests="1"/>',
        b'<testsuite tests="2"><testcase name="a"/></testsuite>',
        b'<testsuite tests="1" failures="1"><testcase name="a"/></testsuite>',
        b'<testsuite tests="1" disabled="1"><testcase name="a"/></testsuite>',
        b'<testsuite tests="-1"/>',
        b'<testsuite tests="1"><testcase/></testsuite>',
        b'<testsuite tests="2"><testcase name="a"/><testcase name="a"/></testsuite>',
        b'<testsuite tests="1"><testcase name="a" status="notrun"/></testsuite>',
        b'<testsuite tests="1"><testcase name="a">FAILED</testcase></testsuite>',
        b'<testsuite tests="1"><testcase name="a"/>unexpected result</testsuite>',
        b'<?xml malformed?><testsuite tests="1"><testcase name="a"/></testsuite>',
        b'<testsuite tests="1"><testcase name="a"><flakyFailure/></testcase></testsuite>',
        b'<testsuite tests="1"><testcase name="a"><failure/><skipped/></testcase></testsuite>',
        b'<testsuite tests="1"><system-out><testcase name="a"/></system-out></testsuite>',
        b'<testsuite tests="1"><testcase name="a"><properties><testcase name="b"/></properties></testcase></testsuite>',
        b'<testsuite tests="1"><testcase name="a"></testsuite>',
        b'<testsuite><testcase name="a"/></testsuite>',
        b'<testsuite tests="1"><testcase name="a"/><?run arbitrary?></testsuite>',
        b'<!DOCTYPE testsuite [<!ENTITY x SYSTEM "file:///forbidden">]><testsuite tests="1"><testcase name="&x;"/></testsuite>',
        b'<!DOCTYPE testsuite [<!ENTITY a "abc"><!ENTITY b "&a;&a;">]><testsuite tests="1"><testcase name="&b;"/></testsuite>',
        b'<testsuite tests="1" xmlns="urn:unexpected"><testcase name="a"/></testsuite>',
        b"<testsuites>" * 20 + b"</testsuites>" * 20,
        b"x" * (MAX_REPORT_BYTES + 1),
        '<testsuite tests="0"/>'.encode("utf-16"),
    ],
)
def test_junit_rejects_malformed_or_ambiguous_reports(payload):
    with pytest.raises(InvalidTestReport):
        parse_junit_report(payload)


def test_junit_zero_tests_is_not_pass():
    result = parse_junit_report(b'<testsuites><testsuite tests="0"/></testsuites>')
    assert result.counts.total == 0
    assert not result.counts.all_passed


def report(cases, **counts):
    return json.dumps(
        {
            "counts": {
                "total": len(cases),
                "passed": len(cases),
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                **counts,
            },
            "cases": [{"case_id": identifier, "status": status} for identifier, status in cases],
        }
    ).encode()


@pytest.mark.parametrize(
    "payload",
    [
        report([("a", "passed")], total=-1),
        report([("a", "passed")], total=True),
        report([("a", "passed")], passed="1"),
        report([("a", "passed")], skipped=1, passed=0),
        report([("a", "passed"), ("a", "passed")]),
        report([("a", "unknown")]),
        b'{"counts":{"total":0,"total":1},"cases":[]}',
        b'{"counts":{"total":0,"passed":NaN},"cases":[]}',
        b'{"counts":{"total":0,"passed":1e999},"cases":[]}',
        b'{"counts":{"total":0,"passed":0,"failed":0,"errors":0,"skipped":0},"cases":[],"extra":true}',
        b"[" * 1000 + b"]" * 1000,
        b"x" * (MAX_REPORT_BYTES + 1),
    ],
)
def test_structured_parser_rejects_inconsistent_counts_and_malicious_input(payload):
    with pytest.raises(InvalidTestReport):
        parse_structured_report(payload)


@pytest.mark.parametrize(
    "status,count_key",
    [
        ("skipped", "skipped"),
        ("xfailed", "xfailed"),
        ("xpassed", "xpassed"),
        ("error", "errors"),
        ("failed", "failed"),
    ],
)
def test_nonpassing_status_is_never_pass(status, count_key):
    result = parse_structured_report(report([("a", status)], passed=0, **{count_key: 1}))
    assert not result.counts.all_passed
