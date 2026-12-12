"""Prepare replayable workflow events and exchange authenticated execution receipts."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from importlib.resources import files
import re
from typing import Any, Dict, Iterator, Optional, Union
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
_attempt: ContextVar[Optional["ExecutionAttempt"]] = ContextVar("briefcase_execution_attempt", default=None)


@lru_cache(maxsize=1)
def _schema() -> Dict[str, Any]:
    # Python 3.9's zip importer finalizes the package spec after module execution.
    resource = files("briefcase.correlation").joinpath("workflow_events_v1.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Expected an opaque identifier of 1 to 128 URL-safe characters")
    return value


def _shape(data: Any, fields: Dict[str, str]) -> None:
    if not isinstance(data, dict) or data.keys() - fields.keys():
        raise ValueError("Unknown workflow event field")
    for field, rule in fields.items():
        if field not in data:
            if rule.endswith("?"):
                continue
            raise ValueError(f"Missing workflow event field {field}")
        value = data[field]
        rule = rule.rstrip("?")
        if rule == "id" or (rule == "nullable_id" and value is not None):
            _identifier(value)
        elif rule == "version" and (type(value) is not int or value != 1):
            raise ValueError("Unsupported workflow event version")
        elif rule == "generation" and (type(value) is not int or not 0 <= value <= 2**53 - 1):
            raise ValueError("Expected a non-negative integer generation")
        elif rule == "digest" and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)):
            raise ValueError("Expected a lowercase SHA-256 digest")
        elif rule in {"ids", "parents", "evidence"}:
            if not isinstance(value, list) or len(value) > 32 or (rule == "evidence" and not value):
                raise ValueError(f"Invalid workflow event list {field}")
            for item in value:
                if rule == "ids":
                    _identifier(item)
                else:
                    _shape(item, _schema()["parent" if rule == "parents" else "evidence"])


def _encode(event: Dict[str, Any]) -> str:
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in _schema()["kinds"]:
        raise ValueError("Unsupported workflow event kind")
    _shape(event, {**_schema()["base"], **_schema()["kinds"][kind]})
    encoded = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded) > 65536:
        raise ValueError("Workflow event exceeds 64 KiB")
    return encoded


def _finite(token: str) -> float:
    value = float(token)
    if value in (float("inf"), float("-inf")):
        raise ValueError("Expected finite JSON numbers")
    return value


def _finite_int(token: str) -> int:
    # Whole-number tokens have no fraction or exponent. 310 digits cannot fit in a finite binary64.
    digits = token[1:] if token.startswith("-") else token
    if len(digits) > 309:
        raise ValueError("Expected finite JSON numbers")
    value = int(token)
    try:
        if float(value) in (float("inf"), float("-inf")):
            raise ValueError("Expected finite JSON numbers")
    except OverflowError:
        raise ValueError("Expected finite JSON numbers") from None
    return value


class _Parser:
    """Iterative JSON parser. Nesting uses a heap stack, not the call stack."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.i = 0
        self._stack: list = []
        self._root: Any = None

    def parse(self) -> Any:
        produced = self._read()
        if produced is not _OPEN:
            self._skip()
            if self.i != self.n:
                raise ValueError("Invalid JSON")
            return produced
        while self._stack:
            self._skip()
            if self.i >= self.n:
                raise ValueError("Invalid JSON")
            frame = self._stack[-1]
            char = self.text[self.i]
            if frame[0] == "a":
                self._array(frame, char)
            else:
                self._object(frame, char)
        self._skip()
        if self.i != self.n:
            raise ValueError("Invalid JSON")
        return self._root

    def _array(self, frame: list, char: str) -> None:
        state = frame[2]
        if state == "comma_or_end":
            if char == "]":
                self.i += 1
                self._close(frame[1])
            elif char == ",":
                self.i += 1
                frame[2] = "value"
            else:
                raise ValueError("Invalid JSON")
            return
        if char == "]" and state == "empty_or_value":
            self.i += 1
            self._close(frame[1])
            return
        if char == "]":
            raise ValueError("Invalid JSON")
        produced = self._read()
        if produced is not _OPEN:
            frame[1].append(produced)
            frame[2] = "comma_or_end"

    def _object(self, frame: list, char: str) -> None:
        state = frame[2]
        if state == "comma_or_end":
            if char == "}":
                self.i += 1
                self._close(frame[1])
            elif char == ",":
                self.i += 1
                frame[2] = "key"
            else:
                raise ValueError("Invalid JSON")
            return
        if state in ("empty_or_key", "key"):
            if char == "}" and state == "empty_or_key":
                self.i += 1
                self._close(frame[1])
                return
            if char != '"':
                raise ValueError("Invalid JSON")
            frame[3] = self._string()
            frame[2] = "colon"
            return
        if state == "colon":
            if char != ":":
                raise ValueError("Invalid JSON")
            self.i += 1
            frame[2] = "value"
            return
        produced = self._read()
        if produced is not _OPEN:
            self._put(frame, produced)
            frame[2] = "comma_or_end"

    def _close(self, value: Any) -> None:
        self._stack.pop()
        if not self._stack:
            self._root = value
            return
        parent = self._stack[-1]
        if parent[0] == "a":
            parent[1].append(value)
            parent[2] = "comma_or_end"
        else:
            self._put(parent, value)
            parent[2] = "comma_or_end"

    def _put(self, frame: list, value: Any) -> None:
        key = frame[3]
        if key in frame[1]:
            raise ValueError("Duplicate JSON object key")
        frame[1][key] = value

    def _read(self) -> Any:
        self._skip()
        if self.i >= self.n:
            raise ValueError("Invalid JSON")
        char = self.text[self.i]
        if char == "[":
            self.i += 1
            self._stack.append(["a", [], "empty_or_value"])
            return _OPEN
        if char == "{":
            self.i += 1
            self._stack.append(["o", {}, "empty_or_key", None])
            return _OPEN
        if char == '"':
            return self._string()
        if char == "t":
            return self._literal("true", True)
        if char == "f":
            return self._literal("false", False)
        if char == "n":
            return self._literal("null", None)
        if char == "-" or char in "0123456789":
            return self._number()
        raise ValueError("Invalid JSON")

    def _literal(self, word: str, value: Any) -> Any:
        end = self.i + len(word)
        if self.text[self.i:end] != word:
            raise ValueError("Invalid JSON")
        self.i = end
        if self.i < self.n and self.text[self.i].isalnum():
            raise ValueError("Invalid JSON")
        return value

    def _string(self) -> str:
        text = self.text
        i = self.i + 1
        out: list = []
        while i < self.n:
            char = text[i]
            if char == '"':
                self.i = i + 1
                return "".join(out)
            if char == "\\":
                i += 1
                if i >= self.n:
                    raise ValueError("Invalid JSON")
                escaped = text[i]
                mapped = _ESCAPES.get(escaped)
                if mapped is not None:
                    out.append(mapped)
                    i += 1
                    continue
                if escaped != "u" or i + 4 >= self.n:
                    raise ValueError("Invalid JSON")
                i += 1
                code = _hex4(text, i)
                i += 4
                if 0xD800 <= code <= 0xDBFF and text[i:i + 2] == "\\u":
                    low = _hex4(text, i + 2)
                    if 0xDC00 <= low <= 0xDFFF:
                        code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                        i += 6
                out.append(chr(code))
                continue
            if ord(char) < 0x20:
                raise ValueError("Invalid JSON")
            out.append(char)
            i += 1
        raise ValueError("Invalid JSON")

    def _number(self) -> Any:
        text = self.text
        i = self.i
        start = i
        if text[i] == "-":
            i += 1
        if i >= self.n or text[i] not in "0123456789":
            raise ValueError("Invalid JSON")
        if text[i] == "0":
            i += 1
        else:
            while i < self.n and text[i] in "0123456789":
                i += 1
        floating = False
        if i < self.n and text[i] == ".":
            floating = True
            i += 1
            if i >= self.n or text[i] not in "0123456789":
                raise ValueError("Invalid JSON")
            while i < self.n and text[i] in "0123456789":
                i += 1
        if i < self.n and text[i] in "eE":
            floating = True
            i += 1
            if i < self.n and text[i] in "+-":
                i += 1
            if i >= self.n or text[i] not in "0123456789":
                raise ValueError("Invalid JSON")
            while i < self.n and text[i] in "0123456789":
                i += 1
        self.i = i
        token = text[start:i]
        return _finite(token) if floating else _finite_int(token)

    def _skip(self) -> None:
        text, n = self.text, self.n
        i = self.i
        while i < n and text[i] in " \t\r\n":
            i += 1
        self.i = i


