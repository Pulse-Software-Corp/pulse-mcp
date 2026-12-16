"""The eval tools against a stub of the eval routes.

The stub serves what the contract (tests/v2.yaml, a copy of Pulse's public API document) shapes, fails as each case scripts, and
records every request and what it served. One generated matrix crosses every eval tool and both
types with the events a call can meet, and checks each call, and the eval_get its poll_with names:

- G1: an id the server issued (dataset, eval, run) is in the answer on every path;
- G2: the answer is a JSON dict, flagged isError with an error string exactly when something failed;
- G3: a run's result is read at most once, and only once a completed status was read;
- G4: a request that creates, starts or cancels is sent at most once, follow-up included, whatever
  answer it gets;
- G5: every request is a contract operation of the case's type, its body valid and as asked.

A create or start whose answer is lost once it may have been sent says it may have happened and
names the tool to check with: its connection failed, a 502 or 504 with no code came from in front
of Pulse, or its 2xx answer couldn't be read. One whose connection was never made keeps its plain
error. Each create, start and cancel reaches its SDK method told not to be retried. A deployment
without evals is told so by every eval tool; any other refusal keeps its own message, and an id
that isn't found says which type to try. G6 reads the tool list.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from itertools import product
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
from pulse.eval.client import AsyncEvalClient
from pulse.eval.dataset.client import AsyncDatasetClient
from pulse.eval.run.client import AsyncRunClient
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

import pulse_mcp.tools.evals as evals_mod
from pulse_mcp.config import Settings
from pulse_mcp.instance import create_mcp
from pulse_mcp.pulse_client import PulseClient

CONTRACT = Path(__file__).resolve().parent / "v2.yaml"
CREATED = "2026-12-15T00:00:00Z"
TYPES = ("parse", "extract")
READS = ("ok", "fail_once", "fail")
ENDINGS = ("completed", "failed", "canceled", "budget")
RESULTS: tuple[str | int, ...] = ("ok", 410, 503)
ID_FIELDS = ("dataset_id", "eval_id", "run_id")
TOOLS = (
    "parse",
    "get_job",
    "extract",
    "split",
    "tables",
    "charts",
    "parse_batch",
    "pipeline",
    "eval_list",
    "eval_get",
    "eval_dataset_create",
    "eval_create",
    "eval_run",
    "eval_cancel",
)
BILLABLE = {"eval_run"}
# A write whose connection is never made, and one whose answer is lost after it may have been sent.
NOT_SENT = {
    "connect": httpx.ConnectError,
    "connect_timeout": httpx.ConnectTimeout,
    "pool_timeout": httpx.PoolTimeout,
}
LOST = {
    "drop": httpx.ReadError,
    "read_timeout": httpx.ReadTimeout,
    "write_failed": httpx.WriteError,
    "protocol": httpx.RemoteProtocolError,
}
# A create or start that a reply answers though Pulse may have done it: one from in front of Pulse
# (a 502 or 504 that is no problem of Pulse's, so has no code), and the operation's own 2xx (None)
# with a body that isn't JSON or that the SDK can't read.
LOST_REPLIES: dict[str, tuple[int | None, dict[str, Any]]] = {
    "proxy_502": (502, {"text": "<html>502 Bad Gateway</html>"}),
    "proxy_504": (504, {"text": "<html>504 Gateway Time-out</html>"}),
    "not_json": (None, {"text": "accepted"}),
    "unreadable": (None, {"json": {"unexpected": True}}),
}
# What a create or start whose answer was lost says, and the tool it names to check with.
LOST_ANSWERS = {
    "eval_run": (
        "The run may have started, but its answer was lost. "
        "Read the eval's runs with eval_get before starting it again.",
        "eval_get",
    ),
    "eval_create": (
        "The eval may have been created, but its answer was lost. "
        "List evals with eval_list before creating it again.",
        "eval_list",
    ),
    "eval_dataset_create": (
        "The dataset may have been created, but its answer was lost. "
        "List datasets with eval_list before creating it again.",
        "eval_list",
    ),
}
# Each refusal's code, and whether the catalogue calls it retryable; any other is REQUEST_INVALID.
CODES = {
    429: ("RATE_LIMIT_EXCEEDED", True),
    500: ("SERVER_ERROR", True),
    503: ("SERVICE_UNAVAILABLE", True),
}
# How every eval route answers a deployment without evals: as a path no route serves.
ROUTE_NOT_FOUND = {
    "type": "https://docs.runpulse.com/errors/route-not-found",
    "title": "Route not found",
    "status": 404,
    "code": "ROUTE_NOT_FOUND",
    "retryable": False,
}
UNAVAILABLE = "Evals aren't available on this deployment."


def _id(kind: str, type: str) -> str:
    return f"{kind}-{uuid.uuid5(uuid.NAMESPACE_URL, f'{kind}/{type}')}"


DATASET = {type: _id("eval-dataset", type) for type in TYPES}
EVAL = {type: _id("eval", type) for type in TYPES}
RUN = {type: _id("eval-run", type) for type in TYPES}
KIND_IDS = {"dataset": DATASET, "eval": EVAL, "run": RUN}
SCHEMA = {"type": "object", "properties": {"total": {"type": "number"}}}
CONFIG = {"parse": {"model": "ultra-2"}, "extract": {"input_schema": SCHEMA}}
DOCUMENTS = {
    "parse": [
        {"file_url": "https://example.com/1.pdf", "ground_truth_url": "https://example.com/1.json"},
        {"file_url": "https://example.com/2.pdf"},
    ],
    "extract": [
        {
            "file_url": f"https://example.com/{n}.pdf",
            "ground_truth_url": f"https://example.com/{n}.json",
        }
        for n in (1, 2)
    ],
}
FAILED_RUN = {
    "type": "https://docs.runpulse.com/errors/no-document-graded",
    "title": "No document was graded",
    "status": 422,
    "detail": "No document could be graded: 2 FILE_DOWNLOAD_FAILED.",
    "code": "NO_DOCUMENT_GRADED",
    "request_id": "req-5d1c0a1e-7d2f-4c53-9c0e-0a4b1f6c2e11",
    "retryable": False,
}


@cache
def _contract() -> dict[str, Any]:
    return yaml.load(CONTRACT.read_text(), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


@cache
def _registry() -> Registry:
    resource = Resource.from_contents(_contract(), default_specification=DRAFT202012)
    return Registry().with_resource("contract", resource)


def _invalid(pointer: str, instance: Any) -> list[str]:
    """What keeps ``instance`` from the contract's schema at ``pointer``."""
    schema = {"$ref": "contract#" + quote(pointer, safe="/~")}
    validator = Draft202012Validator(schema, registry=_registry())
    return [error.message for error in validator.iter_errors(instance)]


