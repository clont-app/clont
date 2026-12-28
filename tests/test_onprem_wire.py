"""the one https call of the proxmox and pbs readers: a redirect never gets the token, an
answer that isn't json is one failed read and not a crashed pass, and pve's own ca is
trusted when it is named, an old one too"""

from __future__ import annotations

import http.client
import json
import shutil
import ssl
import subprocess
import threading
import urllib.error
import urllib.request
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from clont.core.errors import ConfigError
from clont.finops.onprem.config import BackupConfig, InventoryConfig
from clont.providers.onprem.pbs import PbsError, PbsReader
from clont.providers.onprem.pdm import PdmRemote
from clont.providers.onprem.proxmox import ProxmoxError
from clont.providers.onprem.vsphere import VsphereInventory
from clont.providers.onprem.wire import beyond_reading, fetch_json
from tests.test_proxmox_backups import SECRET as PBS_SECRET
from tests.test_proxmox_backups import FakePbs, pbs_api
from tests.test_proxmox_inventory import FakeApi, ProxmoxInventory, read

pdm = partial(PdmRemote, remote="lab-pve")
TOKEN = {"Authorization": "PVEAPIToken=clont@pve!ro=not-a-real-one"}


class _Server(HTTPServer):
    def __init__(self, answer, tls=None):
        self.seen = []
        self.answer = answer
        super().__init__(("127.0.0.1", 0), _Handler)
        self.scheme = "https" if tls else "http"
        if tls:
            self.socket = tls.wrap_socket(self.socket, server_side=True)
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def url(self):
        return f"{self.scheme}://127.0.0.1:{self.server_address[1]}/api2/json/nodes"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append(dict(self.headers))
        code, headers, body = self.server.answer
        self.send_response(code)
        for key, value in ({"Content-Length": str(len(body))} | headers).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def serve():
    running = []

    def start(code=200, headers=None, body=b"", tls=None):
        running.append(_Server((code, headers or {}, body), tls))
        return running[-1]

    yield start
    for server in running:
        server.shutdown()
        server.server_close()


def fetch(url):
    request = urllib.request.Request(url, headers=TOKEN)
    return fetch_json(request, timeout=5, context=ssl.create_default_context())


def test_an_answer_comes_back_as_json(serve):
    server = serve(body=json.dumps({"data": [1]}).encode())
    assert fetch(server.url) == {"data": [1]}
    assert server.seen[0]["Authorization"] == TOKEN["Authorization"]
    assert fetch(serve().url) is None


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed_with_the_token(serve, code):
    other = serve(body=b'{"data": []}')
    with pytest.raises(urllib.error.HTTPError, match="redirect to http://127.0.0.1") as caught:
        fetch(serve(code, {"Location": other.url}).url)
    assert caught.value.code == code
    assert other.seen == []


def test_a_body_cut_short_is_an_http_exception(serve):
    with pytest.raises(http.client.HTTPException):
        fetch(serve(headers={"Content-Length": "500"}, body=b'{"data": [').url)


# --- pve's own ca ----------------------------------------------------------------------


def _old_ca(where):
    """a ca and a node certificate the way pve made them before pve-cluster 9.1.2: no key
    usage on the ca, which python 3.13 and up refuse"""

    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=where, check=True, capture_output=True)

    names = "[v3]\nbasicConstraints=CA:FALSE\nsubjectAltName=IP:127.0.0.1,DNS:pve-1\n"
    (where / "leaf.cnf").write_text(names)
    openssl("req", "-batch", "-new", "-x509", "-nodes", "-days", "30", "-newkey", "rsa:2048",
            "-keyout", "ca.key", "-out", "ca.pem", "-subj", "/CN=Proxmox Virtual Environment")
    openssl("req", "-batch", "-new", "-nodes", "-newkey", "rsa:2048",
            "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=pve-1.lab")
    openssl("x509", "-req", "-in", "leaf.csr", "-days", "30", "-out", "leaf.pem",
            "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-extfile", "leaf.cnf", "-extensions", "v3")
    return where


