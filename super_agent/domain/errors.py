class UserError(ValueError):
    """Expected user/configuration error safe to surface to local API clients."""
    pass


class ProjectConflict(UserError):
    """A project changed or still has work in progress."""


class SettingsConflict(UserError):
    """A settings write was based on a stale revision or raced another writer."""


class ModelSettingsConflict(SettingsConflict):
    """The submitted model settings are based on an obsolete snapshot."""


class DatabaseUnavailable(RuntimeError):
    """Transient storage failure. A caller must not assume a write was rolled back."""
