"""The lakeFS package docstring's usage runs offline."""

import textwrap

import briefcase.integrations.lakefs as lakefs


def test_package_usage_runs_with_mock_clients():
    usage, sep, note = lakefs.__doc__.split("Usage:\n", 1)[1].partition("\nThe ``versioned``")
    assert sep, "the docstring explains when the versioned decorator injects a client"
    assert "@versioned" not in usage  # an uncalled decorator example hid a None client
    code = textwrap.dedent(usage)
    namespace: dict = {}
    exec(compile(code, "lakefs-usage", "exec"), namespace)
    assert namespace["policy"] is not None and namespace["sha"]
