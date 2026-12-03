import ssl
import sys
import httpx


def create_os_ssl_context() -> ssl.SSLContext:
    """Create a strict TLS SSLContext enriched with Windows OS ROOT and CA stores.

    Open Data València and Geoportal València use Spanish institutional CAs
    (ACCV/FNMT) that are trusted by Windows SChannel but missing from Python's
    default bundle on Python 3.9.
    """
    ctx = ssl.create_default_context()
    if sys.platform == "win32":
        for store_name in ("ROOT", "CA"):
            try:
                for cert, encoding, _trust in ssl.enum_certificates(store_name):
                    if encoding == "x509_asn":
                        try:
                            ctx.load_verify_locations(cadata=cert)
                        except ssl.SSLError:
                            pass
            except Exception:
                pass
    return ctx


OS_SSL_CONTEXT = create_os_ssl_context()


def create_async_client(timeout: float = 15.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        verify=OS_SSL_CONTEXT,
        timeout=timeout,
        follow_redirects=True,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "es-ES,es;q=0.9,ca;q=0.8,en;q=0.7",
        },
    )


def create_sync_client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(
        verify=OS_SSL_CONTEXT,
        timeout=timeout,
        follow_redirects=True,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        },
    )
