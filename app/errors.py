"""Typed, classed exceptions for the Coordinator foundation.

Each failure class maps to a deliberate process exit path. Catch narrow types;
never swallow a bare ``Exception``.
"""

from __future__ import annotations

# POSIX EX_CONFIG. A configuration problem exits with this code so systemd and
# operators can distinguish it from a generic failure.
EXIT_CONFIG = 78
# Generic fatal startup failure (database, migration, bind).
EXIT_FATAL = 1


class CoordinatorError(Exception):
    """Base class for all Coordinator foundation errors."""


class ConfigError(CoordinatorError):
    """Configuration could not be loaded or validated. Exit code ``EXIT_CONFIG``."""


class DatabaseError(CoordinatorError):
    """The database could not be opened or failed an integrity check."""


class MigrationError(CoordinatorError):
    """A migration could not be verified or applied."""


class DomainError(CoordinatorError):
    """Base for task/state-core domain errors.

    Each carries a stable machine-readable ``code`` and a default HTTP ``status``
    so the API layer can render a consistent error body without a general
    error framework.
    """

    code: str = "domain_error"
    status: int = 400

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidRequest(DomainError):
    code = "invalid_request"
    status = 400


class NoTargets(DomainError):
    code = "no_targets"
    status = 400


class TaskNotFound(DomainError):
    code = "task_not_found"
    status = 404


class TargetNotFound(DomainError):
    code = "target_ref_not_found"
    status = 404


class IllegalTransition(DomainError):
    code = "illegal_transition"
    status = 409


class PersistenceConflict(DomainError):
    code = "persistence_conflict"
    status = 409


class DuplicateSubmission(DomainError):
    code = "duplicate_submission_conflict"
    status = 409


class AlreadyTerminal(DomainError):
    code = "already_terminal"
    status = 409


class RunnerUnavailable(DomainError):
    code = "runner_unavailable"
    status = 503


class ApprovalNotFound(DomainError):
    code = "approval_not_found"
    status = 404


class ApprovalNotPending(DomainError):
    """An approve/deny arrived for an approval that is no longer pending (already
    decided, expired, or cancelled). The first decision wins."""

    code = "approval_not_pending"
    status = 409


class SkillNotFound(DomainError):
    code = "skill_not_found"
    status = 404


class StagedManifestNotFound(DomainError):
    """A confirm arrived for a staging token that does not exist (never staged, or
    the staged manifest was already consumed / lost on a restart)."""

    code = "staged_manifest_not_found"
    status = 404


class InvalidManifest(DomainError):
    """A skill manifest could not be parsed/validated, or names a route not defined
    in ``[models.routes]``, an unknown action type, or a budget above its ceiling."""

    code = "invalid_manifest"
    status = 400


class SkillVersionConflict(DomainError):
    """A confirm would mutate an already-installed (skill, version) in place — the
    same version string with a different canonical manifest. Versions are immutable;
    publish a new version instead."""

    code = "skill_version_conflict"
    status = 409


class CredentialNotFound(DomainError):
    code = "credential_not_found"
    status = 404


class DuplicateCredential(DomainError):
    """A credential with this name already exists (names are unique, including a
    soft-deleted one; pick a new name)."""

    code = "duplicate_credential"
    status = 409


class CredentialsUnavailable(DomainError):
    """The Credential Broker is unreachable, so a credential operation cannot proceed
    (fail closed). Credential-less work is unaffected."""

    code = "credentials_unavailable"
    status = 503


class Unauthorized(DomainError):
    """No valid operator API token or Web UI session was presented (M9)."""

    code = "unauthorized"
    status = 401


class CsrfFailed(DomainError):
    """A cookie-authenticated mutation lacked a valid CSRF token (M9)."""

    code = "csrf_failed"
    status = 403


class LockdownActive(DomainError):
    """Operational lockdown is engaged, so new work is refused (M9). Queued tasks
    stay queued; existing read-only surfaces remain available."""

    code = "locked_down"
    status = 403


class OperatorAlreadyInitialized(DomainError):
    """``operator init`` was run but the single operator already exists (M9)."""

    code = "operator_already_initialized"
    status = 409


class WebhookSignatureInvalid(DomainError):
    """The iOS Shortcut webhook body failed HMAC signature verification (M10). The
    request is not authenticated by the shared ``webhook_hmac_key`` secret."""

    code = "webhook_signature_invalid"
    status = 401


class WebhookTimestampInvalid(DomainError):
    """The webhook timestamp is missing, malformed, or outside the ±window (M10)."""

    code = "webhook_timestamp_invalid"
    status = 400


class WebhookReplay(DomainError):
    """The webhook nonce was already used (replay). The nonce is one-use within the
    replay window; the first submission wins (M10)."""

    code = "webhook_replay"
    status = 409


class AuditVerificationError(CoordinatorError):
    """The audit chain failed verification."""
