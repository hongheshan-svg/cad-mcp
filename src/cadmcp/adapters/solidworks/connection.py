"""Classify lost COM connections without importing the Windows runtime."""

DISCONNECTED_HRESULTS = {
    0x80010108,  # RPC_E_DISCONNECTED
    0x800401FD,  # CO_E_OBJNOTCONNECTED
    0x80010007,  # RPC_E_SERVER_DIED
    0x80010012,  # RPC_E_SERVER_DIED_DNE
    0x800706BA,  # RPC_S_SERVER_UNAVAILABLE converted to an HRESULT
}


def disconnected_hresult(error: BaseException | None) -> int | None:
    """Read a COM connection failure from an exception or its explicit cause."""
    while error is not None:
        code = getattr(error, "hresult", None)
        if type(code) is int and (code & 0xFFFFFFFF) in DISCONNECTED_HRESULTS:
            return code
        error = error.__cause__
    return None


def busy_hresult(error: BaseException) -> int | None:
    """Only explicit server rejection/retry-later responses are busy signals."""
    code = getattr(error, "hresult", None)
    if type(code) is int and (code & 0xFFFFFFFF) in (0x80010001, 0x8001010A):
        return code
    return None
