"""Exceptions raised by the core. No message ever holds key material."""


class CoreError(Exception):
    """Base class. `reason` is a short machine-readable name of the failed rule."""

    def __init__(self, message="", reason=None):
        Exception.__init__(self, message)
        self.message = message
        self.reason = reason


class BadKey(CoreError):
    """An extended key or an address that cannot be used."""


class PrivateKeyRefused(BadKey):
    """The text is an extended private key. The text itself is never echoed."""

    def __init__(self, message=None, reason="private key"):
        if message is None:
            message = ("This is a private key. Enter the extended public key "
                       "(xpub) of your wallet instead.")
        BadKey.__init__(self, message, reason)


class ParseError(CoreError):
    """An answer or a binary structure does not parse."""


class TooLarge(CoreError):
    """A transaction or an answer is above its size cap."""


class ProofError(CoreError):
    """A Merkle proof does not prove what it claims."""


class HeaderError(CoreError):
    """A block header failed a check. `index` is its place in the checked list."""

    FLOOR_REASONS = ("absolute_floor", "relative_floor")

    def __init__(self, message="", reason=None, index=None):
        CoreError.__init__(self, message, reason)
        self.index = index

    @property
    def is_floor(self):
        return self.reason in self.FLOOR_REASONS


class ServiceError(CoreError):
    """An outside service did not give a usable answer.

    status is the HTTP status, or 0 for a connection failure or a timeout.
    retry_after is the number of seconds to wait, or None.
    """

    def __init__(self, status=0, retry_after=None, message=None):
        if message is None:
            message = "Service answered with status %s" % status if status else \
                "Service did not answer"
        CoreError.__init__(self, message, "status_%s" % status)
        self.status = status
        self.retry_after = retry_after
