"""Network settings for the Python Colab CLI process."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import socket
import sys
import time


def chain_sitecustomize():
    directory = Path(__file__).resolve().parent
    paths = [p for p in sys.path if Path(p).resolve() != directory]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", paths)
    if spec and spec.loader:
        # Execute with the original module's metadata and relative imports.
        module = sys.modules[__name__]
        other = importlib.util.module_from_spec(spec)
        sys.modules[__name__] = other
        try:
            spec.loader.exec_module(other)
        finally:
            sys.modules[__name__] = module


def address_order(results, mode):
    if mode == "prefer4":
        return sorted(results, key=lambda entry: entry[0] != socket.AF_INET)
    family = {"4": socket.AF_INET, "6": socket.AF_INET6}.get(mode)
    if family is None:
        return results
    selected = [entry for entry in results if entry[0] == family]
    if not selected:
        raise socket.gaierror(socket.EAI_NONAME, "No address in the requested family")
    return selected


def install_resolution(mode):
    resolve = socket.getaddrinfo
    tries = max(1, int(os.environ.get("CGPU_NET_TRIES", 3)))
    backoff = float(os.environ.get("CGPU_NET_BACKOFF", 2))

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if family == socket.AF_UNSPEC:
            family = {"4": socket.AF_INET, "6": socket.AF_INET6}.get(mode, family)
        # A lookup retry is safe even for a CLI command that mutates the VM.
        for attempt in range(tries):
            try:
                return address_order(resolve(host, port, family, type, proto, flags), mode)
            except socket.gaierror as error:
                if error.errno != socket.EAI_AGAIN or attempt + 1 == tries:
                    raise
                time.sleep(backoff * 2 ** attempt)

    socket.getaddrinfo = getaddrinfo


def install_http_fallback(dial_timeout):
    try:
        from urllib3.util import connection
        from urllib3.util.timeout import Timeout
    except ImportError:
        return
    connect = connection.create_connection

    def create_connection(address, timeout=Timeout.DEFAULT_TIMEOUT, *args, **kwargs):
        original = Timeout.resolve_default_timeout(timeout)
        # Give each address a TCP dial budget, including when Requests supplied
        # no timeout. A black hole on the preferred family can otherwise use
        # up the entire parent watchdog before urllib3 tries the fallback.
        limit = dial_timeout if original is None else min(dial_timeout, original)
        sock = connect(address, limit, *args, **kwargs)
        sock.settimeout(original)
        return sock

    connection.create_connection = create_connection


def install_websocket_fallback(dial_timeout):
    try:
        from websocket import _http
    except ImportError:
        return
    open_socket = _http._open_socket

    def connect(addresses, options, timeout):
        # websocket-client's loop only advances on a subset of socket errors.
        # Bound each TCP dial, then restore the caller's timeout for the websocket.
        last_error = OSError("getaddrinfo returned no addresses")
        for address in addresses:
            try:
                limit = dial_timeout if timeout is None else min(dial_timeout, timeout)
                sock = open_socket([address], options, limit)
            except OSError as error:
                last_error = error
                continue
            sock.settimeout(timeout)
            return sock
        raise last_error

    _http._open_socket = connect


def extend_attachment_setup(timeout):
    try:
        from colab_cli.runtime import ColabRuntime
    except ImportError:
        return
    execute = ColabRuntime.execute_code
    setup = "import os; os.makedirs('/content', exist_ok=True); os.chdir('/content')"

    def execute_code(self, code, *args, **kwargs):
        # Colab CLI 0.7.4 queues this bootstrap cell before the requested cell.
        if code == setup and "timeout" not in kwargs:
            kwargs["timeout"] = timeout
        return execute(self, code, *args, **kwargs)

    ColabRuntime.execute_code = execute_code


def install_transfer_progress(path):
    import http.client

    last = float("-inf")

    def progress():
        nonlocal last
        now = time.monotonic()
        if now - last >= 0.1:
            os.utime(path, None)
            last = now

    send = http.client.HTTPConnection.send

    def send_request(self, data):
        # requests supplies the encoded JSON as bytes. Split sendall calls so
        # a slow but advancing upload keeps its stall timer refreshed.
        block = 256 * 1024
        if isinstance(data, bytes) and len(data) > block:
            view = memoryview(data)
            for offset in range(0, len(view), block):
                send(self, view[offset:offset + block])
                progress()
        else:
            send(self, data)
            if data:
                progress()

    try:
        from urllib3.response import HTTPResponse
    except ImportError:
        pass
    else:
        stream = HTTPResponse.stream

        def read_response(self, *args, **kwargs):
            for data in stream(self, *args, **kwargs):
                if data:
                    progress()
                yield data

        HTTPResponse.stream = read_response
    http.client.HTTPConnection.send = send_request


if __name__ == "sitecustomize":
    chain_sitecustomize()
    mode = os.environ.get("CGPU_IP", "prefer4")
    install_resolution(mode)
    if mode == "prefer4":
        dial_timeout = float(os.environ.get("CGPU_CONNECT_TIMEOUT", 10))
        install_http_fallback(dial_timeout)
        install_websocket_fallback(dial_timeout)
    if path := os.environ.get("_CGPU_TRANSFER_PROGRESS"):
        install_transfer_progress(path)
    if timeout := os.environ.get("_CGPU_ATTACH_TIMEOUT"):
        extend_attachment_setup(float(timeout))
