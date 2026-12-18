import asyncio
import sys
import warnings
from functools import wraps
from threading import Lock
from typing import Any
from weakref import WeakSet

import ciso8601
import json
import logging
import uuid
from collections import namedtuple
from enum import Enum
from pprint import pformat

import httpx2
from urllib import parse

from pinotdb import exceptions
from pinotdb.native import NativeQueryResult, decode_query_response

logger = logging.getLogger(__name__)

_QUERY_STATS_EXCLUDED_FIELDS = frozenset({
    "resultTable",
    "exceptions",
    "traceInfo",
    "selectionResults",
    "aggregationResults",
})

# A Pinot broker sends at most one Content-Encoding, so refuse anything more
# before a decoder is built or the body is read. httpx2 already caps the chain
# at 5, but a session made with the original httpx (through at least 0.29.0)
# decodes every listed coding without a bound (CVE-2026-142228,
# CVE-2026-142229).
MAX_CONTENT_CODINGS = 1

# Bound at import so a later swap of httpx2.Client / httpx2.AsyncClient (by
# instrumentation or test patches) can't break or bypass the isinstance checks.
_HTTPX_CLIENT = httpx2.Client
_HTTPX_ASYNC_CLIENT = httpx2.AsyncClient

_LEGACY_SESSION_WARNING = (
    "Passing a session created with the httpx package is deprecated and will "
    "stop working in a future pinotdb release; create it with httpx2 instead "
    "(httpx2.Client or httpx2.AsyncClient)."
)


def _session_kind(session):
    """Tell an httpx2 or legacy httpx client apart from anything else.

    Returns ``(is_async, is_legacy)``, or ``None`` for an unknown object.
    A caller can only hand over an httpx client after importing httpx, so it
    is looked up in ``sys.modules`` rather than imported (or depended on).
    """
    if isinstance(session, _HTTPX_ASYNC_CLIENT):
        return True, False
    if isinstance(session, _HTTPX_CLIENT):
        return False, False
    legacy = sys.modules.get("httpx")
    if legacy is None or legacy is httpx2:
        return None
    for is_async, name in ((True, "AsyncClient"), (False, "Client")):
        cls = getattr(legacy, name, None)
        if isinstance(cls, type) and isinstance(session, cls):
            return is_async, True
    return None


def _verify_session(session, is_async):
    kind = _session_kind(session)
    assert kind is not None and kind[0] == is_async, (
        f"Unsupported session {type(session).__name__}; expected "
        f"httpx2.{'AsyncClient' if is_async else 'Client'}."
    )
    if kind[1]:
        warnings.warn(_LEGACY_SESSION_WARNING, FutureWarning, stacklevel=4)


def _portable_timeout(timeout):
    """Turn an httpx.Timeout or httpx2.Timeout into a plain tuple.

    Neither library accepts the other's Timeout class, but both accept a
    (connect, read, write, pool) tuple; numbers and None pass through as is.
    """
    try:
        return (timeout.connect, timeout.read, timeout.write, timeout.pool)
    except AttributeError:
        return timeout


def _check_content_encoding(response):
    codings = [
        value.strip()
        for value in response.headers.get_list(
            "content-encoding", split_commas=True)
        if value.strip()
    ]
    if len(codings) > MAX_CONTENT_CODINGS:
        raise exceptions.OperationalError(
            f"Refusing Pinot response with {len(codings)} stacked "
            f"Content-Encoding values; at most {MAX_CONTENT_CODINGS} "
            "is allowed."
        )


async def _acheck_content_encoding(response):
    _check_content_encoding(response)


def _install_response_guard(session):
    """Add the Content-Encoding check to a session's response hooks, once."""
    kind = _session_kind(session)
    if kind is None:
        return
    hook = _acheck_content_encoding if kind[0] else _check_content_encoding
    hooks = session.event_hooks["response"]
    if hook not in hooks:
        hooks.append(hook)


class Type(Enum):
    STRING = 1
    NUMBER = 2
    BOOLEAN = 3
    TIMESTAMP = 4
    JSON = 5