@pytest.fixture(scope="module")
def old_pve(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("no openssl to make certificates with")
    return _old_ca(tmp_path_factory.mktemp("pve")), _old_ca(tmp_path_factory.mktemp("other"))


def _contexts(ca_bundle=None):
    return [
        ProxmoxInventory("pve-1", "clont@pve!ro", "x", ca_bundle=ca_bundle)._ssl_context(),
        PbsReader("pbs.lab", "clont@pbs!ro", "x", ca_bundle=ca_bundle)._ssl_context(),
    ]


def test_an_old_pve_ca_is_trusted_once_named(serve, old_pve):
    ours, other = old_pve
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ours / "leaf.pem", ours / "leaf.key")
    server = serve(body=b'{"data": [1]}', tls=tls)
    request = urllib.request.Request(server.url, headers=TOKEN)
    for context in _contexts(str(ours / "ca.pem")):
        assert fetch_json(request, timeout=5, context=context) == {"data": [1]}

    # still the ca, the name and nothing else
    elsewhere = urllib.request.Request(server.url.replace("127.0.0.1", "localhost"))
    for context in _contexts(str(ours / "ca.pem")):
        with pytest.raises(urllib.error.URLError, match="CERTIFICATE_VERIFY_FAILED"):
            fetch_json(elsewhere, timeout=5, context=context)
    for context in [*_contexts(str(other / "ca.pem")), *_contexts()]:
        with pytest.raises(urllib.error.URLError, match="CERTIFICATE_VERIFY_FAILED"):
            fetch_json(request, timeout=5, context=context)


def _refused(reader, server, host="127.0.0.1", ca_bundle=None):
    port = server.server_address[1]
    with pytest.raises(ConfigError) as caught, reader(
        host, "clont@pve!ro", "s3cr3t", port=port, ca_bundle=ca_bundle
    ) as session:
        session._call("GET", "/version")
    assert "s3cr3t" not in str(caught.value)
    return str(caught.value)


@pytest.mark.parametrize(
    ("reader", "kept"),
    [
        (ProxmoxInventory, "/etc/pve/pve-root-ca.pem"),
        (PbsReader, "/etc/proxmox-backup/proxy.pem"),
        (pdm, "/etc/proxmox-datacenter-manager/auth/api.pem"),
        (VsphereInventory, "root ca certificates"),
    ],
)
def test_a_refused_certificate_says_what_to_do(serve, old_pve, tmp_path, reader, kept):
    if reader is VsphereInventory:
        pytest.importorskip("pyVmomi")
    ours, other = old_pve
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ours / "leaf.pem", ours / "leaf.key")
    server = serve(body=b"{}", tls=tls)

    said = _refused(reader, server)
    assert "certificate verify failed: unable to get local issuer certificate" in said
    assert kept in said and "ca_bundle" in said

    said = _refused(reader, server, ca_bundle=str(other / "ca.pem"))
    assert f"{other / 'ca.pem'} didn't sign it" in said and kept in said

    # the ca is right here, a copy of it won't help
    said = _refused(reader, server, host="localhost", ca_bundle=str(ours / "ca.pem"))
    assert "Hostname mismatch" in said and "use a name or an ip the certificate has" in said
    assert kept not in said

    missing = str(tmp_path / "gone.pem")
    assert _refused(reader, server, ca_bundle=missing) == f"ca_bundle {missing}: no such file"
    assert "is not a pem certificate" in _refused(reader, server, ca_bundle=str(ours / "leaf.cnf"))
    # docker makes a directory of a mount whose file isn't there
    assert _refused(reader, server, ca_bundle=str(other)) == f"ca_bundle {other}: Is a directory"
    # none of them got as far as sending the token
    assert server.seen == []


def test_with_no_ca_named_the_checks_are_pythons_own():
    for context in _contexts():
        assert context.verify_flags == ssl.create_default_context().verify_flags


# --- only reads ------------------------------------------------------------------------


@pytest.mark.parametrize("reader", [ProxmoxInventory, PbsReader, pdm])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/nodes/pve-1/qemu/100"),
        ("PUT", "/nodes/pve-1/qemu/100/config"),
        ("POST", "/nodes/pve-1/qemu/100/status/stop"),
        ("POST", "/access/ticket/"),
        ("PUT", "/access/ticket"),
        ("get", "/version"),
    ],
)
def test_anything_but_a_read_never_leaves(monkeypatch, reader, method, path):
    sent = []
    session = reader("127.0.0.1", "clont@pve!ro", "x")
    monkeypatch.setattr(session, "_fetch", sent.append)
    with pytest.raises((ProxmoxError, PbsError), match="only reads"):
        session._call(method, path)
    assert sent == []