def _hex4(text: str, index: int) -> int:
    digits = text[index:index + 4]
    if len(digits) != 4 or any(char not in "0123456789abcdefABCDEF" for char in digits):
        raise ValueError("Invalid JSON")
    return int(digits, 16)


_OPEN = object()
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _loads(data: Union[str, bytes], *, bom: bool = False) -> Any:
    """Parse strict UTF-8 JSON as the TypeScript client does: finite numbers and unique keys only."""
    text = data.decode("utf-8-sig" if bom else "utf-8") if isinstance(data, bytes) else data
    return _Parser(text).parse()


@dataclass(frozen=True)
class PreparedEvent:
    """Serialized before sending. Store this value and reuse it after a lost reply."""
    payload: str

    def __post_init__(self) -> None:
        if not isinstance(self.payload, str) or len(self.payload.encode("utf-8")) > 65536:
            raise ValueError("Invalid workflow event payload")
        value = _loads(self.payload)
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON workflow event")
        _encode(value)  # Validate the parsed value but preserve the saved wire bytes for redelivery.

    def to_dict(self) -> Dict[str, Any]:
        """Return a dictionary representation for serialization."""
        return json.loads(self.payload)


@dataclass(frozen=True)
class ExecutionAttempt:
    workflow_id: str
    step_id: str
    attempt_id: str

    def __post_init__(self) -> None:
        for value in (self.workflow_id, self.step_id, self.attempt_id):
            _identifier(value)

    @classmethod
    def start(cls, workflow_id: str, step_id: str) -> ExecutionAttempt:
        """Start another execution of a logical step with a fresh attempt identity."""
        return cls(workflow_id, step_id, str(uuid4()))

    @classmethod
    def from_event(cls, event: PreparedEvent) -> ExecutionAttempt:
        """Build a prepared event from the supplied event data."""
        data = event.to_dict()
        return cls(data["workflow_id"], data["step_id"], data["attempt_id"])

    def prepare(self, kind: str, **fields: Any) -> PreparedEvent:
        """Prepare an event without sending it or running an external action."""
        if set(fields) & _schema()["base"].keys():
            raise ValueError("Workflow event identity fields are assigned by the attempt")
        data = dict(version=1, kind=kind, event_id=str(uuid4()), workflow_id=self.workflow_id,
                    step_id=self.step_id, attempt_id=self.attempt_id, **fields)
        return PreparedEvent(_encode(data))

    def offer(self, recipient_id: str, parents: Optional[list[Dict[str, str]]] = None) -> PreparedEvent:
        """Prepare a handoff for a recipient without sending it."""
        fields: Dict[str, Any] = {"handoff_id": str(uuid4()), "recipient_id": recipient_id}
        if parents is not None:
            fields["parents"] = parents
        return self.prepare("offer", **fields)

    @classmethod
    def acknowledge(cls, offer: PreparedEvent) -> PreparedEvent:
        """Prepare a receipt for this offer; the service authenticates the recipient."""
        data = offer.to_dict()
        if data["kind"] != "offer":
            raise ValueError("Expected a handoff offer")
        return cls.from_event(offer).prepare("acknowledgement", handoff_id=data["handoff_id"], receipt_id=str(uuid4()))

    def artifact(self, artifact_ref: str, artifact_revision: str, data: bytes, *,
                 kind: str = "artifact", tracker_refs: Optional[list[str]] = None) -> PreparedEvent:
        """Prepare an artifact event for a revision. Unsupported kinds raise ValueError."""
        if kind not in {"artifact", "result", "import"}:
            raise ValueError("Expected artifact, result or import")
        fields: Dict[str, Any] = dict(receipt_id=str(uuid4()), artifact_ref=artifact_ref,
                                      artifact_revision=artifact_revision, sha256=hashlib.sha256(data).hexdigest())
        if tracker_refs is not None:
            fields["tracker_refs"] = tracker_refs
        return self.prepare(kind, **fields)

    def approve_report(self, report_ref: str, report_revision: str, report_bytes: bytes, *,
                       expected_generation: int) -> PreparedEvent:
        """Bind approval to the exact edition inspected and its recorded evidence."""
        report = _loads(report_bytes, bom=True)
        if not isinstance(report, dict) or type(report.get("version")) is not int or report["version"] != 1:
            raise ValueError("Expected a version 1 report manifest")
        return self.prepare("approval", expected_generation=expected_generation, report_ref=report_ref,
                            report_revision=report_revision, report_sha256=hashlib.sha256(report_bytes).hexdigest(),
                            selection_event_id=report.get("selection_event_id"), evidence=report.get("evidence"))

    @contextmanager
    def activate(self) -> Iterator[ExecutionAttempt]:
        """Attach the attempt to decisions captured inside the current task."""
        token = _attempt.set(self)
        try:
            yield self
        finally:
            _attempt.reset(token)