def connect(*args, **kwargs):
    """
    Constructor for creating a connection to the database.

        >>> conn = connect('localhost', 8099)
        >>> curs = conn.cursor()

    """
    return Connection(*args, **kwargs)


def connect_async(*args, **kwargs):
    """
    Constructor for creating a connection to the database.

        >>> conn = connect_async('localhost', 8099)
        >>> curs = conn.cursor()

    """
    return AsyncConnection(*args, **kwargs)


def check_closed(f):
    """Decorator that checks if connection/cursor is closed."""

    @wraps(f)
    def g(self, *args, **kwargs):
        if self.closed:
            raise exceptions.Error(f"{self.__class__.__name__} already closed")
        return f(self, *args, **kwargs)

    return g


def check_result(f):
    """Decorator that checks if the cursor has results from `execute`."""

    @wraps(f)
    def g(self, *args, **kwargs):
        if self._results is None:
            raise exceptions.Error("Called before `execute`")
        return f(self, *args, **kwargs)

    return g


def get_description_from_types(column_names, types):
    return [
        (
            name,  # name
            tc.code,  # type_code
            None,  # [display_size]
            None,  # [internal_size]
            None,  # [precision]
            None,  # [scale]
            None,  # [null_ok]
        )
        for name, tc in zip(column_names, types)
    ]


def get_columns_and_types(column_names, types):
    return [
        {
            'name': name,
            'type': type
        }
        for name, type in zip(column_names, types)
    ]


def get_query_stats(payload):
    """Return scalar top-level broker query stats from a Pinot response."""
    return {
        key: value for key, value in payload.items()
        if key not in _QUERY_STATS_EXCLUDED_FIELDS
        and not isinstance(value, (dict, list))
    }


def get_query_statistics(payload):
    """Return broker query statistics, including nested stage statistics."""
    return {
        key: value for key, value in payload.items()
        if key not in _QUERY_STATS_EXCLUDED_FIELDS
    }


TypeCodeAndValue = namedtuple(
    "TypeCodeAndValue", ["code", "is_iterable", "needs_conversion"]
)


def get_types_from_column_data_types(column_data_types):
    types = [None] * len(column_data_types)
    for column_index, column_data_type in enumerate(column_data_types):
        data_type = column_data_type.split("_")[0]
        is_iterable = "_ARRAY" in column_data_type
        if (
            data_type == "INT"
            or data_type == "LONG"
            or data_type == "FLOAT"
            or data_type == "DOUBLE"
        ):
            types[column_index] = TypeCodeAndValue(
                Type.NUMBER, is_iterable, False)
        elif data_type == "STRING" or data_type == "BYTES":
            types[column_index] = TypeCodeAndValue(
                Type.STRING, is_iterable, False)
        elif data_type == "BOOLEAN":
            types[column_index] = TypeCodeAndValue(
                Type.BOOLEAN, is_iterable, False)
        elif data_type == "TIMESTAMP":
            types[column_index] = TypeCodeAndValue(
                Type.TIMESTAMP, is_iterable, True)
        elif data_type == "JSON":
            types[column_index] = TypeCodeAndValue(
                Type.JSON, is_iterable, True)
        else:
            types[column_index] = TypeCodeAndValue(
                Type.STRING, is_iterable, True)
    return types


