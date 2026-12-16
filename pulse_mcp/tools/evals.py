"""Eval tools: datasets, evals and their runs, for parse and extract alike."""

from __future__ import annotations

from typing import Any, Literal, NotRequired

import httpx
from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations
from pulse.core.api_error import ApiError
from pulse.core.parse_error import ParsingError
from pulse.requests.extract_config import ExtractConfigParams
from pulse.requests.parse_config import ParseConfigParams
from typing_extensions import TypedDict

from pulse_mcp.auth import get_caller_api_key
from pulse_mcp.errors import PulseEngineError, ToolInputError
from pulse_mcp.pulse_client import PulseClient
from pulse_mcp.status import is_failed
from pulse_mcp.tools._common import (
    SDKConfig,
    config_kwargs,
    make_progress_callback,
    surface_errors,
)

EvalType = Literal["parse", "extract"]
# The API's page when only a cursor is sent, so every page holds the same number.
_PAGE = 50
# eval-… also begins the other two, so it is tried last.
_ID_FIELDS = (("eval-dataset-", "dataset_id"), ("eval-run-", "run_id"), ("eval-", "eval_id"))
# Failures before the connection was made: the request never reached Pulse.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
RUN_LOST = (
    "The run may have started, but its answer was lost. "
    "Read the eval's runs with eval_get before starting it again."
)
EVAL_LOST = (
    "The eval may have been created, but its answer was lost. "
    "List evals with eval_list before creating it again."
)
DATASET_LOST = (
    "The dataset may have been created, but its answer was lost. "
    "List datasets with eval_list before creating it again."
)


class EvalDocument(TypedDict):
    file_url: str
    ground_truth_url: NotRequired[str]


def _id_field(value: str) -> str:
    for prefix, field in _ID_FIELDS:
        if value.startswith(prefix):
            return field
    raise ToolInputError("Use an id an eval tool returned: eval-dataset-…, eval-… or eval-run-….")


def _counted(answer: dict, include_documents: bool) -> dict:
    """``answer`` with its documents replaced by their count unless they were asked for."""
    documents = answer.get("documents")
    if include_documents or not isinstance(documents, list):
        return answer
    rest = {key: value for key, value in answer.items() if key != "documents"}
    return {**rest, "document_count": len(documents)}


def _answer_lost(exc: PulseEngineError) -> bool:
    """Whether a create or start may have happened though nothing says so: its connection failed
    once the request may have reached Pulse, a 2xx answer couldn't be read, or a 502 or 504 came
    with no code. A problem Pulse answers with carries a code, and Pulse undoes the work before it
    sends one; a 502 or 504 without one came from in front of Pulse, and can follow a request
    Pulse took."""
    cause = exc.__cause__
    if isinstance(cause, httpx.TransportError):
        return not isinstance(cause, _NOT_SENT)
    if isinstance(cause, ParsingError):
        return True
    if isinstance(cause, ApiError):
        status = cause.status_code or 0
        return 200 <= status < 300 or (status in (502, 504) and exc.code is None)
    return False


async def _sent_once(
    client: PulseClient, method: str, lost: str, job: dict, *, check_with: str, **kwargs: Any
) -> dict:
    """A create or start. If its answer is lost once the request may have reached Pulse
    (``_answer_lost``), the error says ``lost``, carries ``job`` and names ``check_with``, the tool
    that shows whether it happened, so it isn't sent again blind. A connection never made, and a
    refusal, keep their own error."""
    try:
        return await client.call_eval(method, **kwargs)
    except PulseEngineError as exc:
        if not _answer_lost(exc):
            raise
        # Not retryable, as sending it again could do it twice, so surface_errors keeps check_with.
        unanswered = PulseEngineError(exc.status_code, engine_message=lost, retryable=False)
        unanswered.attach_job({**job, "poll_with": check_with})
        raise unanswered from exc


def _checked(status: dict, run_id: str) -> dict:
    """A run's status; a failed run's problem becomes the error message, with its code, its
    request id and whether it is retryable kept beside it."""
    status = {**status, "run_id": run_id}
    if not is_failed(status.get("status")):
        return status
    problem = status.pop("error", None)
    problem = problem if isinstance(problem, dict) else {}
    for name, key in (
        ("error_code", "code"),
        ("request_id", "request_id"),
        ("retryable", "retryable"),
    ):
        if problem.get(key) is not None:
            status[name] = problem[key]
    exc = PulseEngineError(
        problem.get("status") or 500,
        code=problem.get("code"),
        engine_message=problem.get("detail") or problem.get("title") or "The run failed.",
        retryable=False,
    )
    exc.attach_job(status)
    raise exc