def current_attempt() -> Optional[ExecutionAttempt]:
    """Return the execution attempt in the current context."""
    return _attempt.get()


class ReceiptError(RuntimeError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"Workflow service returned HTTP {status}")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ReceiptClient:
    """An explicitly configured hosted workflow client. Authentication stays in the request header."""

    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None, *, timeout: float = 15):
        url = (base_url if base_url is not None else os.environ.get("BRIEFCASE_API_URL", "")).strip()
        parsed = urlsplit(url)
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query
                or parsed.fragment or parsed.path not in ("", "/")
                or not (parsed.scheme == "https" or (parsed.scheme == "http"
                        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}))):
            raise ValueError("Configure BRIEFCASE_API_URL with the HTTPS workflow service origin")
        self._url = url.rstrip("/")
        self._token = (token if token is not None else os.environ.get("BRIEFCASE_EXPORTER_TOKEN", "")).strip()
        if not self._token:
            raise ValueError("Configure BRIEFCASE_EXPORTER_TOKEN")
        self._timeout = timeout
        self._opener = build_opener(_NoRedirect())

    def _call(self, method: str, path: str, data: Optional[bytes] = None,
              content_type: str = "application/json") -> Dict[str, Any]:
        request = Request(self._url + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self._token, "Content-Type": content_type, "Accept": "application/json",
        })
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read(1024 * 1024 + 1)
        except HTTPError as exc:
            with exc:
                raise ReceiptError(exc.code) from None
        if len(raw) > 1024 * 1024:
            raise ValueError("Workflow service response exceeds 1 MiB")
        result = _loads(raw, bom=True) if raw else {}
        if not isinstance(result, dict):
            raise ValueError("Invalid workflow service response")
        return result

    def send(self, event: PreparedEvent) -> Dict[str, Any]:
        """Submit a prepared event to the receipt service."""
        return self._call("POST", "/v1/workflow-events", event.payload.encode("utf-8"))

    def lookup(self, receipt_id: str) -> Dict[str, Any]:
        """Fetch a receipt by its identifier."""
        return self._call("GET", "/v1/execution-receipts/" + _identifier(receipt_id))

    def verify(self, receipt_id: str) -> Dict[str, Any]:
        """Request server verification of the receipt by ID."""
        return self._call("POST", "/v1/execution-receipts/" + _identifier(receipt_id) + "/verify", b"{}")

    def put_object(self, artifact_ref: str, artifact_revision: str, data: bytes) -> Dict[str, Any]:
        """Upload the bytes for a specific artifact revision."""
        path = "/v1/evidence-objects/" + _identifier(artifact_ref) + "/" + _identifier(artifact_revision)
        return self._call("PUT", path, data, "application/octet-stream")
