class Unsupported(ValueError):
    """A requested plugin operation exceeds the available host capabilities."""


class MissingPort(NotImplementedError):
    """A Loader boundary the host did not grant, distinct from a plugin exception."""


class OfflineNetwork(PermissionError):
    """An isolated offline profile attempted a network operation."""


class StartupTransferLimit(Unsupported):
    """The generation's cumulative startup transfer window has expired."""


class IssuerUnavailable(PermissionError):
    """A host denial is not an upstream input-format ValueError."""

    def __init__(self):
        super().__init__("account intake requires a trusted host issuer")