class Connection:
    """Connection to a Pinot database."""

    def __init__(self, *args, **kwargs):
        self._debug = kwargs.get("debug", False)
        self._args = args
        self._kwargs = kwargs
        self.closed = False
        self.use_multistage_engine = kwargs.get('use_multistage_engine', False)
        self.query_options = kwargs.get('query_options', None)
        self.cursors = WeakSet()
        self._lock = Lock()
        self.session = kwargs.get('session')
        self.is_session_external = False
        if self.session:
            self.verify_session()
            self.is_session_external = True

    def verify_session(self):
        if self.session:
            _verify_session(self.session, is_async=False)

    @check_closed
    def close(self):
        """Close the connection now."""
        for cursor in self._close_cursors():
            try:
                cursor.close()
            except exceptions.Error:
                pass  # already closed
        # if we're managing the HTTP session, attempt to close it
        if not self.is_session_external and self.session:
            self.session.close()

    def _close_cursors(self):
        with self._lock:
            if self.closed:
                raise exceptions.Error(
                    f"{self.__class__.__name__} already closed")
            self.closed = True
            return list(self.cursors)

    @check_closed
    def commit(self):
        """
        Commit any pending transaction to the database.

        Not supported.
        """
        pass

    def cursor(self):
        """Return a new Cursor Object using the connection."""
        with self._lock:
            return self._cursor()

    @check_closed
    def _cursor(self):
        if not self.session or self.session.is_closed:
            self.session = httpx2.Client(
                verify=self._kwargs.get('verify_ssl'),
                timeout=(
                    float(self._kwargs.get('timeout'))
                    if self._kwargs.get('timeout')
                    else None
                ),
            )
            self.is_session_external = False

        self._kwargs['session'] = self.session
        cursor = Cursor(*self._args, **self._kwargs)
        self.cursors.add(cursor)

        return cursor

    @check_closed
    def execute(self, operation, parameters=None):
        cursor = self.cursor()
        return cursor.execute(operation, parameters, self.query_options)

    def __enter__(self):
        return self.cursor()

    def __exit__(self, *exc):
        self.close()


class AsyncConnection(Connection):

    def verify_session(self):
        if self.session:
            _verify_session(self.session, is_async=True)

    @check_closed
    def _cursor(self):
        """Return a new Cursor Object using the connection."""
        if not self.session or self.session.is_closed:
            self.session = httpx2.AsyncClient(
                verify=self._kwargs.get('verify_ssl'),
                timeout=(
                    float(self._kwargs.get('timeout'))
                    if self._kwargs.get('timeout')
                    else None
                ),
            )
            self.is_session_external = False

        self._kwargs['session'] = self.session
        cursor = AsyncCursor(*self._args, **self._kwargs)
        self.cursors.add(cursor)

        return cursor

    @check_closed
    async def close(self):
        """Close the connection now."""
        close_reqs = []
        for cursor in self._close_cursors():
            try:
                close_reqs.append(cursor.close())
            except exceptions.Error:
                pass  # already closed

        await asyncio.gather(*close_reqs)
        # if we're managing the HTTP session, attempt to close it
        if not self.is_session_external and self.session:
            await self.session.aclose()

    @check_closed
    async def execute(self, operation, parameters=None):
        cursor = self.cursor()
        return await cursor.execute(operation, parameters, self.query_options)

    async def __aenter__(self):
        return self.cursor()

    async def __aexit__(self, *exc):
        await self.close()


def convert_result_if_required(data_types, rows):
    # Fetch operations and type conversion must not mutate the native payload.
    rows = [list(row) for row in rows]
    needs_conversion = any(t.needs_conversion for t in data_types)
    if not needs_conversion:
        return rows
    for i, t in enumerate(data_types):
        if t.needs_conversion:
            for row in rows:
                if row[i] is not None:
                    row[i] = convert_result(t, row[i])
    return rows


def convert_result(data_type, raw_row):
    if data_type.code == Type.TIMESTAMP:
        # Pinot returns TIMESTAMP as STRING
        return ciso8601.parse_datetime(raw_row)
    elif data_type.code == Type.JSON:
        # Pinot returns JSON as STRING
        return json.loads(raw_row) if raw_row != '' else None
    else:
        return json.dumps(raw_row)