def _pointer(*parts: str) -> str:
    return "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in parts)


def _schema(name: str) -> dict[str, Any]:
    return _contract()["components"]["schemas"][name]


@cache
def _operations() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    return tuple(
        (method, path, tuple(path.strip("/").split("/")))
        for path, item in _contract()["paths"].items()
        if path.split("/")[1] == "eval"
        for method in item
        if method in ("get", "post", "delete")
    )


def _operation(request: httpx.Request) -> tuple[str, str, dict[str, str]]:
    """The contract's (method, path) for ``request``, and its path parameters."""
    parts = tuple(request.url.path.strip("/").split("/"))
    found = [
        (
            method,
            path,
            {s[1:-1]: v for s, v in zip(segments, parts, strict=True) if s.startswith("{")},
        )
        for method, path, segments in _operations()
        if method == request.method.lower()
        and len(segments) == len(parts)
        and all(s.startswith("{") or s == v for s, v in zip(segments, parts, strict=True))
    ]
    assert len(found) == 1, f"{request.method} {request.url.path} is no eval operation"
    return found[0]


def _writes(path: str, method: str) -> tuple[str | int, ...]:
    """A create, start or cancel: accepted, refused as the contract documents, refused by a rate
    limit or a fault, its connection failed, or, for a create or start, a reply that leaves it
    unknown."""
    responses = _contract()["paths"][path][method]["responses"]
    refused = (code for code in (400, 402, 404, 409) if str(code) in responses)
    replies = LOST_REPLIES if method == "post" else ()
    return ("ok", *refused, 429, 500, 503, *NOT_SENT, *LOST, *replies)


def _weights(type: str, sent: dict[str, int] | None = None) -> dict[str, int]:
    items = list(_schema(f"{type.title()}Weights")["properties"])
    sent = sent or {items[0]: 100}
    return {item: sent.get(item, 0) for item in items}


