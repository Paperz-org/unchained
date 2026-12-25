"""
From one file to a regular Django project.

nanodjango's converter does the project, the settings, the models, the admin and the pages.
This adds what it doesn't know about: our routes, routers, CRUD endpoints and lifespan, the
local code the file imports, and definitions written in the order they were in.
"""

import ast
import builtins
import shutil
import symtable
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import ninja
from nanodjango import convert as nanodjango
from nanodjango.convert.converter import Resolver
from nanodjango.exceptions import ConversionError

if TYPE_CHECKING:
    from .app import Unchained

#: What `app.<name>` becomes `api.<name>`.
ROUTES = {"get", "post", "put", "patch", "delete", "crud", "include_router", "exception_handler"}
IMPORTS = (ast.Import, ast.ImportFrom)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _names(node: ast.stmt) -> list[str]:
    """What a statement defines."""
    if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
        return [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
    return [name.id for target in targets if target for name in ast.walk(target) if isinstance(name, ast.Name)]


def _references(source: str) -> set[str]:
    """
    The names a statement needs from the module, as Python itself sees them.

    nanodjango misses `user` in `def view(user: Annotated[str, Depends(user)])`.
    """
    module = symtable.symtable(source, "<statement>", "exec")

    def needed(table: symtable.SymbolTable) -> Iterator[str]:
        for symbol in table.get_symbols():
            if symbol.is_referenced() and (table is module or symbol.is_global()):
                yield symbol.get_name()
        for child in table.get_children():
            yield from needed(child)

    own = {symbol.get_name() for symbol in module.get_symbols() if symbol.is_assigned()}
    return {name for name in needed(module) if name not in own | {*dir(builtins)} and not name.startswith("__")}


def _path(node: ast.AST) -> list[str]:
    """`app.api.get("/")` -> `["app", "api", "get"]`"""
    if isinstance(node, ast.Call):
        return _path(node.func)
    if isinstance(node, ast.Attribute):
        return [*_path(node.value), node.attr]
    return [node.id] if isinstance(node, ast.Name) else []


def _applied(function: ast.expr, value: ast.expr) -> ast.expr:
    """The code of `function(value)`, simplified for a lambda."""
    if not isinstance(function, ast.Lambda):
        return ast.Call(function, [value], [])
    parameter = function.args.args[0].arg

    class Replace(ast.NodeTransformer):
        def visit_Name(self, node: ast.Name) -> ast.expr:
            return value if node.id == parameter else node

    applied: ast.expr = Replace().visit(function.body)
    return applied


class Converter(nanodjango.Converter):  # type: ignore[misc]  # nanodjango has no types
    def __init__(self, *, app: "Unchained", **options: Any) -> None:
        given: Any = app
        super().__init__(app=given, **options)
        self.name = app.instance_name
        self.given = app._settings
        self.lifespan: str | None = getattr(app._lifespan, "__name__", None)
        self.lines: list[str] = self.src.splitlines()
        self.defined: dict[str, ast.stmt] = {name: node for node in self.ast.body for name in _names(node)}
        #: where each statement was, to write them in the same order
        self.order = {name: self._start(node) for name, node in self.defined.items()}
        self.order["api"] = self.order[self.name]
        self.routes = [node for node in self.ast.body if self._is_route(node)]

        # nanodjango looks for `app = Django(...)`, without a type
        app_node = self.defined[self.name]
        if isinstance(app_node, ast.AnnAssign) and app_node.value:
            self.defined[self.name] = ast.copy_location(ast.Assign([app_node.target], app_node.value), app_node)
            self.ast.body[self.ast.body.index(app_node)] = self.defined[self.name]
        call = getattr(self.defined[self.name], "value")  # noqa: B009 - an assignment
        self.app_call: ast.Call = call
        self.app_call.func = ast.Name("Django", ast.Load())

    def _start(self, node: ast.stmt) -> int:
        """The first line of a statement, with its decorators and the comments above."""
        start = min([node.lineno, *(decorator.lineno for decorator in getattr(node, "decorator_list", []))])
        while start > 1 and self.lines[start - 2].startswith("#"):
            start -= 1
        return start

    # what belongs in api.py

    def _is_route(self, node: ast.stmt) -> bool:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            return any(isinstance(vars(self.module).get(name), ninja.Router) for name in _names(node))
        if isinstance(node, FUNCTIONS):
            return self._is_lifespan(node) or any(map(self._is_routing, node.decorator_list))
        return isinstance(node, ast.Expr) and self._is_routing(node.value)

    def _is_routing(self, node: ast.AST) -> bool:
        root, *rest = _path(node) or [""]
        if root == self.name:
            return bool(rest) and rest[0] in ROUTES | {"api"}
        return isinstance(vars(self.module).get(root), ninja.Router)

    def _is_lifespan(self, node: ast.stmt) -> bool:
        return isinstance(node, FUNCTIONS) and node.name == self.lifespan

    def _source(self, node: ast.stmt) -> str:
        """The statement as it was written, with `api` in the place of `app`."""
        start = node.lineno if self._is_lifespan(node) else self._start(node)
        lines = [line.encode() for line in self.lines]
        spots = [
            found if found.attr == "api" else found.value
            for found in ast.walk(node)
            if isinstance(found, ast.Attribute) and _path(found.value) == [self.name] and found.attr in ROUTES | {"api"}
        ]
        for spot in sorted(spots, key=lambda spot: (spot.lineno, spot.col_offset), reverse=True):
            line = lines[spot.lineno - 1]
            lines[spot.lineno - 1] = line[: spot.col_offset] + b"api" + line[spot.end_col_offset :]
        return b"\n".join(lines[start - 1 : node.end_lineno]).decode()

    def build_app_api(self) -> None:
        self.api_views = self.routes  # nanodjango adds `api.urls` to the urls if there are any
        if not self.routes:
            return

        resolver = Resolver(self, ".api")
        resolver.add_object("api")
        sources = [self._source(node) for node in self.routes]
        for node in self.routes:
            for name in _names(node):
                resolver.add_object(name)
                self.used.add(name)
        for node, source in zip(self.routes, sources, strict=True):
            tree = ast.parse(source).body[0]
            resolver.add_references(_references(source))
            self.order[ast.dump(tree)] = self._start(node)

        api = next((option.value for option in self.app_call.keywords if option.arg == "api"), None)
        if api:
            resolver.add_references(_references(ast.unparse(api)))
        self.write_file(
            self.app_path / "api.py",
            "from unchained import API",
            resolver.gen_src(),
            f"api = {ast.unparse(api) if api else 'API()'}",
            *sources,
        )

    # definitions, as they were written

    def collect_imports(self) -> Any:
        super().collect_imports()
        # nanodjango forgets `as` and relative imports
        for node in ast.walk(self.ast):
            if isinstance(node, IMPORTS):
                for alias in node.names:
                    one = (
                        ast.Import([alias])
                        if isinstance(node, ast.Import)
                        else ast.ImportFrom(node.module, [alias], node.level)
                    )
                    self.imports[alias.asname or alias.name.partition(".")[0]] = ast.unparse(one)
        return self.imports

    def collect_definition(self, obj_name: str) -> tuple[str, set[str]]:
        if obj_name == self.name:
            raise ConversionError(
                f"`{self.name}` is used inside a function, but a project has no app object:"
                " use django.conf.settings, or django.shortcuts.render"
            )
        node = self.defined.get(obj_name)
        if node is None:
            found: tuple[str, set[str]] = super().collect_definition(obj_name)
            return found
        self.used.update(_names(node))
        source = "\n".join(self.lines[self._start(node) - 1 : node.end_lineno])
        return source, _references(source)

    def write_file(self, filename: str | Path, *content: str) -> None:
        path = Path(filename)
        if path == self.app_path / "urls.py" and self.routes:
            # nanodjango only imports `path` for pages, and uses it for the API too
            content = (
                "from django.urls import path",
                *(part for part in content if part != "from django.urls import "),
            )
        super().write_file(filename, *content)
        if path.parent == self.app_path and path.name != "urls.py":
            super().write_file(path, "\n".join(self._in_order(path.read_text(), others=0)))
        elif path == self.project_path / "settings.py":
            super().write_file(path, "\n".join(self._in_order(path.read_text(), others=len(self.lines))))

    def _in_order(self, source: str, others: int) -> Iterator[str]:
        """The definitions as they were in the file; the `others` are not from it."""
        lines, end, statements = source.splitlines(), 0, []
        for node in ast.parse(source).body:
            known = [self.order[name] for name in (*_names(node), ast.dump(node)) if name in self.order]
            place = -1 if isinstance(node, IMPORTS) else min(known, default=others if _names(node) else len(self.lines))
            statements.append((place, "\n".join(lines[end : node.end_lineno])))
            end = node.end_lineno or end
        return (text for _, text in sorted(statements, key=lambda statement: statement[0]))

    # around the app

    def build_settings(self) -> None:
        settings = self.project_path / "settings.py"
        assigned = [node for node in ast.parse(settings.read_text()).body if isinstance(node, ast.Assign)]
        defaults = {name: node.value for node in assigned for name in _names(node)}
        for option in self.app_call.keywords:
            # `MIDDLEWARE=lambda default: [*default, "..."]`
            if option.arg in defaults and callable(self.given.get(option.arg)):
                option.value = _applied(option.value, defaults[option.arg])
        super().build_settings()

    def copy_assets(self) -> None:
        super().copy_assets()
        here = self.app.app_path.parent
        imported = [alias.name for node in ast.walk(self.ast) if isinstance(node, ast.Import) for alias in node.names]
        imported += [node.module or "" for node in ast.walk(self.ast) if isinstance(node, ast.ImportFrom)]
        for root in {name.partition(".")[0] for name in [*imported, *self.given.get("EXTRA_APPS", [])]} - {""}:
            if (here / root / "__init__.py").exists():
                shutil.copytree(here / root, self.root_path / root, ignore=shutil.ignore_patterns("__pycache__"))
            elif (here / f"{root}.py").exists():
                shutil.copy(here / f"{root}.py", self.root_path)

    def build(self) -> None:
        super().build()
        if self.lifespan:
            with (self.project_path / "asgi.py").open("a") as asgi:
                asgi.write(
                    f"\nfrom {self.project_name}.{self.app.app_name}.api import {self.lifespan}"
                    "  # noqa: E402\nfrom unchained.lifespan import Lifespan  # noqa: E402\n\n"
                    f"application = Lifespan(application, {self.lifespan})\n"
                )
        for node in self.ast.body:
            if not (_names(node) or node in self.routes or isinstance(node, IMPORTS) or self._is_expected(node)):
                warnings.warn(f"Not converted, line {node.lineno}: {self.lines[node.lineno - 1]}", stacklevel=2)

    def _is_expected(self, node: ast.stmt) -> bool:
        if isinstance(node, ast.If):
            return "__name__" in ast.unparse(node.test) or "TYPE_CHECKING" in ast.unparse(node.test)
        is_text = isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        return is_text or _path(getattr(node, "value", node))[:2] in ([self.name, "route"], [self.name, "path"])
