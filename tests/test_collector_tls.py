"""Real TLS handshakes over socket pairs: no DNS, external sockets or model calls."""

import socket
import ssl
import subprocess
import threading
from contextlib import contextmanager

import pytest
import truststore

from archdeck_agent.collector import CollectionError, PinnedHTTPS, SafeFetcher


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    directory = tmp_path_factory.mktemp("collector-tls")

    def openssl(*arguments):
        subprocess.run(
            ["openssl", *arguments],
            cwd=directory,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=15,
        )

    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "1",
        "-keyout",
        "ca.key",
        "-out",
        "ca.pem",
        "-subj",
        "/CN=ArchDeck temporary test CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
    )
    openssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "server.key",
        "-out",
        "server.csr",
        "-subj",
        "/CN=collector.example.org",
    )
    extensions = directory / "server.ext"
    extensions.write_text(
        "subjectAltName=DNS:collector.example.org\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
    )
    openssl(
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-days",
        "1",
        "-out",
        "server.pem",
        "-extfile",
        "server.ext",
    )
    return directory


@contextmanager
def offline_server(monkeypatch, certificates):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates / "server.pem", certificates / "server.key")
    client, peer = socket.socketpair()
    client.settimeout(3)
    peer.settimeout(3)
    connections = []

    def connect(address, timeout):
        connections.append(address)
        assert address == ("8.8.8.8", 443)
        assert timeout <= 12
        return client

    def serve():
        try:
            with context.wrap_socket(peer, server_side=True) as stream:
                stream.recv(1)
        except (ssl.SSLError, OSError):
            # Rejected client handshakes and peer closure are expected in negative cases.
            pass

    monkeypatch.setattr(socket, "create_connection", connect)
    server = threading.Thread(target=serve, daemon=True)
    server.start()
    try:
        yield connections
    finally:
        client.close()
        peer.close()
        server.join(timeout=5)
        assert not server.is_alive()


def test_os_trust_context_keeps_certificate_hostname_verification_and_ip_pinning(
    monkeypatch, certificates
):
    original_context = ssl.SSLContext
    connection = PinnedHTTPS("collector.example.org", "8.8.8.8", 3)
    assert isinstance(connection._context, truststore.SSLContext)
    assert connection._context.verify_mode == ssl.CERT_REQUIRED
    assert connection._context.check_hostname is True
    assert ssl.SSLContext is original_context
    connection._context.load_verify_locations(cafile=certificates / "ca.pem")
    with offline_server(monkeypatch, certificates) as connections:
        try:
            connection.connect()
            connection.sock.sendall(b"x")
        finally:
            connection.close()
    assert connections == [("8.8.8.8", 443)]


@pytest.mark.parametrize(
    "trusted,host", [(False, "collector.example.org"), (True, "wrong.example.org")]
)
def test_untrusted_certificate_or_wrong_hostname_is_rejected_without_fallback(
    monkeypatch, certificates, trusted, host
):
    import archdeck_agent.collector as collector

    verification_errors = []

    class TestConnection(PinnedHTTPS):
        def __init__(self, hostname, address, timeout):
            super().__init__(hostname, address, timeout)
            if trusted:
                self._context.load_verify_locations(cafile=certificates / "ca.pem")

        def connect(self):
            try:
                super().connect()
            except ssl.SSLCertVerificationError as error:
                verification_errors.append(error)
                raise

    monkeypatch.setattr(collector, "public_addresses", lambda hostname: ["8.8.8.8"])
    monkeypatch.setattr(collector, "PinnedHTTPS", TestConnection)
    with offline_server(monkeypatch, certificates) as connections:
        with pytest.raises(CollectionError, match="^source_unavailable$"):
            SafeFetcher().fetch(f"https://{host}/feed.rss", {host})
    assert connections == [("8.8.8.8", 443)]
    assert len(verification_errors) == 1