def _scores(type: str) -> dict[str, float]:
    return dict.fromkeys(_schema(f"{type.title()}Scores")["properties"], 0.5)


def _problem(status: int) -> tuple[int, dict[str, Any]]:
    code, retryable = CODES.get(status, ("REQUEST_INVALID", False))
    return status, {
        "type": f"https://docs.runpulse.com/errors/{status}",
        "title": f"Refused ({status})",
        "status": status,
        "detail": f"Pulse refused the request ({status}).",
        "code": code,
        "retryable": retryable,
    }


def _dataset(type: str, sent: dict[str, Any] | None = None) -> dict[str, Any]:
    sent = sent or {"name": "Invoices", "documents": DOCUMENTS[type]}
    body = {
        "dataset_id": DATASET[type],
        "name": sent["name"],
        "documents": [
            {"document_id": f"doc-{uuid.uuid4()}", **document} for document in sent["documents"]
        ],
        "created_at": CREATED,
    }
    if type == "extract":
        body |= {
            "parse_config": sent.get("parse_config", CONFIG["parse"]),
            "input_schema": sent.get("input_schema", SCHEMA),
        }
    return body


def _eval(type: str, sent: dict[str, Any] | None = None) -> dict[str, Any]:
    sent = sent or {"name": "Invoices", "dataset_id": DATASET[type]}
    return {
        "eval_id": EVAL[type],
        "name": sent["name"],
        "dataset_id": sent["dataset_id"],
        "weights": _weights(type, sent.get("weights")),
        "created_at": CREATED,
    }


def _status(type: str, status: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "run_id": RUN[type],
        "name": "run",
        "summary": dict.fromkeys(_schema(f"{type.title()}RunSummary")["required"], 1),
        "created_at": CREATED,
        "status": status,
    }
    if status != "processing":
        body["completed_at"] = CREATED
    if status == "failed":
        body["error"] = FAILED_RUN
    return body


def _result(type: str) -> dict[str, Any]:
    jobs = {"parse_id": f"parse-{uuid.uuid4()}"}
    if type == "extract":
        jobs["extract_id"] = f"extract-{uuid.uuid4()}"
    document = {**jobs, "overall": 0.5, "scores": _scores(type)}
    return {
        "run_id": RUN[type],
        "name": "run",
        "eval_id": EVAL[type],
        "created_at": CREATED,
        "completed_at": CREATED,
        "config": CONFIG[type],
        "overall": 0.5,
        "scores": _scores(type),
        "documents": [{"document_id": f"doc-{n}", **document} for n in range(3)],
    }


