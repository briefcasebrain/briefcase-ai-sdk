"""
lakeFS integration: read objects from a lakeFS repository and record the
commit SHA each read came from. Needs the ``lakefs`` extra, a lakeFS endpoint
and credentials (parameters, or ``LAKEFS_ENDPOINT``, ``LAKEFS_ACCESS_KEY`` and
``LAKEFS_PRIVATE_KEY``). ``mock=True`` runs offline with a fixed commit.

Usage:
    from briefcase.integrations.lakefs import VersionedClient, versioned_context

    # Context manager; the first argument is reserved and may be None
    with versioned_context(None, "acme-workspace", "main", mock=True) as lakefs:
        policy = lakefs.read_object("policies/policy.pdf")
        sha = lakefs.get_commit()

    # Direct client
    client = VersionedClient(repository="acme-workspace", branch="main", mock=True)
    policy = client.read_object("policies/policy.pdf")

The ``versioned`` decorator injects a client only when a client object is
passed as ``briefcase_client=`` or set with
``briefcase.integrations.lakefs.decorators.set_briefcase_client``; without
one it calls the function unversioned.
"""

try:
    from briefcase.integrations.lakefs.client import (
        VersionedClient,
        InstrumentedLakeFSClient,
    )
    from briefcase.integrations.lakefs.lineage import (
        ArtifactLineageClient,
        ArtifactLineageConfig,
        ArtifactCommitInfo,
        ArtifactLineageError,
    )
    from briefcase.integrations.lakefs.context import (
        versioned_context,
        VersionedContextManager,
        lakefs_context,
        LakeFSContextManager,
    )
    from briefcase.integrations.lakefs.decorators import versioned, lakefs_versioned
    from briefcase.integrations.lakefs.branches import (
        BranchManager,
        BranchInfo,
        DiffEntry,
        MergeResult,
        MergeStrategy,
    )
    from briefcase.integrations.lakefs.staged import (
        StagedArtifactClient,
        StagedCommitResult,
        StagedValidationError,
        ValidationResult,
    )
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "briefcase.integrations.lakefs requires the 'lakefs' extra.\n"
        "Install it with: pip install briefcase-ai[lakefs]"
    ) from exc

__all__ = [
    "VersionedClient",
    "ArtifactLineageClient",
    "ArtifactLineageConfig",
    "ArtifactCommitInfo",
    "ArtifactLineageError",
    "versioned_context",
    "VersionedContextManager",
    "versioned",
    "BranchManager",
    "BranchInfo",
    "DiffEntry",
    "MergeResult",
    "MergeStrategy",
    "StagedArtifactClient",
    "StagedCommitResult",
    "StagedValidationError",
    "ValidationResult",
    # Backwards compatibility
    "InstrumentedLakeFSClient",
    "lakefs_context",
    "LakeFSContextManager",
    "lakefs_versioned",
]