class Cursor:
    """Connection cursor."""

    def __init__(
        self,
        host,
        port=8099,
        scheme="http",
        path="/query/sql",
        username=None,
        password=None,
        # TODO: Remove this unused parameter when we can afford to break the
        #  interface (e.g. new minor version).
        verify_ssl=True,
        timeout=10.0,
        extra_request_headers="",
        debug=False,
        preserve_types=False,
        ignore_exception_error_codes="",
        acceptable_respond_fraction=-1,
        # TODO: Move this parameter when we can afford to break the
        #  interface (e.g. new minor version).
        session=None,
        use_multistage_engine=False,
        query_options=None,
        **kwargs
    ):
        self.url = parse.urlunparse(
            (scheme, f"{host}:{port}", path, None, None, None))
        self.session = session

        # This read/write attribute specifies the number of rows to fetch at a
        # time with .fetchmany(). It defaults to 1 meaning to fetch a single
        # row at a time.
        self.arraysize = 1

        self.closed = False

        # these are updated only after a query
        self.description = None
        self.schema = None
        self.rowcount = -1
        self._results = None
        self.raw_query_response = None
        self.query_stats = {}
        self.query_statistics = {}
        self.native_result = None
        self.timeUsedMs = -1
        self._debug = debug
        self._preserve_types = preserve_types
        self._use_multistage_engine = use_multistage_engine
        self._query_options = query_options
        self.acceptable_respond_fraction = acceptable_respond_fraction
        if ignore_exception_error_codes:
            self._ignore_exception_error_codes = set(
                [int(x) for x in ignore_exception_error_codes.split(",")]
            )
        else:
            self._ignore_exception_error_codes = []

        self.auth = None
        if username and password:
            self.auth = httpx2.DigestAuth(username, password)

        self.session.headers.update({"Content-Type": "application/json"})
        _install_response_guard(self.session)

        extra_headers = {}
        if extra_request_headers:
            for header in extra_request_headers.split(","):
                k, v = header.split("=", 1)
                extra_headers[k] = v
        if 'database' in kwargs:
            extra_headers['database'] = kwargs['database']
        self.session.headers.update(extra_headers)

    @check_closed
    def close(self):
        """Close the cursor."""
        self.closed = True

    def is_valid_exception(self, e):
        if "errorCode" not in e:
            return True
        else:
            return e["errorCode"] not in self._ignore_exception_error_codes

    def check_sufficient_responded(self, query, queried, responded):
        fraction = self.acceptable_respond_fraction
        if fraction == 0:
            return
        if queried < 0 or responded < 0:
            responded = -1
            needed = -1
        elif fraction <= -1:
            needed = queried
        elif 0 < fraction < 1:
            needed = int(fraction * queried)
        else:
            needed = fraction
        if responded < 0 or responded < needed:
            raise exceptions.DatabaseError(
                f"Query\n\n{query} timed out: Out of {queried}, only"
                f" {responded} responded, while needed was {needed}"
            )

    def finalize_query_payload(
            self, operation, parameters=None, queryOptions=None
    ):
        query = apply_parameters(operation, parameters or {})

        if self._preserve_types:
            query += " OPTION(preserveType='true')"

        if self._use_multistage_engine:
            if queryOptions:
                queryOptions += ";useMultistageEngine=true"
            else:
                queryOptions = "useMultistageEngine=true"
        if queryOptions:
            return {"sql": query, "queryOptions": queryOptions}
        else:
            return {"sql": query}

    def _prepare_query_request(
            self, operation, parameters, query_options, request_options
    ):
        self.description = None
        self.schema = None
        self.rowcount = -1
        self._results = None
        self.raw_query_response = None
        self.query_stats = {}
        self.query_statistics = {}
        self.native_result = None
        self.timeUsedMs = -1

        if not query_options:
            query_options = ""
        if self._query_options:
            query_options = query_options + ";" + self._query_options
        query = self.finalize_query_payload(
            operation, parameters, query_options)

        options = dict(request_options)
        headers = {"X-Correlation-Id": str(uuid.uuid4())}
        for key, value in httpx2.Headers(options.pop("headers", {})).items():
            if key == "x-correlation-id":
                key = "X-Correlation-Id"
            headers[key] = value
        options["headers"] = headers
        if "timeout" in options:
            options["timeout"] = _portable_timeout(options["timeout"])
        if self.auth and self.auth._username and self.auth._password:
            options.setdefault(
                "auth", (self.auth._username, self.auth._password))
        return query, options

    def _record_query_response(self, payload, status_code):
        self.raw_query_response = {
            "response": payload, "status_code": status_code}
        if isinstance(payload, dict):
            self.query_stats = get_query_stats(payload)
            self.query_statistics = get_query_statistics(payload)
            self.timeUsedMs = self.query_stats.get("timeUsedMs", -1)

    def normalize_query_response(self, input_query, query_response):
        try:
            payload = query_response.json()
            self._record_query_response(payload, query_response.status_code)
        except Exception as e:
            self.raw_query_response = {
                "response": query_response.text,
                "status_code": query_response.status_code,
            }
            raise exceptions.DatabaseError(
                f"Error when querying {input_query} from {self.url}, "
                f"raw response is:\n{query_response.text}"
            ) from e

        if self._debug:
            status_code = (
                0 if not query_response else query_response.status_code)
            logger.info(
                f"Got the payload of type {type(payload)} "
                f"with the status code {status_code}:\n{payload}"
            )

        num_servers_responded = self.query_stats.get("numServersResponded", -1)
        num_servers_queried = self.query_stats.get("numServersQueried", -1)
        self.timeUsedMs = self.query_stats.get("timeUsedMs", -1)

        self.check_sufficient_responded(
            input_query, num_servers_queried, num_servers_responded
        )

        # raise any error messages
        if query_response.status_code != 200:
            msg = (
                f"Query\n\n{input_query}\n\nreturned an error: "
                f"{query_response.status_code}\n"
                f"Full response is {pformat(payload)}")
            raise exceptions.ProgrammingError(msg)

        query_exceptions = [
            e for e in payload.get("exceptions", [])
            if self.is_valid_exception(e)
        ]
        if query_exceptions:
            msg = "\n".join(
                pformat(exception) for exception in query_exceptions)
            raise exceptions.DatabaseError(msg)

        # array of array, where inner array is array of column values
        rows = []
        # column names, such that len(column_names) == len(rows[0])
        column_names = []
        # column data types 1:1 mapping to column_names
        column_data_types = []
        if "resultTable" in payload:
            results = payload["resultTable"]
            data_schema = results.get("dataSchema")
            column_names = data_schema.get("columnNames")
            column_data_types = data_schema.get("columnDataTypes")
            values = results.get("rows")
            if column_names:
                rows = values
            else:
                raise exceptions.DatabaseError(
                    "Expected columns and results in resultTable, "
                    f"but got {pformat(results)} instead"
                )

        logger.debug(
            f"Got the rows as a type {type(rows)} of size {len(rows)}")
        if logger.isEnabledFor(logging.DEBUG):  # pragma: no cover
            logger.debug(pformat(rows))
        self.description = None
        self._results = []
        if column_data_types:
            types = get_types_from_column_data_types(column_data_types)
            if self._debug:
                logger.info(
                    f"Column_names are {pformat(column_names)}, "
                    f"Column_data_types are {pformat(column_data_types)}, "
                    f"Types are {pformat(types)}"
                )
            self._results = convert_result_if_required(types, rows)
            self.description = get_description_from_types(column_names, types)
            self.schema = get_columns_and_types(
                column_names, column_data_types)
        return self

    def _normalize_native_response(self, query, response, allow_partial):
        try:
            payload = response.json()
        except Exception as error:
            self._record_query_response(response.text, response.status_code)
            response.raise_for_status()
            raise exceptions.DataError(
                "Pinot returned malformed native query response.") from error

        self._record_query_response(payload, response.status_code)
        response.raise_for_status()
        result = decode_query_response(payload, sql=query["sql"])
        # The decoder snapshots native evidence independently. Keep the parsed
        # compatibility views separate so caller mutation cannot corrupt it.
        self.native_result = result
        if not allow_partial and (
                result.metadata.completeness != "complete"
                or result.exceptions):
            error = exceptions.DatabaseError(
                "Pinot native query response is incomplete; "
                "pass allow_partial=True to inspect native evidence.")
            error.native_result = result
            raise error
        return result

    @check_closed
    # TODO: Rename queryOptions to query_options when releasing a breaking
    #  version - even though Pinot understands "queryOptions", we don't need
    #  to follow the same camel casing convention, but rather should stick
    #  to PEP-8 instead.
    def execute(self, operation, parameters=None, queryOptions=None, **kwargs):
        query, options = self._prepare_query_request(
            operation, parameters, queryOptions, kwargs)
        r = self.session.post(self.url, json=query, **options)
        return self.normalize_query_response(query, r)

    @check_closed
    def execute_native(
            self, operation, parameters=None, query_options=None, *,
            allow_partial=False, **request_options
    ) -> NativeQueryResult:
        """Submit one query and return its unconverted native evidence.

        Partial or unknown completeness raises ``DatabaseError`` with a
        ``native_result`` attribute unless ``allow_partial=True``. HTTP errors
        raise ``httpx2.HTTPStatusError``. Fetch methods belong to ``execute``;
        native rows are returned in the result instead.
        """
        query, options = self._prepare_query_request(
            operation, parameters, query_options, request_options)
        response = self.session.post(self.url, json=query, **options)
        return self._normalize_native_response(query, response, allow_partial)

    @check_closed
    def executemany(self, operation, seq_of_parameters=None):
        raise exceptions.NotSupportedError(
            "`executemany` is not supported, use `execute` instead"
        )

    @check_result
    @check_closed
    def fetchone(self):
        """
        Fetch the next row of a query result set, returning a single sequence,
        or `None` when no more data is available.
        """
        try:
            return self._results.pop(0)
        except IndexError:
            return None

    @check_result
    @check_closed
    def fetchmany(self, size=None):
        """
        Fetch the next set of rows of a query result, returning a sequence of
        sequences (e.g. a list of tuples). An empty sequence is returned when
        no more rows are available.
        """
        size = size or self.arraysize
        output, self._results = self._results[:size], self._results[size:]
        return output

    @check_result
    @check_closed
    def fetchall(self):
        """
        Fetch all (remaining) rows of a query result, returning them as a
        sequence of sequences (e.g. a list of tuples).
        """
        results, self._results = self._results, []
        return results

    @check_result
    @check_closed
    def fetchwithschema(self):
        """
        Fetch results with schema. Schema includs column names and type
        """
        return {'schema': self.schema,
                'results': self._results}

    @check_closed
    def setinputsizes(self, sizes):
        # not supported
        pass

    @check_closed
    def setoutputsizes(self, sizes):
        # not supported
        pass

    @check_closed
    def __iter__(self):
        return self

    @check_closed
    def __next__(self):
        output = self.fetchone()
        if output is None:
            raise StopIteration

        return output

    next = __next__


