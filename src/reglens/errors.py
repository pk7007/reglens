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
