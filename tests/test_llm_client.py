"""Model calls share one TLS context, and each still has a client of its own (#1179). Loopback servers only."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from harness import llm
from harness.config import ModelConfig

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    """No proxy or certificate setting of this machine, and no context an earlier test made."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    forget = getattr(getattr(llm, "_tls_context", None), "cache_clear", lambda: None)
    forget()
    yield
    forget()


@contextmanager
def _server(tls: ssl.SSLContext | None = None):
    """A model server that answers "hi" to every call: (its port, the request targets it got)."""
    targets: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            targets.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            chunk = json.dumps({"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]})
            body = f"data: {chunk}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *args: None  # a client that refuses the certificate hangs up
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], targets
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _ask(base_url: str, **kwargs) -> str:
    model = ModelConfig(name="m", base_url=base_url)
    return asyncio.run(llm.chat(model, [{"role": "user", "content": "hello"}], **kwargs)).content


@pytest.fixture
def certificate(tmp_path) -> tuple[ssl.SSLContext, str]:
    """(a server context with a certificate of its own for 127.0.0.1, the certificate's file)"""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "model server")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    return context, str(cert_file)


def test_two_model_calls_build_the_tls_context_once(monkeypatch):
    built, real = [], ssl.create_default_context

    def create(*args, **kwargs):
        built.append(kwargs)
        return real(*args, **kwargs)
    monkeypatch.setattr(ssl, "create_default_context", create)
    with _server() as (port, targets):
        assert _ask(f"http://127.0.0.1:{port}") == _ask(f"http://127.0.0.1:{port}") == "hi"
    assert len(targets) == 2 and len(built) == 1


def test_an_https_model_server_with_an_unknown_certificate_is_refused(certificate):
    with _server(certificate[0]) as (port, targets):
        with pytest.raises(llm.LLMError, match="CERTIFICATE_VERIFY_FAILED"):
            _ask(f"https://127.0.0.1:{port}")
    assert targets == []


def test_an_https_model_server_is_accepted_with_the_certificates_from_the_environment(certificate, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", certificate[1])  # as httpx reads it
    with _server(certificate[0]) as (port, targets):
        assert _ask(f"https://127.0.0.1:{port}") == "hi"
    assert targets == ["/v1/chat/completions"]


def test_the_environment_proxy_is_read_for_each_call(monkeypatch):
    with _server() as (port, targets):
        assert _ask(f"http://127.0.0.1:{port}") == "hi"
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{port}")
        assert _ask("http://model.invalid") == "hi"
    assert targets == ["/v1/chat/completions", "http://model.invalid/v1/chat/completions"]


def test_each_call_has_its_own_client_with_its_own_timeout(monkeypatch):
    clients, real = [], httpx.AsyncClient

    def client(**kwargs):
        clients.append(real(**kwargs))
        return clients[-1]
    monkeypatch.setattr(llm.httpx, "AsyncClient", client)
    with _server() as (port, _):
        _ask(f"http://127.0.0.1:{port}")
        _ask(f"http://127.0.0.1:{port}", timeout=7)
    assert [c.timeout for c in clients] == [httpx.Timeout(1800, connect=10), httpx.Timeout(7, connect=10)]
    assert clients[0] is not clients[1] and all(c.is_closed for c in clients)
