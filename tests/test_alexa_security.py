"""Tests for the checks Amazon requires before the Alexa skill can be published.

* The webhook only accepts requests signed with Amazon's echo-api certificate.
* Account linking only sends tokens back to Amazon's redirect URLs.

Signature tests build a throwaway CA and signing certificate, and point the
verifier's trust store and certificate download at them.
"""

import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from cryptography.x509.verification import Store

import alexa_verification
from alexa_verification import AlexaVerificationError, validate_cert_chain_url

CERT_URL = "https://s3.amazonaws.com/echo.api/echo-api-cert-test.pem"
AMAZON_REDIRECT = "https://pitangui.amazon.com/api/skill/link/M2TESTVENDOR"
APP_REDIRECT = (
    "https://pitangui.amazon.com/spa/skill/account-linking-status.html"
    "?vendorId=M2TESTVENDOR"
)


# --- Test certificates -------------------------------------------------------


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _make_ca():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("Test Root CA"))
        .issuer_name(_name("Test Root CA"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=30))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _make_signing_cert(ca_key, ca_cert, *, san="echo-api.amazon.com", expired=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    if expired:
        not_before, not_after = now - timedelta(days=400), now - timedelta(days=1)
    else:
        not_before, not_after = now - timedelta(days=1), now + timedelta(days=365)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(san))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(san)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


@pytest.fixture(scope="module")
def test_ca():
    return _make_ca()


@pytest.fixture
def signing(test_ca, monkeypatch):
    """Serve a valid signing cert at CERT_URL and trust the test CA.

    Returns a helper whose ``use(cert)`` swaps in a different signing cert.
    """
    ca_key, ca_cert = test_ca
    key, cert = _make_signing_cert(ca_key, ca_cert)
    served = {"pem": cert.public_bytes(serialization.Encoding.PEM)}
    downloads = []

    def fake_get(url, **kwargs):
        downloads.append(url)
        return SimpleNamespace(content=served["pem"], raise_for_status=lambda: None)

    alexa_verification.clear_cert_cache()
    monkeypatch.setattr(alexa_verification, "_trust_store", Store([ca_cert]))
    monkeypatch.setattr(alexa_verification.requests, "get", fake_get)

    helper = SimpleNamespace(key=key, cert=cert, downloads=downloads)

    def use(new_key, new_cert):
        helper.key, helper.cert = new_key, new_cert
        served["pem"] = new_cert.public_bytes(serialization.Encoding.PEM)
        alexa_verification.clear_cert_cache()

    helper.use = use
    yield helper
    alexa_verification.clear_cert_cache()


@pytest.fixture
def verify_on(app):
    app.config["ALEXA_VERIFY_SIGNATURE"] = True
    yield
    app.config["ALEXA_VERIFY_SIGNATURE"] = False


def _launch_body():
    payload = {
        "version": "1.0",
        "session": {"application": {"applicationId": "amzn1.ask.skill.test"}},
        "request": {
            "type": "LaunchRequest",
            "requestId": "EdwRequestId.test",
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
    }
    return json.dumps(payload).encode()


def _sign(key, body, algorithm=None):
    signature = key.sign(body, padding.PKCS1v15(), algorithm or hashes.SHA256())
    return base64.b64encode(signature).decode()


def _post(client, body, headers):
    return client.post(
        "/api/alexa/webhook",
        data=body,
        headers=headers,
        content_type="application/json",
    )


# --- Certificate URL rules ---------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://s3.amazonaws.com/echo.api/echo-api-cert.pem",
        "https://s3.amazonaws.com:443/echo.api/echo-api-cert.pem",
        "HTTPS://s3.amazonaws.com/echo.api/echo-api-cert.pem",
        "https://S3.AMAZONAWS.COM/echo.api/echo-api-cert.pem",
        "https://s3.amazonaws.com/echo.api/../echo.api/echo-api-cert.pem",
    ],
)
def test_cert_url_accepts_amazon_bucket(url):
    validate_cert_chain_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://s3.amazonaws.com/echo.api/echo-api-cert.pem",
        "https://notamazon.com/echo.api/echo-api-cert.pem",
        "https://s3.amazonaws.com.evil.com/echo.api/echo-api-cert.pem",
        "https://s3.amazonaws.com/EcHo.aPi/echo-api-cert.pem",
        "https://s3.amazonaws.com/invalid.path/echo-api-cert.pem",
        "https://s3.amazonaws.com/echo.api/../invalid.path/echo-api-cert.pem",
        "https://s3.amazonaws.com:563/echo.api/echo-api-cert.pem",
    ],
)
def test_cert_url_rejects_anything_else(url):
    with pytest.raises(AlexaVerificationError):
        validate_cert_chain_url(url)