def _page(key: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {key: entries, "has_more": True, "next_cursor": "cursor-2"}


@dataclass(frozen=True)
class Case:
    tool: str
    args: dict[str, Any]
    # the create, start or cancel: ok, a refusal, or a NOT_SENT, LOST or LOST_REPLIES
    write: str | int = "ok"
    read: str = "ok"  # the other reads but the result's: ok, "fail_once" or "fail"
    fail_at: int = 0  # the read that fails once
    ending: str = "completed"  # the run's status once it ends; "budget": it never does
    result: str | int = "ok"  # the result read: ok or a refusal
    processing_reads: int = 0  # status reads that say processing before the ending
    unavailable: bool = False  # every route answers as to a deployment without evals

    def __str__(self) -> str:
        shown = {k: v for k, v in self.args.items() if k not in ("documents", "config", "id")}
        events = [
            f"{name}={getattr(self, name)}"
            for name in ("write", "read", "fail_at", "ending", "result", "unavailable")
            if getattr(self, name) != Case.__dataclass_fields__[name].default
        ]
        return "-".join([self.tool, *(f"{k}={v}" for k, v in shown.items()), *events])


@dataclass(eq=False)
class Served:
    request: httpx.Request
    method: str
    path: str
    params: dict[str, str]
    status: int | None  # None: the connection dropped
    body: Any = None
    lost: bool = False  # a reply that doesn't say whether the write happened


@dataclass
class EvalApi:
    """The eval routes, failing as ``case`` scripts; ``served`` records each request."""

    case: Case
    served: list[Served] = field(default_factory=list)
    reads: int = 0
    statuses: int = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path, params = _operation(request)
        if method == "post" and self.case.write in LOST_REPLIES:
            status, content = LOST_REPLIES[str(self.case.write)]
            responses = _contract()["paths"][path][method]["responses"]
            status = status or int(next(code for code in responses if code.startswith("2")))
            self.served.append(Served(request, method, path, params, status, lost=True))
            return httpx.Response(status, **content)
        try:
            status, body = self._answer(request, method, path)
        except httpx.TransportError:
            self.served.append(Served(request, method, path, params, None))
            raise
        self.served.append(Served(request, method, path, params, status, body))
        documented = str(status) in _contract()["paths"][path][method]["responses"]
        # 429 isn't in the eval routes' contract, but a rate limit in front of them can answer it.
        pointer = (
            _pointer("paths", path, method, "responses", str(status), "content")
            + "/application~1json/schema"
            if documented
            else _pointer("components", "schemas", "Problem")
        )
        problems = _invalid(pointer, body)
        assert problems == [], f"the stub served {method} {path} {status} off contract"
        return httpx.Response(status, json=body)

    def _answer(self, request: httpx.Request, method: str, path: str) -> tuple[int, Any]:
        case, type = self.case, next((t for t in TYPES if t in path.split("/")), "")
        if case.unavailable:
            return 404, ROUTE_NOT_FOUND
        if method != "get":
            if case.write in NOT_SENT or case.write in LOST:
                failure = {**NOT_SENT, **LOST}[str(case.write)]
                raise failure("The connection failed.", request=request)
            if case.write != "ok":
                return _problem(int(case.write))
            if method == "delete":
                return 200, _status(type, "canceled")
            sent = json.loads(request.content)
            if path.startswith("/eval/dataset/"):
                return 201, _dataset(type, sent)
            if path.startswith("/eval/run/"):
                return 202, {"run_id": RUN[type], "created_at": CREATED}
            return 201, _eval(type, sent)
        if path.endswith("/result"):
            return (200, _result(type)) if case.result == "ok" else _problem(int(case.result))
        index, self.reads = self.reads, self.reads + 1
        if case.read == "fail":
            return _problem(503)
        if case.read == "fail_once" and index == case.fail_at:
            raise httpx.ConnectError("The read failed.", request=request)
        types = [request.url.params["type"]] if "type" in request.url.params else list(TYPES)
        if path == "/eval":
            return 200, _page("evals", [{**_eval(t), "type": t} for t in types])
        if path == "/eval/dataset":
            entries = [
                {"dataset_id": DATASET[t], "type": t, "name": "Invoices", "created_at": CREATED}
                for t in types
            ]
            return 200, _page("datasets", entries)
        if path.startswith("/eval/dataset/"):
            return 200, _dataset(type)
        if path.endswith("/runs"):
            runs = [
                {
                    key: _status(type, status)[key]
                    for key in ("run_id", "name", "status", "created_at")
                }
                for status in ("processing", "completed")
            ]
            runs[1] |= {"overall": 0.5, "completed_at": CREATED}
            return 200, _page("runs", runs)
        if path.startswith("/eval/run/"):
            ended = self.statuses >= case.processing_reads and case.ending != "budget"
            self.statuses += 1
            return 200, _status(type, case.ending if ended else "processing")
        return 200, _eval(type)


def _cases() -> Iterator[Case]:
    for type, what, cursor, read in product(
        (*TYPES, None), ("evals", "datasets"), (None, "c"), READS
    ):
        yield Case("eval_list", {"what": what, "type": type, "cursor": cursor}, read=read)
    for type, kind, include_result, include_documents in product(
        TYPES, KIND_IDS, (True, False), (True, False)
    ):
        args = {
            "type": type,
            "id": KIND_IDS[kind][type],
            "include_result": include_result,
            "include_documents": include_documents,
        }
        if kind == "dataset":
            yield from (Case("eval_get", {"kind": kind, **args}, read=read) for read in READS)
        elif kind == "eval":
            yield Case("eval_get", {"kind": kind, **args})
            yield Case("eval_get", {"kind": kind, **args}, read="fail")
            for fail_at in (0, 1):
                yield Case("eval_get", {"kind": kind, **args}, read="fail_once", fail_at=fail_at)
        else:
            yield from _run_events("eval_get", {"kind": kind, **args}, include_result, (0,))
    for type in TYPES:
        args = {"type": type, "name": "Invoices", "documents": DOCUMENTS[type]}
        if type == "extract":
            args |= {"input_schema": SCHEMA, "parse_config": CONFIG["parse"]}
        for write in _writes(f"/eval/dataset/{type}", "post"):
            yield Case("eval_dataset_create", args, write=write)
        for weights in (None, {next(iter(_weights(type))): 100}):
            args = {"type": type, "name": "Invoices", "dataset_id": DATASET[type]}
            args |= {} if weights is None else {"weights": weights}
            for write in _writes(f"/eval/{type}", "post"):
                yield Case("eval_create", args, write=write)
        for write in _writes(f"/eval/run/{type}/{{run_id}}", "delete"):
            yield Case(
                "eval_cancel", {"type": type, "run_id": RUN[type]}, write=write, ending="canceled"
            )
        for saved, async_ in product((False, True), (False, True)):
            args = {"type": type, "eval_id": EVAL[type], "name": "run", "async_": async_}
            args |= (
                {"config_id": f"{type}-config-{uuid.uuid4()}"}
                if saved
                else {"config": CONFIG[type]}
            )
            for write in _writes(f"/eval/run/{type}", "post")[1:]:
                yield Case("eval_run", args, write=write)
            fail_ats = (0,) if async_ else (0, 1)
            yield from _run_events(
                "eval_run", args, True, fail_ats, processing_reads=int(not async_)
            )


def _run_events(
    tool: str,
    args: dict[str, Any],
    include_result: bool,
    fail_ats: tuple[int, ...],
    processing_reads: int = 0,
) -> Iterator[Case]:
    """A run's events once started: reads, how it ends, and its result read."""
    yield Case(tool, args, read="fail", processing_reads=processing_reads)
    for read, fail_at in [("ok", 0), *(("fail_once", fail_at) for fail_at in fail_ats)]:
        for ending in ENDINGS:
            results = RESULTS if ending == "completed" and include_result else ("ok",)
            for result in results:
                yield Case(
                    tool,
                    args,
                    read=read,
                    fail_at=fail_at,
                    ending=ending,
                    result=result,
                    processing_reads=processing_reads,
                )


CASES = list(_cases())


def _first_cases() -> list[Case]:
    """The first case of each eval tool and type."""
    first: dict[tuple[str, Any], Case] = {}
    for case in CASES:
        first.setdefault((case.tool, case.args.get("type")), case)
    return list(first.values())


FIRST_CASES = _first_cases()
# One call of each eval tool and type, every route answering as to a deployment without evals.
UNAVAILABLE_CASES = [Case(case.tool, case.args, unavailable=True) for case in FIRST_CASES]
# Other refusals, each served to every request: status, response and the message the agent gets.
OTHER_REFUSALS: dict[str, tuple[int, dict[str, Any], str]] = {
    "404-resource-not-found": (
        404,
        {"json": {**_problem(404)[1], "code": "RESOURCE_NOT_FOUND", "detail": "No such id."}},
        "No such id.",
    ),
    "404-plain-text": (404, {"text": "Not Found"}, "Not Found"),
    "403-route-not-found": (
        403,
        {"json": {**_problem(403)[1], "code": "ROUTE_NOT_FOUND", "detail": "Not for this key."}},
        "Not for this key.",
    ),
}
# Each tool that creates, starts or cancels, the SDK client it sends with, and its method's prefix.
SDK_WRITES: dict[str, tuple[type, str]] = {
    "eval_dataset_create": (AsyncDatasetClient, "create_"),
    "eval_create": (AsyncEvalClient, "create_"),
    "eval_run": (AsyncRunClient, "run_"),
    "eval_cancel": (AsyncRunClient, "cancel_"),
}
# A call of each of them, of each type, that succeeds.
WRITE_CASES = [
    next(
        case
        for case in CASES
        if (case.tool, case.args["type"]) == (tool, type)
        and (case.write, case.read, case.result) == ("ok", "ok", "ok")
        and case.ending in ("completed", "canceled")
    )
    for tool in SDK_WRITES
    for type in TYPES
]


def _values(node: Any, keys: tuple[str, ...]) -> Iterator[Any]:
    """Every value under any of ``keys``, at any depth."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in keys:
                yield value
            yield from _values(value, keys)
    elif isinstance(node, list):
        for value in node:
            yield from _values(value, keys)


def _has_key(node: Any, key: str) -> bool:
    return any(True for _ in _values(node, (key,)))


async def _call(mcp: Any, tool: str, args: dict[str, Any]) -> tuple[Any, str]:
    async with create_connected_server_and_client_session(mcp) as session:
        response = await session.call_tool(tool, args)
    text = next(block.text for block in response.content if isinstance(block, TextContent))
    return response, text


def _check(
    case: Case, tool: str, args: dict[str, Any], response: Any, text: str, served: list[Served]
) -> dict[str, Any]:
    """Assert G1 to G5 of one call that was ``served`` as listed; return its answer."""
    answer = json.loads(text)
    # eval_run returns whole the result it read; eval_get counts documents unless asked.
    include_documents = args.get("include_documents", tool == "eval_run")
    delivered = [s for s in served if s.status is not None and s.status < 300 and not s.lost]
    runs = [s for s in delivered if "summary" in s.body]  # run statuses, read or canceled
    last_status = runs[-1].body["status"] if runs else None

    # G2: a JSON dict, flagged with an error string exactly when something failed.
    assert isinstance(answer, dict) and len(response.content) == 1
    failed = len(delivered) < len(served) or last_status == "failed"
    assert response.isError is failed and ("error" in answer) is failed, answer
    if failed:
        assert response.structuredContent == answer
        assert isinstance(answer["error"], str) and answer["error"] and "Traceback" not in text
    if last_status == "failed":
        assert answer["error"] == FAILED_RUN["detail"]
        problem = {"error_code": "code", "request_id": "request_id", "retryable": "retryable"}
        assert {key: answer[key] for key in problem} == {
            key: FAILED_RUN[field] for key, field in problem.items()
        }
    # A refusal's own message reaches the agent; only a deployment without evals is told
    # something else.
    last = served[-1] if served else None
    refused = last if last and (last.status or 0) >= 400 and not last.lost else None
    if refused is not None and not case.unavailable:
        assert answer["error"] == refused.body["detail"], answer
    # A create or start whose answer was lost says so, with what to check it with; one whose
    # connection was never made has nothing to check and keeps its plain error.
    lost = (case.write in LOST or case.write in LOST_REPLIES) and tool in LOST_ANSWERS
    if lost:
        message, check_with = LOST_ANSWERS[tool]
        about = {"eval_id": args["eval_id"]} if tool == "eval_run" else {}
        assert answer == {**about, "poll_with": check_with, "error": message}
    elif case.write in NOT_SENT and tool in LOST_ANSWERS:
        assert list(answer) == ["error"]
    if case.unavailable:
        assert answer["error"] == UNAVAILABLE and len(served) == 1
    assert answer.get("poll_with", "eval_get") == (LOST_ANSWERS[tool][1] if lost else "eval_get")

    # G1: every id the server issued, and the one the call is about, is in the answer.
    asked = {args[key] for key in ("id", "run_id") if key in args}
    issued = {value for s in delivered for value in _values(s.body, ID_FIELDS)}
    assert issued | asked <= set(_values(answer, ID_FIELDS)), answer
    # It names eval_get to read on with whenever reading again can help.
    retryable = any(
        s.status is None or s.lost or s.status >= 400 and s.body["retryable"] for s in served
    )
    retryable = retryable and any(k in answer for k in ID_FIELDS)
    unended = tool == "eval_run" and (args["async_"] or last_status == "processing")
    assert ("poll_with" in answer) is (lost or (retryable if failed else unended)), answer

    # G3: the result is read once at most, and only after a completed status.
    reads = [n for n, s in enumerate(served) if s.path.endswith("/result")]
    assert len(reads) <= 1
    if reads:
        before = [s.body["status"] for s in served[: reads[0]] if s in runs]
        assert before[-1:] == ["completed"] and args.get("include_result", True)

    # G4: one create, start or cancel at most.
    assert sum(s.method != "get" for s in served) <= 1

    # G5: contract operations of this type, each body valid and carrying the arguments sent.
    type: str = case.args.get("type") or ""
    for s in served:
        assert s.request.headers["pulse-version"] == "2"
        assert not {t for t in TYPES if t != type} & set(s.path.split("/"))
        for name, given in s.params.items():
            assert given == KIND_IDS[name.removesuffix("_id")][type]
        if s.path in ("/eval", "/eval/dataset") or s.path.endswith("/runs"):
            assert s.request.url.params["limit"] == "50"
        parameters = _contract()["paths"][s.path][s.method].get("parameters", [])
        for n, parameter in enumerate(parameters):
            if parameter["in"] == "query" and parameter["name"] in s.request.url.params:
                value: Any = s.request.url.params[parameter["name"]]
                value = int(value) if parameter["schema"].get("type") == "integer" else value
                pointer = _pointer("paths", s.path, s.method, "parameters", str(n), "schema")
                assert _invalid(pointer, value) == []
        if s.method == "post":
            body = json.loads(s.request.content)
            pointer = _pointer("paths", s.path, "post", "requestBody", "content")
            assert _invalid(pointer + "/application~1json/schema", body) == [], body
            assert body == {
                key: value for key, value in args.items() if key not in ("type", "async_")
            }

    # A long list is counted unless asked for, and the rest of what was served passes through.
    lists = any("documents" in s.body for s in delivered)
    assert _has_key(answer, "documents") is (include_documents and lists)
    assert _has_key(answer, "document_count") is (lists and not include_documents)
    for s in delivered:
        if s.path.endswith("/runs"):
            # The 50 newest runs; no has_more, as the tool has no cursor to follow it with.
            assert answer["runs"] == s.body["runs"] and "has_more" not in answer
        elif s in runs[:-1]:
            continue  # an earlier status the last one replaced
        else:
            shown = answer["result"] if s.path.endswith("/result") else answer
            kept = {
                key: value for key, value in s.body.items() if key not in ("documents", "error")
            }
            assert {key: shown.get(key) for key in kept} == kept
    return answer


@pytest.fixture(scope="module")
def mcp() -> Any:
    return create_mcp()


def _serve(monkeypatch: pytest.MonkeyPatch, api: EvalApi) -> None:
    """The eval tools' client, answered by ``api``."""
    budget = 0 if api.case.ending == "budget" else 30
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, MCP_JOB_INLINE_BUDGET_SECONDS=budget, MCP_POLL_INTERVAL_SECONDS=0
    )
    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        evals_mod,
        "PulseClient",
        lambda key: PulseClient(key, settings=settings, transport=httpx.MockTransport(api)),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=str)