class AsyncCursor(Cursor):
    @check_closed
    async def execute(
            self, operation, parameters=None, queryOptions=None, **kwargs
    ):
        query, options = self._prepare_query_request(
            operation, parameters, queryOptions, kwargs)
        r = await self.session.post(self.url, json=query, **options)
        return self.normalize_query_response(query, r)

    @check_closed
    async def execute_native(
            self, operation, parameters=None, query_options=None, *,
            allow_partial=False, **request_options
    ) -> NativeQueryResult:
        """Async equivalent of ``Cursor.execute_native``; no retries."""
        query, options = self._prepare_query_request(
            operation, parameters, query_options, request_options)
        response = await self.session.post(self.url, json=query, **options)
        return self._normalize_native_response(query, response, allow_partial)

    @check_closed
    async def close(self):
        """Close the cursor."""
        self.closed = True


def apply_parameters(operation, parameters):
    escaped_parameters = {
        key: escape_parameter(value) for key, value in parameters.items()}
    escaped_operation = escape_operation(operation)
    return escaped_operation % escaped_parameters


def escape_parameter(value: Any) -> Any:
    if value == "*":
        return value
    elif isinstance(value, str):
        return "'{}'".format(value.replace("'", "''"))
    elif isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    elif isinstance(value, (list, tuple)):
        return ", ".join(str(escape_parameter(element)) for element in value)
    return value


def escape_operation(value: str) -> str:
    return value.replace('%%', '%').replace('%', '%%').replace('%(', '(')
