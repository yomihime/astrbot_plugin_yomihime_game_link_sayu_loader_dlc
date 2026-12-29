"""Private, stdlib-only helper. Never import or initialize the plugin package."""

import ast
import asyncio
import builtins
from hashlib import sha256
import math
import os
from queue import Queue
import sys
from threading import Event, Thread
import time
import tracemalloc
from types import SimpleNamespace

from plugin_pool_protocol import ERRORS, frame, pack, receive, unpack
from port_errors import Unsupported
from worker_storage import install_offline_guard, install_write_guard


_FUNCTIONS = {
    name: getattr(builtins, name) for name in (
        "abs", "all", "any", "bool", "divmod", "enumerate", "float", "int", "len",
        "max", "min", "round", "sorted", "sum", "zip",
    )
}
_FUNCTIONS.update(ERRORS)
_MODULES = {
    "os": {"getpid": os.getpid},
    "asyncio": {"sleep": asyncio.sleep},
    "math": {name: getattr(math, name) for name in (
        "ceil", "floor", "sqrt", "sin", "cos", "tan", "log", "log2", "log10",
        "isfinite", "isclose", "hypot", "fabs", "exp", "radians", "degrees", "pi", "e",
    )},
}
_ALLOWED = (
    ast.arguments, ast.arg, ast.Return, ast.Expr, ast.Constant, ast.Name, ast.Load, ast.Store,
    ast.Tuple, ast.List, ast.Dict, ast.Subscript, ast.Slice, ast.Assign, ast.AugAssign, ast.If, ast.IfExp, ast.Raise,
    ast.Call, ast.keyword, ast.Attribute, ast.Await, ast.For, ast.Break, ast.Continue, ast.Pass,
    ast.GeneratorExp, ast.ListComp, ast.DictComp, ast.comprehension, ast.Compare, ast.BoolOp, ast.UnaryOp, ast.BinOp,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.UAdd, ast.USub,
    ast.Not, ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.Is, ast.IsNot, ast.In, ast.NotIn,
)


def _range(*values):
    result = range(*values)
    if len(result) > 100_000:
        raise Unsupported
    return result


def _binary(op, left, right):
    if op == "Add":
        if type(left) in (tuple, list, bytes, str):
            if len(left) + len(right) > 65536:
                raise Unsupported
        return left + right
    if op == "Mult" and type(right) is int and type(left) in (tuple, list, bytes, str):
        if len(left) * abs(right) > 65536:
            raise Unsupported
        return left * right
    if type(left) not in (int, float) or type(right) not in (int, float):
        raise Unsupported
    if op == "Mult":
        if any(type(n) is int and n.bit_length() > 4096 for n in (left, right)):
            raise Unsupported
        return left * right
    if op == "Mod":
        return left % right
    if type(right) is not int or abs(right) > 128 or (type(left) is int and left.bit_length() > 256):
        raise Unsupported
    return left ** right


class _Check(ast.NodeTransformer):
    """Restrict operations as well as globals. No dynamic attribute lookup or imports."""

    def generic_visit(self, node):
        if not isinstance(node, _ALLOWED):
            raise Unsupported
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise Unsupported
        if isinstance(node, ast.arg) and node.arg.startswith("__"):
            raise Unsupported
        if isinstance(node, ast.Assign) and any(not isinstance(target, ast.Name) for target in node.targets):
            raise Unsupported
        if isinstance(node, ast.Attribute) and not (
            isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name)
            and node.attr in _MODULES.get(node.value.id, {})
        ):
            raise Unsupported
        if isinstance(node, ast.Call) and not (
            isinstance(node.func, ast.Attribute) or isinstance(node.func, ast.Name)
            and (node.func.id in _FUNCTIONS or node.func.id == "range")
        ):
            raise Unsupported
        return super().generic_visit(node)

    def visit_BinOp(self, node):
        self.generic_visit(node)
        if isinstance(node.op, (ast.Add, ast.Mult, ast.Mod, ast.Pow)):
            return ast.copy_location(ast.Call(
                ast.Name("__binary", ast.Load()), [ast.Constant(type(node.op).__name__), node.left, node.right], []
            ), node)
        return node

    def visit_AugAssign(self, node):
        if not isinstance(node.target, ast.Name):
            raise Unsupported
        value = ast.BinOp(ast.Name(node.target.id, ast.Load()), node.op, node.value)
        return self.visit(ast.copy_location(ast.Assign([node.target], value), node))