async def test_every_eval_call_keeps_the_guarantees(monkeypatch, mcp, case):
    api = EvalApi(case)
    _serve(monkeypatch, api)
    args = {key: value for key, value in case.args.items() if key != "kind"}
    response, text = await _call(mcp, case.tool, args)
    answer = _check(case, case.tool, args, response, text, api.served)
    if "poll_with" not in answer:
        return
    first = len(api.served)
    follow_up = (
        {
            "what": "datasets" if case.tool == "eval_dataset_create" else "evals",
            "type": args["type"],
        }
        if answer["poll_with"] == "eval_list"
        else {
            "type": args["type"],
            "id": next(answer[key] for key in reversed(ID_FIELDS) if key in answer),
        }
    )
    response, text = await _call(mcp, answer["poll_with"], follow_up)
    _check(case, answer["poll_with"], follow_up, response, text, api.served[first:])
    assert sum(s.method != "get" for s in api.served) <= 1  # G4 across both calls


@pytest.mark.asyncio
@pytest.mark.parametrize("case", UNAVAILABLE_CASES, ids=str)
async def test_a_deployment_without_evals_is_told_so(monkeypatch, mcp, case):
    api = EvalApi(case)
    _serve(monkeypatch, api)
    args = {key: value for key, value in case.args.items() if key != "kind"}
    response, text = await _call(mcp, case.tool, args)
    answer = _check(case, case.tool, args, response, text, api.served)
    assert answer["error"] == UNAVAILABLE and "poll_with" not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", OTHER_REFUSALS)
