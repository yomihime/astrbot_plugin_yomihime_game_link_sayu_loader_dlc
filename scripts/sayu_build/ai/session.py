"""Bind the native session log writer to a private conversation and lifetime."""

import ast


_PATHS = {"AI_SESSION_LOGS_PATH": "", "AI_SUBAGENT_LOGS_PATH": "subagents", "AI_SESSION_IMAGES_PATH": "images"}


def expr(code):
    return ast.parse(code, mode="eval").body


class _ScopedPaths(ast.NodeTransformer):
    def visit_ImportFrom(self, node):
        if node.module == "gsuid_core.ai_core.resource":
            if [n.name for n in node.names] == ["relative_session_log_path"]:
                return node
            if {n.name for n in node.names} != _PATHS.keys():
                raise ValueError("unexpected session directories")
            # Re-export the native package paths. The writer resolves its own
            # per-conversation files at use time, independently of these names.
            return [node, *ast.parse(
                "from plugin_ai.proactive import log_files as _files, require_session as _session"
            ).body]
        return node

    def visit_Name(self, node):
        if node.id in _PATHS:
            return expr(f"_files().path({_PATHS[node.id]!r})")
        return node

    @staticmethod
    def checked(path):
        return ast.Call(expr("_files().checked"), [path], [])

    def visit_Call(self, node):
        self.generic_visit(node)
        target = ast.unparse(node.func)
        if target == "open":
            node.args[0] = self.checked(node.args[0])
        elif target == "os.replace":
            node.args = [self.checked(p) for p in node.args]
        elif target == "os.scandir":
            node.func = expr("_files().scan")
        elif target == "loop.create_task":
            node.func = expr("self._files.start")
        elif isinstance(node.func, ast.Attribute) and node.func.attr in {
            "exists", "touch", "mkdir", "iterdir", "unlink", "is_file", "stat",
        } and not target.startswith("entry."):
            node.func.value = self.checked(node.func.value)
        return node

    def visit_Try(self, node):
        self.generic_visit(node)
        if any(getattr(h.type, "id", "") == "Exception" for h in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(expr("_Unsupported"), body=[ast.Raise()]))
        return node


def session_logger(data):
    tree = _ScopedPaths().visit(ast.parse(data))
    cls = next(n for n in tree.body if getattr(n, "name", "") == "AISessionLogger")
    # Object finalization can run on any task. Close remaining loggers from
    # conversation retirement even when a caller omits close or the loop stops.
    cls.body = [n for n in cls.body if getattr(n, "name", "") != "__del__"]
    for method in cls.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not method.args.args or method.args.args[0].arg != "self":
            continue
        start = int(ast.get_docstring(method) is not None)
        if method.name == "__init__":
            method.body[start:start] = ast.parse("self._files = _session(session_id)").body
            method.body.extend(ast.parse("self._files.logs.add(self)").body)
        else:
            method.body[start:start] = ast.parse("self._files.scope.require_current()").body
            if method.name == "close":
                method.body.append(ast.parse("self._files.logs.discard(self)").body[0])
            elif method.name == "link_agent":
                method.body[start + 1:start + 1] = ast.parse("""
if log_file and Path(log_file).name != str(log_file):
    self._files.checked(log_file)
""").body
    return ast.unparse(ast.fix_missing_locations(tree)).encode()
