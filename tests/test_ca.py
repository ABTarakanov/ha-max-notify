"""CA pinning checks (need aiohttp + cryptography, present in HA's environment)."""

import datetime

import pytest

pytest.importorskip("aiohttp")
x509 = pytest.importorskip("cryptography.x509")

from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

from max_notify import api  # noqa: E402


def _cert(cn, key, issuer_cn=None, issuer_key=None):
    now = datetime.datetime.now(datetime.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_cn or cn)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(issuer_key or key, hashes.SHA256())
    )


def _pem(c):
    return c.public_bytes(serialization.Encoding.PEM)


def test_pinned_root_and_signed_sub(monkeypatch):
    rk, sk, ek = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(3))
    root = _cert("Russian Trusted Root CA", rk)
    sub = _cert("Russian Trusted Sub CA", sk, "Russian Trusted Root CA", rk)
    evil = _cert("Russian Trusted Root CA", ek)
    monkeypatch.setattr(api, "RU_ROOT_SHA256", api._sha256_der(root))

    out = api.validate_ru_bundle(_pem(root) + _pem(sub))
    assert out.startswith(_pem(root))

    with pytest.raises(api.CaBundleError):  # forged root with the same name
        api.validate_ru_bundle(_pem(evil))
    with pytest.raises(api.CaBundleError):  # extra cert not signed by the root
        api.validate_ru_bundle(_pem(root) + _pem(evil))
