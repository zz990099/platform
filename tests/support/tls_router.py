"""Ephemeral TLS identities and Router configuration for isolated ACL tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import zenoh

CONTAINER_CERT_DIR = "/etc/zenoh/certs"


@dataclass(frozen=True, slots=True)
class TlsMaterial:
    """One temporary CA, server identity, and client certificates by role."""

    root: Path
    ca_certificate: Path
    server_certificate: Path
    server_private_key: Path
    client_identities: dict[str, tuple[Path, Path]]

    def client_config(self, endpoint: str, role: str | None) -> zenoh.Config:
        """Build one client Session config, optionally presenting a role certificate."""
        tls: dict[str, object] = {
            "enable_mtls": True,
            "verify_name_on_connect": True,
            "root_ca_certificate": str(self.ca_certificate),
        }
        if role is not None:
            certificate, private_key = self.client_identities[role]
            tls["connect_private_key"] = str(private_key)
            tls["connect_certificate"] = str(certificate)
        config = {
            "mode": "client",
            "connect": {"endpoints": [endpoint]},
            "scouting": {
                "multicast": {"enabled": False},
                "gossip": {"enabled": False},
            },
            "queries_default_timeout": 1_900_000,
            "transport": {
                "link": {
                    "protocols": ["tls"],
                    "tls": tls,
                }
            },
        }
        return zenoh.Config.from_json5(json.dumps(config))


def _run_openssl(arguments: list[str], *, cwd: Path) -> None:
    """Run one OpenSSL command without emitting key material."""
    executable = shutil.which("openssl")
    if executable is None:
        raise RuntimeError("OpenSSL is required to generate ephemeral ACL test certificates")
    result = subprocess.run(
        [executable, *arguments],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"OpenSSL failed with status {result.returncode}: {result.stderr.strip()}"
        )


def _issue_certificate(
    root: Path,
    *,
    common_name: str,
    server: bool,
) -> tuple[Path, Path]:
    """Issue one short-lived certificate signed by the temporary CA."""
    private_key = root / f"{common_name}.key"
    request = root / f"{common_name}.csr"
    certificate = root / f"{common_name}.pem"
    extensions = root / f"{common_name}.ext"
    _run_openssl(
        [
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(private_key),
            "-out",
            str(request),
            "-subj",
            f"/CN={common_name}",
        ],
        cwd=root,
    )
    if server:
        extensions.write_text(
            "\n".join(
                (
                    "basicConstraints=CA:FALSE",
                    "keyUsage=digitalSignature,keyEncipherment",
                    "extendedKeyUsage=serverAuth",
                    "subjectAltName=DNS:localhost,IP:127.0.0.1",
                )
            )
            + "\n",
            encoding="utf-8",
        )
    else:
        extensions.write_text(
            "\n".join(
                (
                    "basicConstraints=CA:FALSE",
                    "keyUsage=digitalSignature,keyEncipherment",
                    "extendedKeyUsage=clientAuth",
                )
            )
            + "\n",
            encoding="utf-8",
        )
    _run_openssl(
        [
            "x509",
            "-req",
            "-in",
            str(request),
            "-CA",
            str(root / "ca.pem"),
            "-CAkey",
            str(root / "ca.key"),
            "-CAcreateserial",
            "-out",
            str(certificate),
            "-days",
            "2",
            "-sha256",
            "-extfile",
            str(extensions),
        ],
        cwd=root,
    )
    return certificate, private_key


def generate_tls_material(
    root: Path,
    *,
    client_roles: tuple[str, ...],
) -> TlsMaterial:
    """Generate a temporary CA and one certificate for each requested client role."""
    root.mkdir(parents=True, exist_ok=True)
    _run_openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(root / "ca.key"),
            "-out",
            str(root / "ca.pem"),
            "-days",
            "2",
            "-subj",
            "/CN=command-platform-test-ca",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        ],
        cwd=root,
    )
    server_certificate, server_private_key = _issue_certificate(
        root,
        common_name="server",
        server=True,
    )
    clients = {
        role: _issue_certificate(root, common_name=role, server=False) for role in client_roles
    }
    return TlsMaterial(
        root=root,
        ca_certificate=root / "ca.pem",
        server_certificate=server_certificate,
        server_private_key=server_private_key,
        client_identities=clients,
    )


def render_tls_router_config(
    *,
    listen_endpoint: str,
    ca_certificate: str,
    server_certificate: str,
    server_private_key: str,
    access_control: dict[str, object],
) -> str:
    """Render one mTLS Router config with default-deny access control."""
    config: dict[str, object] = {
        "mode": "router",
        "listen": {"endpoints": [listen_endpoint]},
        "scouting": {
            "multicast": {"enabled": False},
            "gossip": {"enabled": False},
        },
        "queries_default_timeout": 1_900_000,
        "transport": {
            "link": {
                "protocols": ["tls"],
                "tls": {
                    "enable_mtls": True,
                    "verify_name_on_connect": False,
                    "root_ca_certificate": ca_certificate,
                    "listen_private_key": server_private_key,
                    "listen_certificate": server_certificate,
                },
            }
        },
        "access_control": access_control,
    }
    return json.dumps(config, indent=2)