@pytest.mark.parametrize(
    ("answer", "held"),
    [
        ({"/": {"VM.Audit": 1, "VM.GuestAgent.Audit": 1, "Sys.Audit": 0}}, []),
        ({"/": {"VM.Audit": 1}, "/vms/100": {"VM.PowerMgmt": 1}}, ["VM.PowerMgmt"]),
        # the value is whether it propagates, the key alone is the privilege
        ({"/": {"VM.Allocate": 0, "Sys.Modify": 1}}, ["Sys.Modify", "VM.Allocate"]),
        ({}, []),
        ({"/": None}, []),
        (None, None),
        ([], None),
    ],
)
def test_what_a_login_holds_beyond_reading(answer, held):
    assert beyond_reading(answer) == held


# --- in the readers --------------------------------------------------------------------

BROKEN = [ValueError("Expecting value: line 1 column 1"), http.client.IncompleteRead(b"{")]


@pytest.mark.parametrize("bad", BROKEN, ids=["html", "cut short"])
def test_one_broken_answer_is_not_the_whole_proxmox_pass(monkeypatch, bad):
    fake = FakeApi()

    def answer(session, request):
        if request.full_url.endswith("/nodes/pve-1/storage"):
            raise bad
        return fake(session, request)

    monkeypatch.setattr(ProxmoxInventory, "_fetch", answer)
    site, _ = read()
    uids = {ds.uid for ds in site.datastores}
    assert "storage/pve-2/local-lvm" in uids and "storage/pve-1/local-lvm" not in uids


@pytest.mark.parametrize("bad", BROKEN, ids=["html", "cut short"])
def test_one_broken_answer_is_one_blind_datastore(bad):
    fake = FakePbs(pbs_api())

    def answer(request):
        if request.full_url.endswith("/offsite/status"):
            raise bad
        return fake(request)

    pbs = PbsReader("pbs.lab", "clont@pbs!ro", PBS_SECRET, verify_ssl=False)
    pbs._fetch = answer
    with pbs:
        site = pbs.read()
    assert [s.name for s in site.stores] == ["main"] and site.blind == ("offsite",)


@pytest.mark.parametrize("reader", [ProxmoxInventory, PbsReader])
@pytest.mark.parametrize("tail", ["\n", "\u201d"])
def test_a_token_no_header_can_carry_is_refused_and_never_quoted(reader, tail):
    # http.client's own error prints the header it can't send
    with pytest.raises(ConfigError) as caught, reader(
        "127.0.0.1", "clont@pve!ro", f"s3cr3t{tail}", port=9, verify_ssl=False
    ) as session:
        session._call("GET", "/version")
    assert "s3cr3t" not in str(caught.value)
    assert "token" in str(caught.value)


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_a_line_break_after_a_stored_secret_is_not_part_of_it(ending, monkeypatch):
    # `echo secret | base64` in a kubernetes secret, a file read into a variable
    monkeypatch.setenv("LAB_TOKEN", f" s3cr3t {ending}")
    inventory = InventoryConfig(
        kind="proxmox", endpoint="pve", username="clont@pve!ro", password_env="LAB_TOKEN"
    )
    backup = BackupConfig(endpoint="pbs", username="clont@pbs!ro", password=f"s3cr3t{ending}")
    assert (inventory.secret(), backup.secret()) == (" s3cr3t ", "s3cr3t")


def test_an_answer_that_is_no_text_is_not_quoted():
    server = _Server((200, {}, b"\x80 a page of somebody else"))
    reader = PbsReader("127.0.0.1", "clont@pbs!ro", PBS_SECRET, verify_ssl=False)
    reader._fetch = lambda request: fetch_json(
        urllib.request.Request(server.url), timeout=5, context=None
    )
    with pytest.raises(PbsError) as caught:
        reader._call("GET", "/version")
    assert "no json came back" in str(caught.value)
    assert "somebody else" not in str(caught.value)
