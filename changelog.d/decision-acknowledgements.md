### Fixed
- Python and Node HTTP exporters now warn and count individual rejections in successful decision batches. Inspect `partial_rejections` in Python or `partialRejections` in Node. Python excludes rejected records from `sent_records`.
