### Fixed
- Python and Node HTTP exporters now warn and count individual rejections in successful decision batches. Inspect `partial_rejections` in Python or `partialRejections` in Node. Python excludes rejected records from `sent_records`.
- Python continues flushing later batches after a 400, 413 or 422 refusal. Node respects a batch size of one, bounds streamed acknowledgement reads and avoids retries when a successful response cannot be read.
