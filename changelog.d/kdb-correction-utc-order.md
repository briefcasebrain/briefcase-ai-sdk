### Fixed
- `KdbBitemporalBackend.append_correction` compares the correction time with the
  original's on the UTC timeline, so a correction made during the repeated hour
  after a daylight-saving fall-back is no longer refused when both times share a
  time zone.
