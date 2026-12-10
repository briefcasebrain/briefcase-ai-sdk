### Added
- `briefcase-ai dataset missingness NAME@V` and
  `briefcase.datasets.missingness.missingness_report` flag input fields whose
  blanks predict the 0/1 reference: `|AUC - 0.5|` of the blank indicator above
  `--threshold` (default 0.05) and twice its standard error. Fields that go
  blank on the same cases are grouped. Exit 0 clean, 1 flagged, 2 usage.
