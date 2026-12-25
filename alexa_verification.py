"""Check that a request to the Alexa webhook was really sent by Alexa.

Amazon requires self-hosted skill endpoints to do this before certification:
https://developer.amazon.com/en-US/docs/alexa/custom-skills/host-a-custom-skill-as-a-web-service.html

Each Alexa request carries:

* ``SignatureCertChainUrl``: where to download Amazon's signing certificate chain
* ``Signature-256`` (and the older SHA-1 ``Signature``): the request body signed
  with that certificate's private key

We check the URL points at Amazon's bucket, that the chain is valid today,
belongs to ``echo-api.amazon.com`` and leads to a trusted root, and that the
signature matches the raw request body.
"""

import base64
import binascii
import posixpath
import re
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

import certifi
import requests
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

ALEXA_CERT_HOST = "s3.amazonaws.com"
ALEXA_CERT_PATH_PREFIX = "/echo.api/"
ALEXA_CERT_SAN = "echo-api.amazon.com"

_CERT_FETCH_TIMEOUT_SECONDS = 3
_CERT_MAX_BYTES = 64 * 1024
# Amazon rotates signing certs; re-download a cached chain after a day
_CERT_CACHE_SECONDS = 24 * 60 * 60

_PEM_BLOCK = re.compile(
    rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL
)

_cache_lock = threading.Lock()
_cert_cache: Dict[str, Tuple[float, List[x509.Certificate]]] = {}
_trust_store: Optional[Store] = None


class AlexaVerificationError(Exception):
    """The request did not pass Alexa's signature checks."""


def validate_cert_chain_url(url: str) -> None:
    """Reject any certificate URL that isn't in Amazon's ``echo.api`` bucket.

    Amazon's rules: the scheme is https and the host s3.amazonaws.com (both
    case-insensitive), the port, if given, is 443, and the normalized path
    starts with ``/echo.api/`` (case-sensitive).
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise AlexaVerificationError(f"Malformed certificate URL: {url!r}") from exc

    if parts.scheme.lower() != "https":
        raise AlexaVerificationError("Certificate URL must use https")
    if (parts.hostname or "").lower() != ALEXA_CERT_HOST:
        raise AlexaVerificationError("Certificate URL host is not s3.amazonaws.com")
    if port not in (None, 443):
        raise AlexaVerificationError("Certificate URL port must be 443")
    if not posixpath.normpath(parts.path).startswith(ALEXA_CERT_PATH_PREFIX):
        raise AlexaVerificationError("Certificate URL path is not under /echo.api/")


def _parse_pem_chain(pem: bytes) -> List[x509.Certificate]:
    """Parse each certificate on its own, skipping any cryptography refuses.

    Amazon's bundle has included an old cross-signed root with a negative serial
    number, which newer cryptography releases will refuse to load. It's never
    needed to build the chain, so dropping it is safe.
    """
    certs = []
    for block in _PEM_BLOCK.findall(pem):
        try:
            certs.append(x509.load_pem_x509_certificate(block))
        except ValueError:
            continue
    return certs


def _get_trust_store() -> Store:
    global _trust_store
    if _trust_store is None:
        with open(certifi.where(), "rb") as handle:
            _trust_store = Store(_parse_pem_chain(handle.read()))
    return _trust_store


def _fetch_cert_chain(url: str) -> List[x509.Certificate]:
    now = time.monotonic()
    with _cache_lock:
        cached = _cert_cache.get(url)
        if cached and now - cached[0] < _CERT_CACHE_SECONDS:
            return cached[1]

    try:
        response = requests.get(
            url, timeout=_CERT_FETCH_TIMEOUT_SECONDS, allow_redirects=False
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise AlexaVerificationError(f"Could not download certificate chain: {exc}") from exc

    if len(response.content) > _CERT_MAX_BYTES:
        raise AlexaVerificationError("Certificate chain is too large")

    certs = _parse_pem_chain(response.content)
    if not certs:
        raise AlexaVerificationError("Certificate chain contains no certificates")

    with _cache_lock:
        _cert_cache[url] = (now, certs)
    return certs


def _verified_signing_cert(url: str) -> x509.Certificate:
    """Download (or reuse) the chain and check it is valid right now."""
    validate_cert_chain_url(url)
    leaf, *intermediates = _fetch_cert_chain(url)

    verifier = (
        PolicyBuilder()
        .store(_get_trust_store())
        .time(datetime.now(timezone.utc))
        .build_server_verifier(x509.DNSName(ALEXA_CERT_SAN))
    )
    try:
        # Checks the validity dates, the echo-api.amazon.com SAN and the chain
        verifier.verify(leaf, intermediates)
    except VerificationError as exc:
        raise AlexaVerificationError(f"Certificate chain failed validation: {exc}") from exc
    return leaf


def verify_request_signature(headers: Mapping[str, str], body: bytes) -> None:
    """Raise ``AlexaVerificationError`` unless Alexa signed ``body``.

    ``body`` must be the raw request bytes, exactly as received.
    """
    cert_url = headers.get("SignatureCertChainUrl")
    signature_256 = headers.get("Signature-256")
    signature_sha1 = headers.get("Signature")

    if not cert_url:
        raise AlexaVerificationError("Missing SignatureCertChainUrl header")
    if signature_256:
        encoded_signature, algorithm = signature_256, hashes.SHA256()
    elif signature_sha1:
        encoded_signature, algorithm = signature_sha1, hashes.SHA1()
    else:
        raise AlexaVerificationError("Missing Signature header")

    try:
        signature = base64.b64decode(encoded_signature, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AlexaVerificationError("Signature header is not valid base64") from exc

    public_key = _verified_signing_cert(cert_url).public_key()
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise AlexaVerificationError("Signing certificate does not have an RSA key")

    try:
        public_key.verify(signature, body, padding.PKCS1v15(), algorithm)
    except InvalidSignature as exc:
        raise AlexaVerificationError("Request signature does not match") from exc


def clear_cert_cache() -> None:
    """Forget downloaded certificate chains (used by tests)."""
    with _cache_lock:
        _cert_cache.clear()