def _function(source, name, line):
    # Reject nested definitions, arbitrary decorators, executable defaults
    # and external globals. Annotations are metadata, never an import hook.
    module = ast.parse(source.lstrip("\ufeff"))
    matches = [n for n in module.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
    if len(matches) != 1 or name.startswith("__"):
        raise Unsupported
    fn = matches[0]
    decorators = fn.decorator_list
    if (decorators or [fn])[0].lineno != line or getattr(fn, "type_params", ()):
        raise Unsupported
    if decorators and (len(decorators) != 1 or ast.unparse(decorators[0]) not in (
        "to_process", "pool.to_process", "gsuid_core.pool.to_process",
    )):
        raise Unsupported
    fn.decorator_list = []
    fn.returns = None
    for arg in ast.walk(fn.args):
        if isinstance(arg, ast.arg):
            arg.annotation = None
    for default in [*fn.args.defaults, *fn.args.kw_defaults]:
        if default is not None:
            ast.literal_eval(default)
    checker = _Check()
    checker.visit(fn.args)
    fn.body = [checker.visit(stmt) for stmt in fn.body]
    namespace = {"__builtins__": {}, "__binary": _binary, "range": _range, **_FUNCTIONS}
    for statement in module.body:
        if isinstance(statement, ast.Import):
            for entry in statement.names:
                if entry.name in _MODULES and not entry.asname:
                    namespace[entry.name] = SimpleNamespace(**_MODULES[entry.name])
    tree = ast.fix_missing_locations(ast.Module([fn], []))
    exec(compile(tree, "<pure>", "exec", dont_inherit=True), namespace)
    return namespace[name]


def _deny_io(event, args):
    if (event in {"open", "import"}
            or event.startswith(("os.", "socket.", "ctypes.", "sqlite3.", "subprocess."))):
        raise PermissionError("isolated computation")


def serve():
    # Create only the loop's private wakeup pair before denying all sockets.
    loop = asyncio.new_event_loop()
    install_offline_guard()
    install_write_guard(os.getcwd(), os.getcwd())
    sys.addaudithook(_deny_io)
    streams = sys.stdin.buffer, sys.stdout.buffer
    approved = frozenset(receive(streams[0])[0])
    jobs = Queue(maxsize=1)
    current = {}
    tracemalloc.start(1)

    def control():
        try:
            while True:
                key, *payload = receive(streams[0])
                if payload:
                    current[key] = Event()
                    jobs.put_nowait((key, payload, current[key]))
                elif (event := current.get(key)) is not None:
                    event.set()
        except BaseException:
            # The supervisor may have killed the owning worker during a call.
            # EOF is authoritative and does not wait for that call to finish.
            os._exit(0)

    Thread(target=control, daemon=True).start()
    while True:
        key, payload, stopped = jobs.get()
        deadline = time.monotonic() + 15
        ticks = 0

        def trace(frame, event, arg):
            nonlocal ticks
            if frame.f_code.co_filename != "<pure>":
                return None
            ticks += 1
            if ticks % 64 == 0 and tracemalloc.get_traced_memory()[0] > 32 * 1024 * 1024:
                raise Unsupported
            if stopped.is_set() or time.monotonic() > deadline:
                raise Unsupported
            return trace

        async def invoke(coro):
            task = loop.create_task(coro)
            while not task.done():
                await asyncio.wait([task], timeout=0.03)
                if not task.done() and (stopped.is_set() or time.monotonic() > deadline):
                    task.cancel()
            return task.result()

        executing = False
        try:
            source, name, lineno, arguments = payload
            if sha256(source.encode("utf8")).hexdigest() not in approved:
                raise Unsupported
            func = _function(source, name, lineno)
            args, kwargs = unpack(arguments)
            sys.settrace(trace)
            try:
                executing = True
                result = func(*args, **kwargs)
                if asyncio.iscoroutinefunction(func):
                    result = loop.run_until_complete(invoke(result))
                executing = False
            finally:
                sys.settrace(None)
            response = frame(key, "ok", pack(result))
        except BaseException as exc:
            sys.settrace(None)
            response = frame(key, "unsupported", None)
            if executing and ERRORS.get(type(exc).__name__) is type(exc):
                try:
                    response = frame(key, type(exc).__name__, pack(exc.args))
                except Unsupported:
                    pass
        current.pop(key, None)
        streams[1].write(response)
        streams[1].flush()
