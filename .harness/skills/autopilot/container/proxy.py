#!/usr/bin/env python3
"""The agent's only way out. Runs in a container of its own, next to the agent's.

Port 8080 passes model requests on to Anthropic and adds the login, which the agent never sees. It refuses requests that
make Anthropic open an address, because that would be a way out.
Port 3128 opens a TLS connection to the listed names, and to nothing else. It cannot see what is sent there.
Started with the names as arguments, and on stdin the login and the secret that only this session's agent knows, a line each.
Ends when stdin closes.
"""
import hmac
import http.client
import http.server
import ipaddress
import json
import os
import re
import select
import socket
import socketserver
import ssl
import sys
import threading

UPSTREAM = "api.anthropic.com"
PATHS = ("/v1/messages", "/v1/messages/count_tokens")
MAX_REQUEST = 64 * 1024 * 1024
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}


FIELDS = {  # what Claude Code sends, or its documentation names. Anthropic may add fields that open addresses.
    "model", "messages", "system", "tools", "tool_choice", "max_tokens", "stream", "metadata", "thinking", "output_config", "context_management",
    "safeguards", "cache_control", "stop_sequences", "temperature", "top_p", "top_k", "service_tier", "speed"}
TOOLS = re.compile(r"(custom|bash_\d+|text_editor_\d+|memory_\d+|tool_search_tool_[a-z0-9_]+)\Z")  # these open no address


def only_local(tools):
    for tool in tools:
        if not isinstance(tool, dict) or not TOOLS.match(str(tool.get("type") or "custom")):
            raise ValueError("a tool that runs at Anthropic is not allowed here")


def checked(body):
    """The request, written again so that only what was read here goes on. ValueError when it could open an address."""
    ask = json.loads(body)
    if not isinstance(ask, dict) or not isinstance(ask.get("tools", []), list):
        raise ValueError("not a model request")
    if set(ask) - FIELDS:
        raise ValueError(f"{sorted(set(ask) - FIELDS)[:3]} is not on the list of allowed fields")
    only_local(ask.get("tools", []))
    todo = [ask.get("messages"), ask.get("system")]
    while todo:
        part = todo.pop()
        if isinstance(part, dict):
            source = part.get("source")
            if isinstance(source, dict) and source.get("type") not in ("base64", "text", "content"):
                raise ValueError("a picture or document by address is not allowed here")
            kind = str(part.get("type"))  # tools can also be added in the middle of a conversation
            if kind == "mcp_toolset" or re.search(r"_\d{8}\Z", kind) and not TOOLS.match(kind):
                raise ValueError("a tool that runs at Anthropic is not allowed here")
            for key in ("tool", "tools"):
                only_local(part[key] if isinstance(part.get(key), list) else [part[key]] if key in part else [])
            # Not looked into: what the model once passed to a tool of this container, and how a tool describes its arguments.
            # Both are plain data to Anthropic.
            todo += [value for key, value in part.items() if (kind, key) != ("tool_use", "input") and key != "input_schema"]
        elif isinstance(part, list):
            todo += part
    return json.dumps(ask).encode()


def connect_upstream():
    return http.client.HTTPSConnection(UPSTREAM, timeout=900, context=ssl.create_default_context())


class Model(http.server.BaseHTTPRequestHandler):
    login = secret = ""

    def log_message(self, *args):
        pass

    def refuse(self, code, why):
        self.send_response(code)
        self.send_header("content-length", str(len(why)))
        self.end_headers()
        self.wfile.write(why.encode())

    def do_POST(self):
        size = self.headers.get("content-length", "")
        if not self.secret or not hmac.compare_digest(self.headers.get("authorization", "").encode(), f"Bearer {self.secret}".encode()):
            return self.refuse(401, "not the agent of this session")
        if self.path.split("?")[0] not in PATHS:
            return self.refuse(403, "the agent-harness proxy passes on model requests only")
        if not re.fullmatch(r"\d{1,9}", size) or int(size) > MAX_REQUEST:
            return self.refuse(413, "missing length, or too large")
        try:
            body = checked(self.rfile.read(int(size)))
        except (ValueError, RecursionError) as exc:
            return self.refuse(403, f"refused by the agent-harness proxy: {str(exc)[:200]}")
        drop = HOP | {"host", "content-length", "authorization", "x-api-key", "cookie"} \
            | {h.strip().lower() for h in self.headers.get("connection", "").split(",")}
        headers = {k: v for k, v in self.headers.items() if k.lower() not in drop}
        headers["Authorization"] = f"Bearer {self.login}"
        upstream = connect_upstream()
        try:
            upstream.request("POST", self.path, body, headers)
            answer = upstream.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            upstream.close()
            return self.refuse(502, f"cannot reach the model: {type(exc).__name__}")
        try:
            self.send_response(answer.status)
            for key, value in answer.getheaders():
                if key.lower() not in HOP | {"set-cookie"}:
                    self.send_header(key, value)
            self.end_headers()  # HTTP/1.0: the end of the connection is the end of the answer
            while True:
                part = answer.read1(65536)
                if not part:
                    break
                self.wfile.write(part)
                self.wfile.flush()
        finally:
            upstream.close()