@pytest.mark.parametrize("case", FIRST_CASES, ids=str)
async def test_any_other_refusal_keeps_its_own_message(monkeypatch, mcp, case, refusal):
    status, content, message = OTHER_REFUSALS[refusal]
    served: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        served.append(request)
        return httpx.Response(status, **content)

    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        evals_mod,
        "PulseClient",
        lambda key: PulseClient(key, transport=httpx.MockTransport(refuse)),
    )
    args = {key: value for key, value in case.args.items() if key != "kind"}
    if refusal == "404-resource-not-found" and case.tool in ("eval_get", "eval_cancel"):
        other = "extract" if case.args["type"] == "parse" else "parse"
        message += f" If its type is {other}, call again with type={other}."
    response, _ = await _call(mcp, case.tool, args)
    assert response.isError and response.structuredContent["error"] == message
    assert len(served) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", WRITE_CASES, ids=str)
async def test_every_create_start_and_cancel_is_sent_not_to_be_retried(monkeypatch, mcp, case):
    client, prefix = SDK_WRITES[case.tool]
    name = prefix + case.args["type"]
    method = getattr(client, name)
    options: list[Any] = []

    async def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        options.append(kwargs.get("request_options"))
        return await method(self, *args, **kwargs)

    monkeypatch.setattr(client, name, spy)
    api = EvalApi(case)
    _serve(monkeypatch, api)
    args = {key: value for key, value in case.args.items() if key != "kind"}
    response, _ = await _call(mcp, case.tool, args)
    assert not response.isError
    assert options == [{"max_retries": 0}]