# --- Webhook signature checks ------------------------------------------------


@pytest.mark.usefixtures("verify_on")
class TestWebhookSignature:
    def test_correctly_signed_request_is_accepted(self, client, signing):
        body = _launch_body()
        response = _post(
            client,
            body,
            {"SignatureCertChainUrl": CERT_URL, "Signature-256": _sign(signing.key, body)},
        )
        assert response.status_code == 200
        assert "Welcome" in response.get_json()["response"]["outputSpeech"]["text"]

    def test_older_sha1_signature_header_is_accepted(self, client, signing):
        body = _launch_body()
        response = _post(
            client,
            body,
            {
                "SignatureCertChainUrl": CERT_URL,
                "Signature": _sign(signing.key, body, hashes.SHA1()),
            },
        )
        assert response.status_code == 200

    def test_cert_chain_is_downloaded_once_and_cached(self, client, signing):
        for _ in range(2):
            body = _launch_body()
            _post(
                client,
                body,
                {"SignatureCertChainUrl": CERT_URL, "Signature-256": _sign(signing.key, body)},
            )
        assert signing.downloads == [CERT_URL]

    def test_unsigned_request_is_rejected(self, client, signing):
        response = _post(client, _launch_body(), {})
        assert response.status_code == 400

    def test_missing_signature_is_rejected(self, client, signing):
        response = _post(client, _launch_body(), {"SignatureCertChainUrl": CERT_URL})
        assert response.status_code == 400

    def test_tampered_body_is_rejected(self, client, signing):
        body = _launch_body()
        signature = _sign(signing.key, body)
        tampered = body.replace(b"LaunchRequest", b"IntentRequest")
        response = _post(
            client,
            tampered,
            {"SignatureCertChainUrl": CERT_URL, "Signature-256": signature},
        )
        assert response.status_code == 400

    def test_garbage_signature_is_rejected(self, client, signing):
        response = _post(
            client,
            _launch_body(),
            {"SignatureCertChainUrl": CERT_URL, "Signature-256": "not base64!!"},
        )
        assert response.status_code == 400

    def test_signature_from_another_key_is_rejected(self, client, signing):
        body = _launch_body()
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        response = _post(
            client,
            body,
            {"SignatureCertChainUrl": CERT_URL, "Signature-256": _sign(other_key, body)},
        )
        assert response.status_code == 400

    def test_cert_url_outside_amazon_bucket_is_rejected(self, client, signing):
        body = _launch_body()
        response = _post(
            client,
            body,
            {
                "SignatureCertChainUrl": "https://evil.example/echo.api/cert.pem",
                "Signature-256": _sign(signing.key, body),
            },
        )
        assert response.status_code == 400
        assert signing.downloads == []

    def test_expired_cert_is_rejected(self, client, signing, test_ca):
        signing.use(*_make_signing_cert(*test_ca, expired=True))
        body = _launch_body()
        response = _post(
            client,
            body,
            {"SignatureCertChainUrl": CERT_URL, "Signature-256": _sign(signing.key, body)},
        )
        assert response.status_code == 400

    def test_cert_for_another_domain_is_rejected(self, client, signing, test_ca):
        signing.use(*_make_signing_cert(*test_ca, san="evil.example"))
        body = _launch_body()
        response = _post(
            client,
            body,
            {"SignatureCertChainUrl": CERT_URL, "Signature-256": _sign(signing.key, body)},
        )
        assert response.status_code == 400

    def test_cert_from_untrusted_ca_is_rejected(self, client, signing):
        signing.use(*_make_signing_cert(*_make_ca()))
        body = _launch_body()
        response = _post(
            client,
            body,
            {"SignatureCertChainUrl": CERT_URL, "Signature-256": _sign(signing.key, body)},
        )
        assert response.status_code == 400


def test_request_without_timestamp_is_rejected(client):
    body = json.loads(_launch_body())
    del body["request"]["timestamp"]
    response = client.post("/api/alexa/webhook", json=body)
    assert response.status_code == 400


def test_stale_timestamp_is_rejected(client):
    body = json.loads(_launch_body())
    old = datetime.now(timezone.utc) - timedelta(minutes=5)
    body["request"]["timestamp"] = old.isoformat().replace("+00:00", "Z")
    response = client.post("/api/alexa/webhook", json=body)
    assert response.status_code == 400


