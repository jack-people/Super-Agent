class UserError(ValueError):
    """Expected user/configuration error safe to surface to local API clients."""
    pass


class ModelSettingsConflict(UserError):
    """The submitted model settings are based on an obsolete snapshot."""
