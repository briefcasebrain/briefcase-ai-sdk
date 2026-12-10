### Fixed
- The `lakefs` extra requires `lakefs>=0.14.0`, the version the client's error message names; it allowed 0.1. The `briefcase.integrations.lakefs` docstring no longer cites a `BriefcaseClient` class that does not exist, and its example runs offline with `mock=True`.