def _other_type(exc: PulseEngineError, type: EvalType) -> PulseEngineError:
    """``exc``, naming the type to try when its id wasn't found: an id carries no type, and one of
    the other type reads as not found."""
    if (exc.status_code, exc.code) != (404, "RESOURCE_NOT_FOUND"):
        return exc
    other = "extract" if type == "parse" else "parse"
    hinted = PulseEngineError(
        404,
        code=exc.code,
        engine_message=f"{exc} If its type is {other}, call again with type={other}.",
        retryable=False,
    )
    hinted.__cause__ = exc.__cause__
    return hinted


async def _run_answer(
    client: PulseClient,
    type: EvalType,
    run_id: str,
    status: dict,
    *,
    include_result: bool = True,
    include_documents: bool = False,
) -> dict:
    """A run's status with, once it has completed, its result: read once, as it may be deleted."""
    status = _checked(status, run_id)
    if status.get("status") != "completed" or not include_result:
        return status
    try:
        result = await client.call_eval(f"run.get_{type}_result", run_id)
    except PulseEngineError as exc:
        exc.attach_job(status)
        raise
    return {**status, "result": _counted(result, include_documents)}


def register(mcp) -> None:
    @mcp.tool(
        title="List Evals",
        annotations=ToolAnnotations(
            title="List Evals",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @surface_errors(poll_with="eval_get")
    async def eval_list(
        what: Literal["evals", "datasets"] = "evals",
        type: EvalType | None = None,
        cursor: str | None = None,
    ) -> dict:
        """List evals or eval datasets, newest first, 50 to a page.

        type keeps one kind, parse or extract; leave it out for both. While has_more is
        true, pass next_cursor as cursor for the next page. Read one with eval_get.
        """
        method = "list" if what == "evals" else "dataset.list"
        async with PulseClient(get_caller_api_key()) as client:
            return await client.call_eval(method, limit=_PAGE, cursor=cursor, type=type)

    @mcp.tool(
        title="Get Eval, Dataset or Run",
        annotations=ToolAnnotations(
            title="Get Eval, Dataset or Run",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @surface_errors(poll_with="eval_get")
    async def eval_get(
        type: EvalType,
        id: str,
        include_result: bool = True,
        include_documents: bool = False,
    ) -> dict:
        """Read a dataset, an eval or a run by its id, of the given type.

        An eval-dataset-… id returns the dataset. An eval-… id returns the eval and its
        50 newest runs, each with its overall score, to compare the configs they tested.
        An eval-run-… id returns the run's status and, once completed, its result: the
        overall score, each rubric item's and each document's. Set include_result=false to
        read the status only: some organizations delete a run's result on first read.
        Documents are counted; set include_documents=true to list them, which is the only
        way to keep them where a result is deleted on first read.
        """
        field = _id_field(id)
        async with PulseClient(get_caller_api_key()) as client:
            found: dict = {}
            try:
                if field == "dataset_id":
                    found = await client.call_eval(f"dataset.get_{type}", id)
                    return _counted(found, include_documents)
                if field == "eval_id":
                    found = await client.call_eval(f"get_{type}", id)
                    runs = await client.call_eval(f"list_{type}_runs", id, limit=_PAGE)
                    return {**found, "runs": runs["runs"]}
                status = await client.call_eval(f"run.get_{type}", id)
            except PulseEngineError as exc:
                exc = _other_type(exc, type)
                exc.attach_job({**found, field: id})
                raise exc from exc.__cause__
            return await _run_answer(
                client,
                type,
                id,
                status,
                include_result=include_result,
                include_documents=include_documents,
            )

    @mcp.tool(
        title="Create Eval Dataset",
        annotations=ToolAnnotations(
            title="Create Eval Dataset",
            readOnlyHint=False,
            destructiveHint=False,
            openWorldHint=False,
        ),
    )
    @surface_errors(poll_with="eval_get")
    async def eval_dataset_create(
        type: EvalType,
        name: str,
        documents: SDKConfig[list[EvalDocument]],
        input_schema: dict[str, Any] | None = None,
        parse_config: SDKConfig[ParseConfigParams] | None = None,
    ) -> dict:
        """Create an eval dataset: documents, each a file_url and its ground_truth_url.

        Both are links Pulse can download when a run reads them; nothing is fetched or
        charged here. A parse document that is a PDF or an image may leave out its ground
        truth: Pulse makes one the first time a run needs it. Any other file needs its
        ground truth. An extract dataset needs every ground truth, the input_schema they
        fill and the parse_config that parses the documents. A dataset can't be changed;
        create an eval on it with eval_create.
        """
        kwargs: dict[str, Any] = {}
        if type == "extract":
            if input_schema is None or parse_config is None:
                raise ToolInputError("An extract dataset needs input_schema and parse_config.")
            kwargs = {"input_schema": input_schema, "parse_config": parse_config}
        elif input_schema is not None or parse_config is not None:
            raise ToolInputError("input_schema and parse_config are for extract datasets only.")
        async with PulseClient(get_caller_api_key()) as client:
            dataset = await _sent_once(
                client,
                f"dataset.create_{type}",
                DATASET_LOST,
                {},
                check_with="eval_list",
                name=name,
                documents=documents,
                **kwargs,
            )
        return _counted(dataset, include_documents=False)

    @mcp.tool(
        title="Create Eval",
        annotations=ToolAnnotations(
            title="Create Eval", readOnlyHint=False, destructiveHint=False, openWorldHint=False
        ),
    )
    @surface_errors(poll_with="eval_get")
    async def eval_create(
        type: EvalType,
        name: str,
        dataset_id: str,
        weights: dict[str, int] | None = None,
    ) -> dict:
        """Create an eval on a dataset of the same type. It runs nothing; start runs with eval_run.

        weights sets how much each rubric item counts in a document's overall score:
        whole numbers that add up to exactly 100, for the items you name and 0 for the rest.
        A parse eval's items are words, layout, tables, structure, text_styles, formulas,
        numbers, checkboxes and paragraphs; an extract eval's is field_accuracy. Leave
        weights out for the defaults; the answer gives every item's weight. An eval can't
        be changed.
        """
        kwargs = {} if weights is None else {"weights": weights}
        async with PulseClient(get_caller_api_key()) as client:
            return await _sent_once(
                client,
                f"create_{type}",
                EVAL_LOST,
                {},
                check_with="eval_list",
                name=name,
                dataset_id=dataset_id,
                **kwargs,
            )

    @mcp.tool(
        title="Run Eval",
        annotations=ToolAnnotations(
            title="Run Eval", readOnlyHint=False, destructiveHint=False, openWorldHint=False
        ),
    )
    @surface_errors(poll_with="eval_get")
    async def eval_run(
        type: EvalType,
        eval_id: str,
        name: str,
        config: SDKConfig[ParseConfigParams] | SDKConfig[ExtractConfigParams] | None = None,
        config_id: str | None = None,
        async_: bool = False,
        ctx: Context | None = None,
    ) -> dict:
        """Run an eval with one config and return its result: the overall score, each rubric item's and each document's.

        Supply exactly one of config or config_id, as the parse or extract tool takes
        them; an extract config's input_schema may differ from the dataset's only in
        descriptions, titles, examples and comments. A parse run parses every document on
        every run; an extract run extracts every document on every run and parses only
        those its dataset has no parse of yet, or every document where your organization
        keeps no data. Both use credits, and so does each ground truth Pulse makes for a parse
        document that has none, the first time a run needs it.
        async_=true returns immediately; otherwise poll within the inline budget, then
        continue with eval_get using the run_id. Where results are deleted on first read,
        poll with eval_get(include_result=false) and read the completed run once with
        eval_get(include_documents=true).
        """
        kwargs = config_kwargs(config, config_id)
        async with PulseClient(get_caller_api_key()) as client:
            started = await _sent_once(
                client,
                f"run.run_{type}",
                RUN_LOST,
                {"eval_id": eval_id},
                check_with="eval_get",
                name=name,
                eval_id=eval_id,
                **kwargs,
            )
            run_id = started["run_id"]
            if async_:
                return {**started, "poll_with": "eval_get"}
            try:
                status, timed_out = await client.wait_for(
                    lambda: client.call_eval(f"run.get_{type}", run_id),
                    on_progress=make_progress_callback(ctx, "eval run"),
                )
            except PulseEngineError as exc:
                exc.attach_job(started)
                raise
            if timed_out:
                return {**status, "run_id": run_id, "poll_with": "eval_get"}
            # What is read here is returned whole: this may be the only read there is.
            return await _run_answer(client, type, run_id, status, include_documents=True)

    @mcp.tool(
        title="Cancel Eval Run",
        annotations=ToolAnnotations(
            title="Cancel Eval Run",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @surface_errors(poll_with="eval_get")
    async def eval_cancel(type: EvalType, run_id: str) -> dict:
        """Cancel a run that hasn't ended and return its status. A parse run's parses and an extract run's extractions stop; an extract dataset's parses carry on and are kept for later runs, except where your organization keeps no data, where they stop too. A canceled run has no result."""
        async with PulseClient(get_caller_api_key()) as client:
            try:
                status = await client.call_eval(f"run.cancel_{type}", run_id)
            except PulseEngineError as exc:
                exc = _other_type(exc, type)
                exc.attach_job({"run_id": run_id})
                raise exc from exc.__cause__
        return _checked(status, run_id)
