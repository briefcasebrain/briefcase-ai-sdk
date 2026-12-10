"""
lakeFS integration: read objects from a lakeFS repository and record the
commit SHA each read came from. Needs the ``lakefs`` extra, a lakeFS endpoint
and credentials (parameters, or ``LAKEFS_ENDPOINT``, ``LAKEFS_ACCESS_KEY`` and
``LAKEFS_PRIVATE_KEY``). ``mock=True`` runs offline with a fixed commit.

Usage:
    from briefcase.integrations.lakefs import VersionedClient, versioned, versioned_context

    # Context manager; the first argument is reserved and may be None
    with versioned_context(None, "acme-workspace", "main", mock=True) as lakefs:
        policy = lakefs.read_object("policies/policy.pdf")
        sha = lakefs.get_commit()

    # Decorator: the client arrives as the ``versioned_client`` argument
    @versioned(repository="acme-workspace", mock=True)
    def evaluate_claim(claim_data, versioned_client=None):
        return versioned_client.read_object("policies/policy.pdf")

    # Direct client
    client = VersionedClient(repository="acme-workspace", branch="main", mock=True)
    policy = client.read_object("policies/policy.pdf")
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