def greeting(connection):
    """The first message of a TLS client: (all bytes read, the server name in it). ValueError when it is anything else."""
    raw = hello = b""
    while len(hello) < 4 or len(hello) < 4 + int.from_bytes(hello[1:4], "big"):
        head = exactly(connection, 5)
        size = int.from_bytes(head[3:5], "big")
        if head[:2] != b"\x16\x03" or not 0 < size <= 16384 or len(raw) > 65536:
            raise ValueError("not TLS")
        body = exactly(connection, size)
        raw, hello = raw + head + body, hello + body
        if hello[0] != 1:
            raise ValueError("not a greeting")
    if len(hello) != 4 + int.from_bytes(hello[1:4], "big"):
        raise ValueError("more than a greeting")

    def take(data, width):
        size = int.from_bytes(data[:width], "big")
        if len(data) < width + size:
            raise ValueError("cut off")
        return data[width:width + size], data[width + size:]
    _, rest = take(hello[38:], 1)       # after the version and the random number: session
    _, rest = take(rest, 2)             # ciphers
    _, rest = take(rest, 1)             # compression
    extensions, rest = take(rest, 2)
    names = []
    while extensions:
        kind = int.from_bytes(extensions[:2], "big")
        data, extensions = take(extensions[2:], 2)
        if kind == 0xFE0D:
            raise ValueError("the real name is encrypted")
        if kind == 0:
            entry, more = take(data, 2)
            name, others = take(entry[1:], 2)
            if entry[0] != 0 or more or others:
                raise ValueError("more than one name")
            names.append(name.decode("ascii"))
    if rest or len(names) != 1:
        raise ValueError("no single name")
    return raw, names[0].lower()


def exactly(connection, size):
    data = b""
    while len(data) < size:
        part = connection.recv(size - len(data))
        if not part:
            raise ValueError("cut off")
        data += part
    return data


def public_address(name):
    """An address on the internet. A listed name that points into a private network is refused."""
    found = [info[4][0] for info in socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)]
    if not found or any(not ipaddress.ip_address(a).is_global for a in found):
        raise OSError("not a public address")
    return found[0]


class Tunnel(socketserver.StreamRequestHandler):
    names = frozenset()
    timeout = 60
    rbufsize = 0  # nothing after the headers may disappear in a buffer

    def handle(self):
        line = self.rfile.readline(4096).decode("latin-1")
        while self.rfile.readline(8192) not in (b"\r\n", b"\n", b""):
            pass
        match = re.fullmatch(r"CONNECT ([A-Za-z0-9.-]+):(\d+) HTTP/1\.[01]\r?\n", line)
        if not match or match.group(1).lower() not in self.names or match.group(2) != "443":
            self.wfile.write(b"HTTP/1.1 403 not on the list of agent-harness\r\n\r\n")
            return
        try:
            other = socket.create_connection((public_address(match.group(1)), 443), timeout=30)
        except OSError:
            self.wfile.write(b"HTTP/1.1 502 cannot connect\r\n\r\n")
            return
        with other:
            self.wfile.write(b"HTTP/1.1 200 connected\r\n\r\n")
            try:  # many sites share a registry's address, and this name decides which one answers
                first, name = greeting(self.connection)
            except (ValueError, OSError, IndexError):
                return
            if name != match.group(1).lower():
                return
            other.sendall(first)
            ends = {self.connection: other, other: self.connection}
            while True:
                ready, _, _ = select.select(list(ends), [], [], 300)
                if not ready:
                    return
                for end in ready:
                    data = end.recv(65536)
                    if not data:
                        return
                    ends[end].sendall(data)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # a closed connection is no news


def serve(login, secret, names, model_port=8080, tunnel_port=3128):
    Model.login, Model.secret, Tunnel.names = login, secret, frozenset(n.lower() for n in names)
    servers = [Server(("", model_port), Model), Server(("", tunnel_port), Tunnel)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    return servers


if __name__ == "__main__":
    serve(sys.stdin.readline().strip(), sys.stdin.readline().strip(), sys.argv[1:])
    print("ready", flush=True)
    sys.stdin.read()
    os._exit(0)
