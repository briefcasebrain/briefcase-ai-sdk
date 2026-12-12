"""Reconcile pytest JUnit results with a collection, keeping failures across runs."""

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Only the live engine requires external provisioning in CI. Match individual
# test names AND reasons, so an import failure or new skip still fails the job.
_SERVER = "set BRIEFCASE_OCIJJ_ADDR to run against a live oci-jj-server"
_OCI = "tests.cli.test_ocijj_live"
CI_OPT_INS = {
    ("tests.cli.test_engine_live", "test_managed_endpoint_identity"): {
        "requires an explicitly configured managed engine",
    },
    **{(_OCI, name): {_SERVER} for name in (
        "test_doctor_sees_the_oci_jj_v1_api", "test_dataset_and_secret_registries", "test_gate_run_lifecycle",
        "test_hunt_run_is_queued", "test_results_without_checkpoint_asks_for_one",
        "test_unknown_ref_is_reported_and_marked_error", "test_dry_run_builds_the_call_without_sending_it",
    )},
    (_OCI, "test_call_without_token_is_refused"): {_SERVER, "server auth not configured"},
    (_OCI, "test_reader_token_cannot_submit"): {_SERVER, "no reader token given"},
}


def collection(path):
    """Translate pytest --collect-only -q node IDs to JUnit class and case names."""
    expected = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        address, bracket, params = line.partition("[")
        if ".py::" not in address:
            continue
        module, *classes, name = address.split("::")
        key = (".".join([module[:-3].replace("/", "."), *classes]), name + bracket + params)
        if key in expected:
            sys.exit(f"Duplicate test in {path}: {line}")
        expected.add(key)
    if not expected:
        sys.exit(f"No pytest node IDs in {path}")
    return expected


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ci-facade", action="store_true", help="allow only the known external engine opt-ins")
    parser.add_argument("--expected", help="pytest --collect-only -q output listing required test IDs")
    parser.add_argument("reports", nargs="+")
    args = parser.parse_args(argv)
    if args.ci_facade and not args.expected:
        parser.error("--ci-facade requires --expected")
    expected = collection(args.expected) if args.expected else set()
    passed = set()
    skipped = {}
    failed = set()
    for report in args.reports:
        root = ET.parse(report).getroot()
        cases = root.findall(".//testcase")
        if not cases:
            sys.exit(f"No test cases in {report}")
        for suite in root.iter("testsuite"):
            if int(suite.get("errors", "0")) or int(suite.get("failures", "0")):
                sys.exit(f"Failed test suite in {report}")
            if "tests" in suite.attrib and int(suite.attrib["tests"]) != len(suite.findall(".//testcase")):
                sys.exit(f"Incomplete test suite in {report}")
        seen = set()
        for case in cases:
            key = (case.get("classname", ""), case.attrib["name"])
            skip = case.find("skipped")
            if case.find("error") is not None or case.find("failure") is not None:
                failed.add(key)
            elif key in seen:
                sys.exit(f"Duplicate test in {report}: {key}")
            elif skip is None:
                passed.add(key)
            else:
                skipped.setdefault(key, set()).add(skip.get("message", ""))
            seen.add(key)

    absent = expected - passed - skipped.keys() - failed
    missing = skipped.keys() - passed
    if args.ci_facade:
        missing = {key for key in missing if not skipped[key] <= CI_OPT_INS.get(key, set())}
    for key in sorted(failed | missing | absent):
        reason = "failed" if key in failed else "absent" if key in absent else ", ".join(sorted(skipped[key]))
        print(f"{key[0]}::{key[1]} {reason}", file=sys.stderr)
    print(f"{len(passed - failed)} distinct passes, {len(failed)} failures, {len(absent)} absent, "
          f"{len(missing)} uncovered skips, {len(skipped.keys() - passed - missing)} allowed opt-ins")
    return int(bool(failed or missing or absent or not passed))


if __name__ == "__main__":
    sys.exit(main())
