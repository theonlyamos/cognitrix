import asyncio
import contextvars
import inspect
from collections.abc import Callable
from functools import wraps
from typing import Any, get_args, get_origin, get_type_hints

from pydantic import PrivateAttr, TypeAdapter

from cognitrix.models.tool import Tool
from cognitrix.tools.utils import ToolCallResult, ToolOutcome

# The event loop a sync tool was called from. Sync tools run in a worker
# thread (which copies context variables); one that needs async work, such as
# reading saved credentials from the database, schedules it on this loop.
calling_loop: contextvars.ContextVar[asyncio.AbstractEventLoop | None] = contextvars.ContextVar(
    'tool_calling_loop', default=None)


def run_on_calling_loop(coro: Any, timeout: float = 30) -> Any:
    """Run a coroutine from a sync tool's worker thread and wait for it."""
    loop = calling_loop.get()
    if loop is None:
        return asyncio.run(coro)
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)


class _ToolCall:
    """What one ``@tool`` function needs to check its arguments and run."""

    __slots__ = ('func', 'wrapper', 'signature', 'type_hints', 'internal')

    def __init__(self, func: Callable, wrapper: Callable, signature: inspect.Signature,
                 type_hints: dict[str, Any], internal: list[str]):
        self.func = func
        self.wrapper = wrapper
        self.signature = signature
        self.type_hints = type_hints
        self.internal = internal

    def __deepcopy__(self, memo: dict) -> '_ToolCall':
        return self  # nothing in it changes; a copied tool runs the same function


class GenericTool(Tool):
    """A tool made from a function by ``@tool``.

    One class for all of them: building a pydantic class takes a few
    milliseconds, and a class per tool added about a third of a second to
    every start for no gain, since they differ only in the function they run.
    """

    _call: _ToolCall | None = PrivateAttr(default=None)

    def validate_parameters(self, params: dict[str, Any]) -> dict[str, Any]:
        call = self._call
        if call is None:
            return dict(params)
        parameters = call.signature.parameters
        takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        unknown = set(params) - set(parameters)
        if unknown and not takes_any:
            raise ValueError(f"Unknown parameter(s): {', '.join(sorted(unknown))}")
        validated = dict(params)
        for name, parameter in parameters.items():
            if name in call.internal or parameter.kind in (
                inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL
            ):
                continue
            if name not in validated:
                if parameter.default is inspect.Parameter.empty:
                    raise ValueError(f"Missing required parameter: {name}")
                continue
            annotation = call.type_hints.get(name, parameter.annotation)
            if annotation is not inspect.Parameter.empty:
                validated[name] = TypeAdapter(annotation).validate_python(validated[name])
        return validated

    async def run(self, *args, **kwargs):
        call = self._call
        if call is None:
            return await super().run(*args, **kwargs)
        value = await call.wrapper(*args, **kwargs)
        if isinstance(value, ToolCallResult):
            return value
        if isinstance(value, ToolOutcome):
            return ToolCallResult(
                content=value.text, tool_name=call.func.__name__, outcome=value
            )
        return ToolCallResult(content=value, tool_name=call.func.__name__)


def tool(*args: Any, **kwargs: Any):
    def decorator(func: Callable):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                if inspect.iscoroutinefunction(func):
                    return await func(*args, **kwargs)
                # Sync tools (bash/WebFetch/Search/pyautogui/os.walk) do blocking
                # I/O; run them off the event loop so a tool call doesn't freeze
                # the whole server for every other user.
                # Note: pyautogui GUI calls run in a worker thread here — fine on
                # Windows/Linux; some macOS UI calls require the main thread.
                token = calling_loop.set(asyncio.get_running_loop())
                try:
                    return await asyncio.to_thread(func, *args, **kwargs)
                finally:
                    calling_loop.reset(token)
            except Exception:
                raise

        try:
            type_hints = get_type_hints(func)
        except (NameError, TypeError):
            # Some tools intentionally keep heavy/circular types under
            # TYPE_CHECKING. Preserve importability; their unresolved hints
            # still degrade safely to string schemas.
            type_hints = {}
        func_signatures = inspect.signature(func)
        # Keyword-only parameters (after a bare `*`) are filled in by the
        # runtime, such as `parent` (the calling agent). They are hidden from
        # the model's schema and never type-checked: they hold live objects.
        internal = [
            name for name, p in func_signatures.parameters.items()
            if p.kind is inspect.Parameter.KEYWORD_ONLY
        ]

        new_tool = GenericTool(
            name=' '.join(func.__name__.split('_')).title(),
            description=str(func.__doc__),
            category=kwargs.get('category', 'general'),
            retryable=kwargs.get('retryable', True),
            max_attempts=kwargs.get('max_attempts', 3),
            supported_interfaces=kwargs.get('supported_interfaces'),
            occupies_execution_slot=kwargs.get('occupies_execution_slot', True),
            runs_in_thread=not inspect.iscoroutinefunction(func),
            approval_mode=kwargs.get('approval_mode', 'risk_based'),
            internal_params=internal,
            param_schemas=kwargs.get('param_schemas') or {},
        )
        new_tool._call = _ToolCall(func, wrapper, func_signatures, type_hints, internal)

        func_parameters = func_signatures.parameters

        def get_type_name(annotation):
            if annotation is inspect.Parameter.empty:
                return "string"
            if isinstance(annotation, str):
                return annotation
            origin = get_origin(annotation)
            if origin is list:
                args = get_args(annotation)
                item = get_type_name(args[0]) if args else 'str'
                return f'list[{item}]'
            if origin is dict:
                return 'dict'
            if origin is not None:
                # Optional[T] and other unions are represented by their useful
                # non-null member; optionality is carried by required_params.
                non_null = [arg for arg in get_args(annotation) if arg is not type(None)]
                return get_type_name(non_null[0]) if non_null else 'str'
            if hasattr(annotation, '__name__'):
                return annotation.__name__
            return str(annotation).replace('typing.', '')

        new_tool.parameters = {
            key: get_type_name(type_hints.get(key, value.annotation))
            for key, value in func_parameters.items()
            if key not in internal
        }
        # Params without a default are required; optional ones must not be forced.
        new_tool.required_params = [
            key for key, value in func_parameters.items()
            if value.default is inspect.Parameter.empty and key not in internal
        ]

        return new_tool

    return decorator
