"""Project exception types with clear, secret-free messages."""


class RegLensError(Exception):
    """Base class for all RegLens errors."""


class SourceConfigError(RegLensError):
    """data/sources.yaml is missing, malformed or invalid."""


class FetchError(RegLensError):
    """A source document could not be downloaded."""


class ParseError(RegLensError):
    """A source document could not be parsed."""


class StorageError(RegLensError):
    """A database read or write failed (constraint violation, locked or corrupt database)."""


class ConfigError(RegLensError):
    """A required setting is missing or invalid (the message never includes secret values)."""


class IndexNotReadyError(RegLensError):
    """The chunk file or vector index is missing (run: reglens index)."""


class GenerationError(RegLensError):
    """The language model call failed or returned unusable output."""


class QuotaExhaustedError(RegLensError):
    """The model provider's daily quota is used up: retrying before the reset cannot succeed."""
