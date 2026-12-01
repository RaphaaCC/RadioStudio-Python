"""Small authenticated Streamable HTTP MCP server for RadioStudio tools.

The server is intentionally stateless: each JSON-RPC request carries all of
its context and every tool call is dispatched through the owning application.
It does not implement prompts, resources, sessions, OAuth, SSE, or arbitrary
process/file access.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
import socket
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .autodj import FILTER_FIELDS, FILTER_TEXT_FIELDS, valid_filter_config


MCP_DEFAULT_PORT = 8092
MCP_ENDPOINT = "/mcp"
MCP_CREDENTIAL_SERVICE = "RadioStudioPython.MCP"
MCP_TOKEN_ACCOUNT = "shared-bearer-token"
MCP_MAX_BODY_BYTES = 1_000_000
MCP_CLIENT_SOCKET_TIMEOUT_SECONDS = 15.0
MCP_TOOL_CALLS_PER_MINUTE = 120
MCP_TOOL_RATE_WINDOW_SECONDS = 60.0
MCP_CURRENT_VERSION = "2026-07-28"
MCP_LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MCP_SUPPORTED_VERSIONS = (MCP_CURRENT_VERSION, *MCP_LEGACY_VERSIONS)
MCP_SERVER_INFO = {"name": "radiostudio-python", "version": "1.0.0"}
MCP_VERSION_META = "io.modelcontextprotocol/protocolVersion"
MCP_SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"
MCP_GROUPS = ("status", "queue", "library_read", "library_write", "autodj", "playback")
MCP_LIBRARY_READ_TOOLS = frozenset({
    "search_library", "list_indexed_folders", "get_play_history",
    "list_collections", "list_rotation_groups",
})
MCP_TRACK_ID_TOOLS = {
    "update_track_metadata": ("track_id",),
    "set_track_rotation_groups": ("track_id",),
    "create_collection": ("track_ids",),
    "add_tracks_to_queue": ("track_ids",),
}
MCP_FILTER_TEXT_FIELDS = tuple(FILTER_TEXT_FIELDS)
MCP_FILTER_KEYWORD_FIELDS = FILTER_FIELDS


def validate_mcp_filters(filters, *, label="filtros"):
    """Validate the supported AutoDJ and smart-collection filter contract."""
    if not valid_filter_config(filters):
        raise ValueError(f"Os {label} têm formato inválido ou contêm campos desconhecidos.")
    for key in MCP_FILTER_TEXT_FIELDS:
        value = filters.get(key)
        if key in filters and (not isinstance(value, str) or len(value) > 512):
            raise ValueError(f"O filtro {key} precisa ser texto de até 512 caracteres.")
    for key in ("year_from", "year_to"):
        value = filters.get(key)
        if key in filters and (type(value) is not int or not 0 <= value <= 9999):
            raise ValueError(f"O filtro {key} precisa ser um ano entre 0 e 9999.")
    if (filters.get("year_from", 0) and filters.get("year_to", 0)
            and filters["year_from"] > filters["year_to"]):
        raise ValueError("O ano inicial não pode superar o ano final.")
    keyword_fields = filters.get("keyword_fields", [])
    if (not isinstance(keyword_fields, list) or len(keyword_fields) > len(MCP_FILTER_KEYWORD_FIELDS)
            or any(field not in MCP_FILTER_KEYWORD_FIELDS for field in keyword_fields)):
        raise ValueError("Os campos de busca são inválidos.")
    return dict(filters)


MCP_GROUP_LABELS = {
    "status": "Estado e transmissão",
    "queue": "Fila",
    "library_read": "Consulta da Biblioteca e histórico",
    "library_write": "Alterações da Biblioteca",
    "autodj": "Programação do AutoDJ",
    "playback": "Controles de reprodução",
}


def validate_bind_host(host: str) -> str:
    """Only bind loopback or an explicit private IPv4 interface address."""
    raw = str(host or "").strip()
    try:
        address = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError("Use um endereço IPv4 local, sem nome de host.") from exc
    if not isinstance(address, ipaddress.IPv4Address):
        raise ValueError("O servidor MCP aceita endereços IPv4 locais.")
    shared_vpn_space = ipaddress.IPv4Address("100.64.0.0") <= address <= ipaddress.IPv4Address("100.127.255.255")
    if not (address.is_loopback or address.is_private or shared_vpn_space):
        raise ValueError("O endereço precisa ser local ou privado, nunca público.")
    if address.is_unspecified or address.is_multicast or address.is_link_local:
        raise ValueError("Escolha o endereço IPv4 específico da interface VPN.")
    return address.compressed


def validate_port(value, *, allow_zero=False) -> int:
    if isinstance(value, bool):
        raise ValueError("A porta precisa ser um número inteiro.")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        port = int(value.strip())
    else:
        raise ValueError("A porta precisa ser um número inteiro.")
    minimum = 0 if allow_zero else 1
    if not minimum <= port <= 65535:
        raise ValueError("A porta precisa estar entre 1 e 65535.")
    return port


def get_mcp_token() -> str | None:
    import keyring
    return keyring.get_password(MCP_CREDENTIAL_SERVICE, MCP_TOKEN_ACCOUNT)


def set_mcp_token(token: str) -> None:
    import keyring
    if not isinstance(token, str) or len(token) < 32:
        raise ValueError("O token MCP precisa ter pelo menos 32 caracteres.")
    keyring.set_password(MCP_CREDENTIAL_SERVICE, MCP_TOKEN_ACCOUNT, token)


def generate_mcp_token() -> str:
    return secrets.token_urlsafe(48)


def _accepts_media_type(header: str, media_type: str) -> bool:
    """Return whether an Accept header permits an exact response media type."""
    expected = str(media_type).strip().lower()
    for item in str(header or "").split(","):
        parts = item.split(";")
        if parts[0].strip().lower() != expected:
            continue
        quality = 1.0
        saw_quality = False
        for parameter in parts[1:]:
            name, separator, value = parameter.strip().partition("=")
            if name.strip().lower() != "q":
                continue
            if not separator or saw_quality:
                quality = 0.0
                break
            saw_quality = True
            try:
                quality = float(value.strip())
            except ValueError:
                quality = 0.0
            if not math.isfinite(quality) or not 0.0 <= quality <= 1.0:
                quality = 0.0
            break
        if quality > 0.0:
            return True
    return False


def _is_json_utf8_content_type(header: str) -> bool:
    """Accept JSON with no charset or an explicit UTF-8 charset only."""
    parts = str(header or "").split(";")
    if parts[0].strip().lower() != "application/json":
        return False
    charset = None
    for parameter in parts[1:]:
        name, separator, value = parameter.strip().partition("=")
        if name.strip().lower() != "charset":
            continue
        if not separator or charset is not None:
            return False
        charset_value = value.strip()
        if charset_value.startswith('"') or charset_value.endswith('"'):
            if (len(charset_value) < 2 or not charset_value.startswith('"')
                    or not charset_value.endswith('"')):
                return False
            charset_value = charset_value[1:-1]
        charset = charset_value.lower()
    return charset in (None, "utf-8", "utf8")


def tool_definitions(enabled_groups=None) -> list[dict]:
    groups = set(MCP_GROUPS if enabled_groups is None else enabled_groups)
    definitions = [
        ("get_radio_status", "status", "Consulta o estado atual da reprodução.", {}),
        ("get_broadcast_status", "status", "Consulta os metadados e o estado da transmissão.", {}),
        ("get_broadcast_cover", "status", "Obtém a capa atual da transmissão, se houver.", {}),
        ("get_queue", "queue", "Consulta a fila atual e sua revisão.", {}),
        ("reorder_queue", "queue", "Reordena a fila usando uma permutação completa e a revisão lida.", {
            "revision": {"type": "integer", "minimum": 0},
            "order": {"type": "array", "items": {"type": "integer", "minimum": 0}},
        }, ["revision", "order"]),
        ("search_library", "library_read", "Busca faixas do catálogo em páginas. Não retorna caminhos locais.", {
            "query": {"type": "string", "maxLength": 256},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "sort_by": {"type": "string", "enum": ["title", "artist", "album", "genre", "year", "duration"]},
        }),
        ("list_indexed_folders", "library_read", "Lista pastas indexadas sem revelar seus caminhos locais.", {}),
        ("get_play_history", "library_read", "Sem cursor, retorna as reproduções recentes e um cursor incremental. Use after_id=0 para percorrer todo o histórico em ordem de ID; depois avance com next_after_id.", {
            "after_id": {"type": "integer", "minimum": 0,
                          "maximum": 9_223_372_036_854_775_807},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        }),
        ("list_collections", "library_read", "Lista coleções da Biblioteca.", {}),
        ("list_rotation_groups", "library_read", "Lista grupos de rotação.", {}),
        ("add_indexed_folder", "library_write", "Adiciona uma pasta local à Biblioteca e inicia a indexação em segundo plano.", {
            "name": {"type": "string", "maxLength": 128},
            "folder_path": {"type": "string", "minLength": 1, "maxLength": 2048},
        }, ["folder_path"]),
        ("remove_indexed_folder", "library_write", "Remove a pasta e seu índice do catálogo, sem apagar arquivos de áudio.", {
            "library_id": {"type": "string", "minLength": 1, "maxLength": 128},
        }, ["library_id"]),
        ("update_track_metadata", "library_write", "Atualiza os metadados internos de uma faixa identificada pelo ID do catálogo. Não grava tags no arquivo.", {
            "track_id": {"type": "string", "minLength": 8, "maxLength": 80},
            "fields": {"type": "object", "properties": {
                field: {"type": "string", "maxLength": 16384}
                for field in ("title", "artist", "album", "albumartist", "genre", "year", "track", "composer", "comments", "lyrics")
            }, "additionalProperties": False},
        }, ["track_id", "fields"]),
        ("create_collection", "library_write", "Cria coleção manual ou inteligente; use track_ids apenas para coleções manuais.", {
            "name": {"type": "string", "minLength": 1, "maxLength": 128},
            "kind": {"type": "string", "enum": ["manual", "smart"]},
            "track_ids": {"type": "array", "items": {"type": "string", "maxLength": 80}, "maxItems": 500},
            "criteria": {"type": "object", "properties": {
                **{field: {"type": "string", "maxLength": 512}
                   for field in MCP_FILTER_TEXT_FIELDS},
                "year_from": {"type": "integer", "minimum": 0, "maximum": 9999},
                "year_to": {"type": "integer", "minimum": 0, "maximum": 9999},
                "keyword_fields": {"type": "array", "items": {
                    "type": "string", "enum": list(MCP_FILTER_KEYWORD_FIELDS)},
                    "maxItems": len(MCP_FILTER_KEYWORD_FIELDS)},
            }, "additionalProperties": False},
        }, ["name"]),
        ("create_rotation_group", "library_write", "Cria ou atualiza um grupo de rotação.", {
            "group_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "name": {"type": "string", "minLength": 1, "maxLength": 128},
            "weight": {"type": "number", "exclusiveMinimum": 0, "maximum": 100},
        }, ["name"]),
        ("set_track_rotation_groups", "library_write", "Define os grupos de rotação de uma faixa.", {
            "track_id": {"type": "string", "minLength": 8, "maxLength": 80},
            "group_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
        }, ["track_id", "group_ids"]),
        ("list_autodj_programs", "autodj", "Consulta os blocos programados do AutoDJ.", {}),
        ("save_autodj_program", "autodj", "Cria ou edita um bloco de programação do AutoDJ.", {
            "program": {"type": "object", "properties": {
                "id": {"type": "string", "maxLength": 128},
                "name": {"type": "string", "minLength": 1, "maxLength": 128},
                "enabled": {"type": "boolean"},
                "start": {"type": "string", "pattern": "^(?:[01]\\d|2[0-3]):[0-5]\\d$"},
                "end": {"type": "string", "pattern": "^(?:[01]\\d|2[0-3]):[0-5]\\d$"},
                "days": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 6}, "minItems": 1, "maxItems": 7},
                "priority": {"type": "integer", "minimum": -100, "maximum": 100},
                "library_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
                "sources": {"type": "array", "items": {"type": "object",
                    "properties": {
                        "type": {"type": "string", "enum": ["library", "collection", "group", "tag"]},
                        "id": {"type": "string", "minLength": 1, "maxLength": 128},
                        "weight": {"type": "number", "minimum": 0.01, "maximum": 100},
                    }, "required": ["type", "id"], "additionalProperties": False}, "maxItems": 100},
                "filters": {"type": "object", "properties": {
                    **{field: {"type": "string", "maxLength": 512}
                       for field in MCP_FILTER_TEXT_FIELDS},
                    "year_from": {"type": "integer", "minimum": 0, "maximum": 9999},
                    "year_to": {"type": "integer", "minimum": 0, "maximum": 9999},
                    "keyword_fields": {"type": "array", "items": {
                        "type": "string", "enum": list(MCP_FILTER_KEYWORD_FIELDS)},
                        "maxItems": len(MCP_FILTER_KEYWORD_FIELDS)},
                }, "additionalProperties": False},
            }, "required": ["name", "start", "end", "days"], "additionalProperties": False},
        }, ["program"]),
        ("add_tracks_to_queue", "queue", "Adiciona faixas existentes no catálogo ao fim da fila.", {
            "track_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 100},
        }, ["track_ids"]),
        ("control_playback", "playback", "Executa play, pause, stop ou próxima faixa.", {
            "action": {"type": "string", "enum": ["play", "pause", "stop", "next"]},
        }, ["action"]),
    ]
    result = []
    for item in definitions:
        name, group, description, properties, *required = item
        if group not in groups:
            continue
        schema = {"type": "object", "properties": properties, "additionalProperties": False}
        if required:
            schema["required"] = required[0]
        result.append({"name": name, "description": description, "inputSchema": schema})
    return result


class _MCPHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 16
    MAX_CLIENTS = 16

    def __init__(self, address, handler):
        self._slots = threading.BoundedSemaphore(self.MAX_CLIENTS)
        super().__init__(address, handler)

    def get_request(self):
        request, client_address = super().get_request()
        request.settimeout(MCP_CLIENT_SOCKET_TIMEOUT_SECONDS)
        return request, client_address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            try:
                self.shutdown_request(request)
            finally:
                self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _ToolCallRateLimiter:
    """Bound authenticated tool calls per client without retaining stale peers."""

    MAX_CLIENTS = 256

    def __init__(self, limit=MCP_TOOL_CALLS_PER_MINUTE,
                 window_seconds=MCP_TOOL_RATE_WINDOW_SECONDS):
        self.limit = max(1, int(limit))
        self.window_seconds = max(1.0, float(window_seconds))
        self._calls = {}
        self._lock = threading.Lock()

    def retry_after(self, client: str, *, now=None) -> int:
        now = time.monotonic() if now is None else float(now)
        cutoff = now - self.window_seconds
        with self._lock:
            calls = self._calls.get(client)
            if calls is None:
                if len(self._calls) >= self.MAX_CLIENTS:
                    for stale_client, stale_calls in tuple(self._calls.items()):
                        if not stale_calls or stale_calls[-1] <= cutoff:
                            self._calls.pop(stale_client, None)
                if len(self._calls) >= self.MAX_CLIENTS:
                    oldest_client = min(self._calls, key=lambda key: self._calls[key][-1])
                    self._calls.pop(oldest_client, None)
                calls = deque()
                self._calls[client] = calls
            while calls and calls[0] <= cutoff:
                calls.popleft()
            if not calls:
                calls = deque()
                self._calls[client] = calls
            if len(calls) >= self.limit:
                return max(1, math.ceil(self.window_seconds - (now - calls[0])))
            calls.append(now)
            return 0


class MCPServer:
    """Bounded, stateless Streamable HTTP MCP tool server."""

    def __init__(self, dispatch, *, read_dispatch=None,
                 tool_calls_per_minute=MCP_TOOL_CALLS_PER_MINUTE):
        self._dispatch = dispatch
        self._read_dispatch = read_dispatch
        # Backup import/repair holds this lock while replacing the SQLite
        # profile so HTTP-worker reads cannot keep the database open on Windows.
        self.library_operation_lock = threading.RLock()
        self._rate_limiter = _ToolCallRateLimiter(tool_calls_per_minute)
        self._server: _MCPHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return bool(self._server and self._thread and self._thread.is_alive())

    @property
    def port(self) -> int | None:
        return int(self._server.server_address[1]) if self._server else None

    def start(self, *, host: str, port: int, token: str, enabled_groups=None) -> None:
        if self._server is not None:
            raise RuntimeError("O servidor MCP já está ativo.")
        safe_host = validate_bind_host(host)
        safe_port = validate_port(port, allow_zero=True)
        if not isinstance(token, str) or len(token) < 32:
            raise ValueError("Token MCP inválido ou ausente.")
        groups = frozenset(enabled_groups or ())
        if not groups.issubset(MCP_GROUPS):
            raise ValueError("Há grupos de ferramentas MCP inválidos.")
        if not groups:
            raise ValueError("Habilite ao menos um grupo de ferramentas MCP.")
        safe_token = token.encode("utf-8")
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "RadioStudioMCP"
            sys_version = ""

            def setup(self):
                super().setup()
                self.connection.settimeout(10.0)

            def log_message(self, *_args):
                return

            def _write_json(self, status, data, headers=()):
                body = json.dumps(_finite_json(data), ensure_ascii=False,
                                  separators=(",", ":"), allow_nan=False).encode("utf-8")
                self.send_response(int(status))
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def _write_empty(self, status=HTTPStatus.ACCEPTED):
                self.send_response(int(status))
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

            def _reject(self, status, code, message):
                self.close_connection = True
                self._write_json(status, {"jsonrpc": "2.0", "id": None,
                                          "error": {"code": code, "message": message}},
                                 (("Connection", "close"),))

            def _reject_tool_rate_limit(self, request_id, retry_after):
                self.close_connection = True
                self._write_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"jsonrpc": "2.0", "id": request_id,
                     "error": {"code": -32100,
                               "message": "Limite de chamadas MCP atingido. Tente novamente."}},
                    (("Retry-After", str(retry_after)), ("Connection", "close")))

            def _host_ok(self):
                supplied = self.headers.get("Host", "")
                try:
                    parsed = urlsplit("//" + supplied)
                    port_value = parsed.port
                    supplied_host = (parsed.hostname or "").lower()
                except ValueError:
                    return False
                if (parsed.username is not None or parsed.password is not None
                        or parsed.path or parsed.query or parsed.fragment):
                    return False
                if port_value is None:
                    port_value = 80
                if port_value != int(self.server.server_address[1]):
                    return False
                allowed = {safe_host.lower()}
                if safe_host == "127.0.0.1":
                    allowed.add("localhost")
                if supplied_host not in allowed:
                    return False
                origin = self.headers.get("Origin", "").strip()
                if origin:
                    try:
                        origin_url = urlsplit(origin)
                        origin_host = (origin_url.hostname or "").lower()
                        origin_port = origin_url.port
                    except ValueError:
                        return False
                    if (origin_url.scheme not in {"http", "https"}
                            or not origin_host
                            or origin_url.username is not None
                            or origin_url.password is not None
                            or origin_url.path or origin_url.query
                            or origin_url.fragment):
                        return False
                    if origin_port is None:
                        origin_port = 80 if origin_url.scheme == "http" else 443
                    if (origin_host not in allowed
                            or origin_port != int(self.server.server_address[1])):
                        return False
                return True

            def _authorized(self):
                raw = self.headers.get("Authorization", "")
                scheme, separator, supplied = raw.partition(" ")
                return bool(separator and scheme.lower() == "bearer" and supplied.strip()
                            and hmac.compare_digest(supplied.strip().encode("utf-8"), safe_token))

            def do_POST(self):
                if self.path.partition("?")[0] != MCP_ENDPOINT:
                    self._reject(HTTPStatus.NOT_FOUND, -32600, "Endpoint MCP não encontrado.")
                    return
                # These fields define the request's authority and credentials.
                # Reject duplicates instead of relying on which occurrence a
                # client, proxy, or HTTP parser happens to prefer.
                for header_name in ("Host", "Origin", "Authorization", "Content-Type",
                                    "Accept", "MCP-Protocol-Version", "Mcp-Method",
                                    "Mcp-Name"):
                    if len(self.headers.get_all(header_name, [])) > 1:
                        self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                     "Cabeçalho HTTP duplicado não é permitido.")
                        return
                if not self._host_ok():
                    self._reject(HTTPStatus.FORBIDDEN, -32600, "Host ou origem não permitido.")
                    return
                if not self._authorized():
                    self._reject(HTTPStatus.UNAUTHORIZED, -32600, "Token MCP inválido ou ausente.")
                    return
                if not _is_json_utf8_content_type(self.headers.get("Content-Type", "")):
                    self._reject(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, -32600,
                                 "Use Content-Type application/json.")
                    return
                accept = self.headers.get("Accept", "application/json")
                if not _accepts_media_type(accept, "application/json"):
                    self._reject(HTTPStatus.NOT_ACCEPTABLE, -32600,
                                 "Accept precisa permitir application/json; SSE não está habilitado.")
                    return
                length_values = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(length_values) > 1:
                    self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                 "Cabeçalhos de tamanho do corpo conflitantes não são permitidos.")
                    return
                try:
                    length = int(length_values[0]) if length_values else -1
                except ValueError:
                    length = -1
                if length < 0:
                    self._reject(HTTPStatus.LENGTH_REQUIRED, -32600, "Content-Length é obrigatório.")
                    return
                if length > MCP_MAX_BODY_BYTES:
                    self._reject(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, -32600,
                                 "A mensagem MCP excede o limite de 1 MB.")
                    return
                try:
                    body = self.rfile.read(length)
                    if len(body) != length:
                        self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                     "O corpo da solicitação terminou antes de Content-Length.")
                        return
                    request = json.loads(
                        body.decode("utf-8"),
                        object_pairs_hook=_reject_duplicate_json_keys,
                        parse_constant=lambda value: (_ for _ in ()).throw(
                            ValueError(f"Número JSON inválido: {value}")),
                        parse_float=_parse_finite_float,
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
                    self._reject(HTTPStatus.BAD_REQUEST, -32700, "JSON inválido.")
                    return
                if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                    self._reject(HTTPStatus.BAD_REQUEST, -32600, "Mensagem JSON-RPC inválida.")
                    return
                method = request.get("method")
                has_id = "id" in request
                request_id = request.get("id")
                params = request.get("params", {})
                if not isinstance(method, str) or not isinstance(params, dict):
                    self._reply_error(request_id, -32600, "Método ou parâmetros inválidos.")
                    return
                if has_id and (request_id is None or isinstance(request_id, bool)
                               or not isinstance(request_id, (str, int))):
                    self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                 "O identificador JSON-RPC é inválido.")
                    return
                if method.startswith("notifications/"):
                    if has_id:
                        self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                     "Notificações JSON-RPC não podem incluir id.")
                        return
                elif not has_id:
                    self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                 "Solicitações JSON-RPC precisam incluir id.")
                    return
                modern, _protocol_version = self._protocol_mode(request, method, params)
                if modern is None:
                    return
                if modern:
                    mismatch = self._validate_modern_headers(method, params)
                    if mismatch:
                        self._reject(HTTPStatus.BAD_REQUEST, -32020, mismatch)
                        return
                if method == "tools/call":
                    retry_after = owner._rate_limiter.retry_after(
                        self.client_address[0])
                    if retry_after:
                        self._reject_tool_rate_limit(request_id, retry_after)
                        return
                if method.startswith("notifications/"):
                    self._write_empty()
                    return
                try:
                    result = self._handle_method(method, params, groups, modern=modern)
                except _ToolCallError as exc:
                    result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
                    if modern:
                        result["resultType"] = "complete"
                        result["_meta"] = {MCP_SERVER_INFO_META: MCP_SERVER_INFO}
                    self._write_json(HTTPStatus.OK, {"jsonrpc": "2.0", "id": request_id,
                                                     "result": result})
                    return
                except _RPCError as exc:
                    self._reply_error(request_id, exc.code, exc.message)
                    return
                except Exception:
                    logging.getLogger("radiostudio").exception(
                        "Falha em solicitação MCP autenticada (%s)", method)
                    if request_id is None:
                        self._write_empty()
                    else:
                        self._reply_error(request_id, -32603, "Falha interna ao processar a solicitação.")
                    return
                if request_id is None:
                    self._write_empty()
                else:
                    if modern and isinstance(result, dict):
                        result = dict(result)
                        result["resultType"] = "complete"
                        if method == "tools/list":
                            result.setdefault("ttlMs", 30_000)
                            result.setdefault("cacheScope", "private")
                        result.setdefault("_meta", {})
                        result["_meta"].setdefault(MCP_SERVER_INFO_META, MCP_SERVER_INFO)
                    self._write_json(HTTPStatus.OK, {"jsonrpc": "2.0", "id": request_id,
                                                     "result": result})

            def _protocol_mode(self, request, method, params):
                request_meta = params.get("_meta", {})
                body_version = (request_meta.get(MCP_VERSION_META)
                                if isinstance(request_meta, dict) else None)
                header_version = self.headers.get("MCP-Protocol-Version")
                modern = bool(body_version or method == "server/discover")
                if not modern:
                    return False, None
                if not isinstance(request_meta, dict):
                    request_meta = {}
                if method == "initialize":
                    self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                 "O método initialize pertence ao protocolo MCP legado.")
                    return None, None
                if not header_version or not body_version or header_version != body_version:
                    self._reject(HTTPStatus.BAD_REQUEST, -32020,
                                 "MCP-Protocol-Version deve corresponder aos metadados da solicitação.")
                    return None, None
                if header_version not in MCP_SUPPORTED_VERSIONS:
                    self._write_json(HTTPStatus.BAD_REQUEST, {
                        "jsonrpc": "2.0", "id": request.get("id"),
                        "error": {"code": -32022, "message": "Versão MCP não suportada.",
                                  "data": {"supported": list(MCP_SUPPORTED_VERSIONS),
                                           "requested": header_version}},
                    })
                    return None, None
                if header_version != MCP_CURRENT_VERSION:
                    self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                 "Use initialize para negociar uma versão MCP legada.")
                    return None, None
                capabilities_key = "io.modelcontextprotocol/clientCapabilities"
                client_info_key = "io.modelcontextprotocol/clientInfo"
                if not isinstance(request_meta.get(capabilities_key), dict):
                    self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                 "Metadados das capacidades do cliente MCP ausentes ou inválidos.")
                    return None, None
                if client_info_key in request_meta and not isinstance(request_meta[client_info_key], dict):
                    self._reject(HTTPStatus.BAD_REQUEST, -32600,
                                 "Identificação do cliente MCP inválida.")
                    return None, None
                return True, header_version

            def _validate_modern_headers(self, method, params):
                if self.headers.get("Mcp-Method") != method:
                    return "O cabeçalho Mcp-Method não corresponde ao método MCP."
                if method == "tools/call":
                    expected_name = params.get("name")
                    if not isinstance(expected_name, str) or self.headers.get("Mcp-Name") != expected_name:
                        return "O cabeçalho Mcp-Name não corresponde à ferramenta solicitada."
                return ""

            def _reply_error(self, request_id, code, message):
                self._write_json(HTTPStatus.OK, {"jsonrpc": "2.0", "id": request_id,
                                                 "error": {"code": code, "message": message}})

            def _handle_method(self, method, params, active_groups, *, modern=False):
                if method == "server/discover" and modern:
                    return {"supportedVersions": [MCP_CURRENT_VERSION],
                            "capabilities": {"tools": {"listChanged": False}},
                            "ttlMs": 30_000, "cacheScope": "private"}
                if method == "initialize":
                    client_version = str(params.get("protocolVersion", ""))
                    version = client_version if client_version in MCP_LEGACY_VERSIONS else MCP_LEGACY_VERSIONS[0]
                    return {"protocolVersion": version,
                            "capabilities": {"tools": {"listChanged": False}},
                            "serverInfo": MCP_SERVER_INFO}
                if method == "ping" and not modern:
                    return {}
                if method == "tools/list":
                    return {"tools": tool_definitions(active_groups)}
                if method == "tools/call":
                    name = params.get("name")
                    arguments = params.get("arguments", {})
                    if not isinstance(name, str) or not isinstance(arguments, dict):
                        raise _RPCError(-32602, "Nome ou argumentos de ferramenta inválidos.")
                    definition = next((tool for tool in tool_definitions(active_groups)
                                       if tool["name"] == name), None)
                    if definition is None:
                        raise _RPCError(-32602,
                                        "Ferramenta desconhecida ou desabilitada nas configurações.")
                    _validate_arguments(definition["inputSchema"], arguments)
                if arguments.get("kind", "manual") == "smart" and arguments.get("track_ids"):
                    raise _RPCError(-32602,
                                    "Faixas individuais só podem ser informadas em uma coleção manual.")
                    operation = "mcp:" + name
                    try:
                        dispatch_arguments = arguments
                        if (name in MCP_TRACK_ID_TOOLS
                                and owner._read_dispatch is not None):
                            id_fields = MCP_TRACK_ID_TOOLS[name]
                            track_ids = []
                            for field in id_fields:
                                value = arguments.get(field, [])
                                track_ids.extend(value if isinstance(value, list) else [value])
                            if track_ids:
                                with owner.library_operation_lock:
                                    resolved = owner._read_dispatch(
                                        "mcp:resolve_track_ids", {"track_ids": track_ids})
                            else:
                                resolved = {}
                            dispatch_arguments = dict(arguments)
                            dispatch_arguments["_resolved_track_paths"] = resolved
                        dispatcher = (owner._read_dispatch
                                      if name in MCP_LIBRARY_READ_TOOLS
                                      and owner._read_dispatch is not None
                                      else owner._dispatch)
                        if dispatcher is owner._read_dispatch:
                            with owner.library_operation_lock:
                                output = dispatcher(operation, dispatch_arguments)
                        else:
                            output = dispatcher(operation, dispatch_arguments)
                    except (ValueError, KeyError, LookupError) as exc:
                        raise _ToolCallError(str(exc) or "Argumentos ou alvo inválidos.") from exc
                    except Exception as exc:
                        raise _ToolCallError(
                            "O RadioStudio não conseguiu completar esta operação.") from exc
                    if isinstance(output, dict) and output.get("_mcp_image") is True:
                        raw_image = output.get("data", b"")
                        mime_type = str(output.get("mime_type") or "application/octet-stream")
                        if not isinstance(raw_image, bytes) or not raw_image:
                            raise _ToolCallError("Não há capa de transmissão disponível.")
                        if len(raw_image) > 8 * 1024 * 1024:
                            raise _ToolCallError("A capa excede o limite de 8 MB.")
                        return {"content": [{"type": "image", "data":
                                             base64.b64encode(raw_image).decode("ascii"),
                                             "mimeType": mime_type}], "isError": False}
                    return {"content": [{"type": "text", "text": json.dumps(
                        output, ensure_ascii=False, separators=(",", ":"))}], "isError": False}
                raise _RPCError(-32601, "Método MCP não suportado.")

            def do_GET(self):
                if self.path.partition("?")[0] != MCP_ENDPOINT:
                    self.send_error(HTTPStatus.NOT_FOUND)
                else:
                    self.send_error(HTTPStatus.METHOD_NOT_ALLOWED, "SSE não está habilitado.")

            def do_DELETE(self):
                self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)

            do_PUT = do_DELETE
            do_PATCH = do_DELETE
            do_HEAD = do_DELETE

        try:
            server = _MCPHTTPServer((safe_host, safe_port), Handler)
        except OSError as exc:
            raise OSError(f"Não foi possível vincular o servidor MCP ao endereço {safe_host}:{safe_port}.") from exc
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1},
                                  name="RadioStudio-MCP", daemon=True)
        try:
            thread.start()
        except Exception:
            server.server_close()
            raise
        self._server = server
        self._thread = thread

    def stop(self) -> None:
        server, self._server = self._server, None
        thread, self._thread = self._thread, None
        if server is None:
            return
        try:
            server.shutdown()
        finally:
            server.server_close()
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2.0)


class _RPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)


class _ToolCallError(Exception):
    pass


def _validate_arguments(schema, arguments):
    def validate(rule, value, path):
        kind = rule.get("type")
        valid = {
            "string": lambda v: isinstance(v, str),
            "integer": lambda v: type(v) is int,
            "number": lambda v: type(v) in (int, float) and not isinstance(v, bool),
            "boolean": lambda v: isinstance(v, bool),
            "array": lambda v: isinstance(v, list),
            "object": lambda v: isinstance(v, dict),
        }.get(kind, lambda _v: True)(value)
        if not valid:
            raise _RPCError(-32602, f"Tipo inválido para {path}.")
        if "enum" in rule and value not in rule["enum"]:
            raise _RPCError(-32602, f"Valor inválido para {path}.")
        if isinstance(value, str):
            if (len(value) < rule.get("minLength", 0)
                    or len(value) > rule.get("maxLength", 1_000_000)):
                raise _RPCError(-32602, f"Tamanho inválido para {path}.")
            pattern = rule.get("pattern")
            if pattern and re.fullmatch(pattern, value) is None:
                raise _RPCError(-32602, f"Formato inválido para {path}.")
        if type(value) in (int, float):
            if (isinstance(value, float) and not math.isfinite(value)
                    or value < rule.get("minimum", float("-inf"))
                    or value > rule.get("maximum", float("inf"))
                    or value <= rule.get("exclusiveMinimum", float("-inf"))):
                raise _RPCError(-32602, f"Valor fora do limite para {path}.")
        if isinstance(value, list):
            if (len(value) < rule.get("minItems", 0)
                    or len(value) > rule.get("maxItems", 100_000)):
                raise _RPCError(-32602, f"Quantidade inválida para {path}.")
            item_schema = rule.get("items") or {}
            for index, item in enumerate(value):
                validate(item_schema, item, f"{path}[{index}]")
        if isinstance(value, dict):
            properties = rule.get("properties", {})
            if rule.get("additionalProperties") is False:
                extra = set(value) - set(properties)
                if extra:
                    raise _RPCError(-32602, f"Parâmetro desconhecido em {path}: "
                                    + ", ".join(sorted(map(str, extra))))
            for key in rule.get("required", ()):
                if key not in value:
                    raise _RPCError(-32602, f"Parâmetro obrigatório ausente: {path}.{key}")
            for key, item in value.items():
                nested = properties.get(key)
                if nested is not None:
                    validate(nested, item, f"{path}.{key}")

    validate(schema, arguments, "arguments")


def _parse_finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("Número JSON fora do intervalo finito.")
    return parsed


def _finite_json(value):
    """Keep corrupted/non-finite persisted numbers from producing invalid JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_json(item) for item in value]
    return value


def _reject_duplicate_json_keys(pairs):
    """Reject ambiguous JSON objects instead of silently keeping the last key."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Chave JSON duplicada.")
        result[key] = value
    return result
