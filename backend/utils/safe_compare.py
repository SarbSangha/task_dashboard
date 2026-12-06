"""Round 9 (BUG-B3-03): hmac.compare_digest on str raises TypeError for any
non-ASCII character, so a crafted 'x.é' ticket / signature / code turned every
check that compared text into an unauthenticated 500. Compare bytes instead."""
import hmac


def equal_secret(a, b) -> bool:
    """Constant-time equality for two secrets given as str or bytes; never raises."""
    if a is None or b is None:
        return False
    if isinstance(a, str):
        a = a.encode("utf-8", "surrogateescape")
    if isinstance(b, str):
        b = b.encode("utf-8", "surrogateescape")
    return hmac.compare_digest(a, b)