def test_the_matrix_covers_every_eval_tool_type_and_event():
    every = {(tool, type) for tool in TOOLS if tool.startswith("eval_") for type in TYPES}
    assert {(case.tool, case.args.get("type")) for case in CASES} >= every
    assert {(case.tool, case.args.get("type")) for case in UNAVAILABLE_CASES} >= every
    events = {
        (name, getattr(case, name))
        for case in CASES
        for name in ("write", "read", "ending", "result")
    }
    assert events >= {
        *(
            ("write", w)
            for w in ("ok", 400, 402, 404, 409, 429, 500, 503, *NOT_SENT, *LOST, *LOST_REPLIES)
        ),
        *(("read", r) for r in READS),
        *(("ending", e) for e in ENDINGS),
        *(("result", r) for r in RESULTS),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("local_mode", [False, True])
async def test_the_tool_list_has_fourteen_tools_and_says_which_spend_credits(local_mode):
    async with create_connected_server_and_client_session(
        create_mcp(local_mode=local_mode)
    ) as session:
        tools = (await session.list_tools()).tools
    assert sorted(tool.name for tool in tools) == sorted(TOOLS)
    assert all(tool.description and tool.description.strip() for tool in tools)
    for tool in tools:
        description = tool.description or ""
        sentences = re.split(r"(?<=\.)\s+", " ".join(description.split()))
        assert len([s for s in sentences if "credit" in s.lower()]) == (tool.name in BILLABLE)


@pytest.mark.asyncio
async def test_eval_create_names_every_rubric_item_of_both_types(mcp):
    async with create_connected_server_and_client_session(mcp) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
    named = set(re.findall(r"[a-z_]+", tools["eval_create"].description or ""))
    assert {item for type in TYPES for item in _weights(type)} <= named


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,args,error",
    [
        ("eval_get", {"type": "parse", "id": "parse-1"}, "eval-dataset-"),
        (
            "eval_dataset_create",
            {"type": "parse", "name": "n", "documents": DOCUMENTS["parse"], "input_schema": SCHEMA},
            "extract datasets only",
        ),
        (
            "eval_dataset_create",
            {
                "type": "extract",
                "name": "n",
                "documents": DOCUMENTS["extract"],
                "input_schema": SCHEMA,
            },
            "needs input_schema and parse_config",
        ),
        (
            "eval_run",
            {"type": "parse", "eval_id": EVAL["parse"], "name": "r"},
            "config or config_id",
        ),
        (
            "eval_run",
            {
                "type": "parse",
                "eval_id": EVAL["parse"],
                "name": "r",
                "config": CONFIG["parse"],
                "config_id": "c",
            },
            "config or config_id",
        ),
    ],
)
async def test_unusable_arguments_send_nothing(monkeypatch, mcp, tool, args, error):
    api = EvalApi(Case(tool, args))
    monkeypatch.setenv("PULSE_API_KEY", "test-key")
    monkeypatch.setattr(
        evals_mod, "PulseClient", lambda key: PulseClient(key, transport=httpx.MockTransport(api))
    )
    response, _ = await _call(mcp, tool, args)
    assert response.isError and error in response.structuredContent["error"]
    assert api.served == []
