"""
Gestor automático de red local y certificados HTTPS (TLS) para Pistola Scanner.
Genera una CA local y un certificado para la IP Wi-Fi actual automáticamente,
necesario para que los navegadores móviles permitan acceso a la cámara (getUserMedia).
"""

from __future__ import annotations

import datetime
import ipaddress
import socket
from pathlib import Path
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def get_local_ips() -> list[str]:
    """Obtiene las IPs locales IPv4 de la PC, priorizando la interfaz principal Wi-Fi/LAN."""
    ips: list[str] = []

    # 1. Detectar la interfaz de salida predeterminada (no envía tráfico real)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            primary_ip = s.getsockname()[0]
            if primary_ip and not primary_ip.startswith("127."):
                ips.append(primary_ip)
    except Exception:
        pass

    # 2. Agregar otras interfaces locales válidas
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if (
                ip
                and not ip.startswith("127.")
                and not ip.startswith("169.254.")
                and ip not in ips
            ):
                ips.append(ip)
    except Exception:
        pass

    if not ips:
        ips.append("127.0.0.1")

    return ips


def _ensure_ca(certs_dir: Path) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
    ca_key_path = certs_dir / "ca.key"
    ca_crt_path = certs_dir / "ca.crt"

    if ca_key_path.exists() and ca_crt_path.exists():
        ca_key = serialization.load_pem_private_key(
            ca_key_path.read_bytes(), password=None
        )
        ca_cert = x509.load_pem_x509_certificate(ca_crt_path.read_bytes())
        return ca_key, ca_cert  # type: ignore[return-value]

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Pistola Scanner Local"),
            x509.NameAttribute(NameOID.COMMON_NAME, "Pistola Scanner Local Root CA"),
        ]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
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
        .sign(ca_key, hashes.SHA256())
    )

    ca_key_path.write_bytes(
        ca_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    ca_crt_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    return ca_key, ca_cert


def ensure_tls_certificates(certs_dir: Path) -> tuple[Path, Path, Path, list[str]]:
    """
    Asegura que existan certificados TLS válidos para las IPs locales actuales.
    Retorna (server_crt_path, server_key_path, ca_crt_path, local_ips).
    """
    certs_dir.mkdir(parents=True, exist_ok=True)
    local_ips = get_local_ips()
    ca_key, ca_cert = _ensure_ca(certs_dir)

    server_key_path = certs_dir / "server.key"
    server_crt_path = certs_dir / "server.crt"
    ca_crt_path = certs_dir / "ca.crt"

    needs_regen = True
    if server_key_path.exists() and server_crt_path.exists():
        try:
            cert = x509.load_pem_x509_certificate(server_crt_path.read_bytes())
            san_ext = cert.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            )
            cert_ips = {
                str(ip) for ip in san_ext.value.get_values_for_type(x509.IPAddress)
            }
            now = datetime.datetime.now(datetime.timezone.utc)
            if all(ip in cert_ips for ip in local_ips) and cert.not_valid_after_utc > (
                now + datetime.timedelta(days=7)
            ):
                needs_regen = False
        except Exception:
            needs_regen = True

    if needs_regen:
        server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        primary_ip = local_ips[0]
        subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Pistola Scanner Local"),
                x509.NameAttribute(NameOID.COMMON_NAME, primary_ip),
            ]
        )

        san_entries: list[x509.GeneralName] = [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]
        for ip_str in local_ips:
            try:
                ip_obj = ipaddress.ip_address(ip_str)
                if x509.IPAddress(ip_obj) not in san_entries:
                    san_entries.append(x509.IPAddress(ip_obj))
            except ValueError:
                pass

        now = datetime.datetime.now(datetime.timezone.utc)
        # Apple iOS requiere certificados TLS <= 825 días de validez
        server_cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_cert.subject)
            .public_key(server_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=800))
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )

        server_key_path.write_bytes(
            server_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        server_crt_path.write_bytes(
            server_cert.public_bytes(serialization.Encoding.PEM)
        )

    return server_crt_path, server_key_path, ca_crt_path, local_ips
