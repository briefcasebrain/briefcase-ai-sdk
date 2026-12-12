"""Regression checks for reconciling pytest runs on different platforms."""

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import check_pytest_coverage as coverage


class CoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.expected = self.root / "collection.txt"
        self.expected.write_text("tests/test_x.py::Example::test_x[a::b]\n")
        self.case = '<testcase classname="tests.test_x.Example" name="test_x[a::b]">{}</testcase>'

    def check(self, *cases, ci=False):
        args = ["--expected", str(self.expected)]
        if ci:
            args.append("--ci-facade")
        for i, body in enumerate(cases):
            report = self.root / f"report{i}.xml"
            report.write_text(f"<testsuite>{body}</testsuite>")
            args.append(str(report))
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            return coverage.main(args)

    def test_another_parameter_or_class_cannot_cover_a_skip(self):
        skipped = self.case.format('<skipped message="missing package"/>')
        passed = self.case.format("")
        self.assertEqual(self.check(skipped, passed), 0)
        for wrong in ("a::c", "a"):
            self.assertEqual(self.check(skipped, passed.replace("a::b", wrong)), 1)
        self.assertEqual(self.check(skipped, passed.replace("Example", "Other")), 1)

    def test_a_missing_case_fails_even_if_every_remaining_test_passes(self):
        self.assertEqual(self.check(self.case.format("").replace("test_x", "test_y")), 1)

    def test_no_pass_can_cancel_an_error_or_failure(self):
        for outcome in ("<error/>", "<failure/>"):
            self.assertEqual(self.check(self.case.format(outcome), self.case.format("")), 1)

    def test_empty_duplicate_and_incomplete_reports_fail(self):
        passed = self.case.format("")
        for body in ("", passed * 2, f'<testsuite tests="2">{passed}</testsuite>'):
            with self.assertRaises(SystemExit):
                self.check(body)

    def test_ci_allows_only_exact_live_tests_with_expected_reasons(self):
        passed = self.case.format("")
        live = ('<testcase classname="tests.cli.test_engine_live" name="test_managed_endpoint_identity">'
                '<skipped message="requires an explicitly configured managed engine"/></testcase>')
        self.assertEqual(self.check(passed, live), 1)
        self.assertEqual(self.check(passed, live, ci=True), 0)
        self.assertEqual(self.check(passed, live.replace("identity", "different"), ci=True), 1)
        self.assertEqual(self.check(passed, live.replace("requires", "missing library for"), ci=True), 1)


if __name__ == "__main__":
    unittest.main()