# --- Account linking redirect checks -----------------------------------------


def _authorize_url(redirect_uri=AMAZON_REDIRECT, client_id="autocart-alexa", state="xyz"):
    query = urlencode(
        {"redirect_uri": redirect_uri, "client_id": client_id, "state": state}
    )
    return f"/alexa/authorize?{query}"


class TestAccountLinking:
    @pytest.mark.parametrize(
        "redirect_uri",
        [
            "https://evil.example/steal",
            "https://pitangui.amazon.com.evil.example/api/skill/link/M2TESTVENDOR",
            "http://pitangui.amazon.com/api/skill/link/M2TESTVENDOR",
            "https://pitangui.amazon.com/somewhere/else",
            "https://pitangui.amazon.com/api/skill/link/M2TESTVENDOR/../../x",
            "https://pitangui.amazon.com:8443/api/skill/link/M2TESTVENDOR",
            "https://user@pitangui.amazon.com/api/skill/link/M2TESTVENDOR",
            # Right shape, but another developer's vendor ID
            "https://pitangui.amazon.com/api/skill/link/M2SOMEONEELSE",
            APP_REDIRECT.replace("M2TESTVENDOR", "M2SOMEONEELSE"),
            # Alexa-app shape with anything extra in the query
            APP_REDIRECT + "&next=https://evil.example",
            APP_REDIRECT + "&vendorId=M2SOMEONEELSE",
            "https://pitangui.amazon.com/spa/skill/account-linking-status.html",
            "https://pitangui.amazon.com/api/skill/link/M2TESTVENDOR?x=1",
            "",
        ],
    )
    def test_non_amazon_redirect_is_refused_and_gets_no_token(
        self, authenticated_client, sample_user, redirect_uri
    ):
        response = authenticated_client.get(_authorize_url(redirect_uri=redirect_uri))

        assert response.status_code == 400
        assert "access_token" not in response.headers.get("Location", "")
        assert sample_user.alexa_access_token is None

    def test_wrong_client_id_is_refused(self, authenticated_client):
        response = authenticated_client.get(_authorize_url(client_id="someone-else"))
        assert response.status_code == 400

    @pytest.mark.parametrize(
        "redirect_uri",
        [
            "https://pitangui.amazon.com/api/skill/link/M2TESTVENDOR",
            "https://layla.amazon.com/api/skill/link/M2TESTVENDOR",
            "https://alexa.amazon.co.jp/api/skill/link/M2TESTVENDOR",
            # What the Alexa app actually sends when linking
            APP_REDIRECT,
            APP_REDIRECT.replace("pitangui", "layla"),
        ],
    )
    def test_logged_in_user_is_sent_back_to_amazon_with_token(
        self, authenticated_client, sample_user, redirect_uri
    ):
        response = authenticated_client.get(
            _authorize_url(redirect_uri=redirect_uri, state="a&b=c")
        )

        assert response.status_code == 302
        sent_to, _, fragment = response.headers["Location"].partition("#")
        assert sent_to == redirect_uri
        fragment = parse_qs(fragment)
        assert fragment["access_token"] == [sample_user.alexa_access_token]
        assert fragment["token_type"] == ["Bearer"]
        # state containing & and = comes back intact, not split into new params
        assert fragment["state"] == ["a&b=c"]

    def test_login_form_post_links_account(self, client, sample_user):
        assert client.get(_authorize_url()).status_code == 200

        response = client.post(
            _authorize_url(),
            data={"username": "testuser", "password": "password123"},
        )

        assert response.status_code == 302
        assert response.headers["Location"].startswith(AMAZON_REDIRECT + "#")
        assert "access_token=" in response.headers["Location"]

    def test_login_post_without_checked_get_gets_no_token(self, client, sample_user):
        """A POST can't supply its own redirect_uri; only one checked on GET counts."""
        response = client.post(
            "/alexa/authorize?redirect_uri=https://evil.example/steal"
            "&client_id=autocart-alexa&state=x",
            data={"username": "testuser", "password": "password123"},
        )

        assert response.status_code == 302
        assert "evil.example" not in response.headers["Location"]
        assert "access_token" not in response.headers["Location"]


# --- Privacy policy ----------------------------------------------------------


def test_privacy_page_is_public(client):
    response = client.get("/privacy")
    assert response.status_code == 200
    assert b"Privacy policy" in response.data
    assert b"Anthropic" in response.data
