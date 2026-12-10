"""The lakeFS package docstring's usage runs offline."""

import textwrap

import briefcase.integrations.lakefs as lakefs


def test_package_usage_runs_with_mock_clients():
    code = textwrap.dedent(lakefs.__doc__.split("Usage:\n", 1)[1].split("\nThe ``versioned``", 1)[0])
    namespace: dict = {}
    exec(compile(code, "lakefs-usage", "exec"), namespace)
    assert namespace["policy"] is not None and namespace["sha"]
