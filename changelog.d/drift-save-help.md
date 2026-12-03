### Fixed
- `briefcase-ai drift baseline save --help` says principal directions are
  saved only from 3 or more embeddings with the native extension; with fewer,
  or without it, the profile holds the embedding centroid alone.
