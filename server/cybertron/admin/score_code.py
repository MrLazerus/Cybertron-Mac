"""Runs the small functions that models write in a test, without ever giving them to Python (SPEC section 13.5).

The server holds every key and every conversation, so code from a model is never executed in it. This reads the syntax
tree and does by itself what the tree says, for the part of the language that such a small function needs: numbers,
texts, lists, loops, functions. There are no imports, no attributes besides a list of harmless methods, no files and no
way to an object of the server. Steps and memory are counted, and all of it happens in a process of its own, with limits
of the system and no secrets in it: a single comparison can take for ever without being a step. What it does not know is
``Unjudged`` and counts neither for nor against the model.
"""

from __future__ import annotations

import ast
import builtins as python
import operator
import re
import subprocess
import sys
import textwrap
from typing import Any, Callable

MAX_SOURCE = 20_000
MAX_STEPS = 200_000
MAX_CELLS = 3_000_000           # characters and elements made in all
MAX_SIZE = 200_000              # in one text or list
MAX_BITS = 20_000               # in one number
MAX_DEPTH = 40
CPU_SECONDS, WALL_SECONDS, CHILD_BYTES = 5, 15, 512 * 1024 * 1024


class Unjudged(Exception):
    """This code uses something that is not known here, or too much of it."""


class _Return(Exception):
    def __init__(self, value: Any):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
           ast.Mod: operator.mod, ast.Pow: operator.pow, ast.BitAnd: operator.and_, ast.BitOr: operator.or_, ast.BitXor: operator.xor,
           ast.LShift: operator.lshift, ast.RShift: operator.rshift}
_COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
            ast.Is: operator.is_, ast.IsNot: operator.is_not, ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
_UNARY = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Invert: operator.invert}
_METHODS = {
    str: {"lower", "upper", "strip", "lstrip", "rstrip", "split", "rsplit", "splitlines", "join", "replace", "startswith", "endswith", "find", "rfind", "index",
          "count", "isdigit", "isalpha", "isalnum", "isspace", "isupper", "islower", "isnumeric", "isdecimal", "title", "capitalize", "swapcase", "casefold",
          "partition", "rpartition", "removeprefix", "removesuffix", "zfill", "ljust", "rjust", "center"},
    list: {"append", "extend", "insert", "pop", "remove", "sort", "reverse", "index", "count", "copy", "clear"},
    dict: {"get", "items", "keys", "values", "pop", "setdefault", "update", "copy", "clear", "popitem"},
    set: {"add", "discard", "remove", "pop", "union", "intersection", "difference", "symmetric_difference", "issubset", "issuperset", "isdisjoint", "update", "copy", "clear"},
    tuple: {"index", "count"}, int: {"bit_length"}, float: {"is_integer"},
}
_ERRORS = {e.__name__: e for e in (Exception, ValueError, TypeError, KeyError, IndexError, ZeroDivisionError, AttributeError, LookupError, ArithmeticError, StopIteration)}
_TYPES = {"str": str, "int": int, "float": float, "bool": bool, "list": list, "dict": dict, "set": set, "tuple": tuple}
_SPEC = re.compile(r"[<>^=]?[+\- ]?0?\d{0,2},?(\.\d{1,2})?[dfsxbo%]?")
_VIEWS = (type({}.keys()), type({}.values()), type({}.items()))


class _Scope:
    def __init__(self, parent: "_Scope | None" = None, loop: bool = False):
        self.loop = loop                    # of a comprehension: := binds outside of it
        self.names: dict[str, Any] = {}
        self.outer: set[str] = set()        # nonlocal and global names
        self.parent = parent

    def find(self, name: str) -> "_Scope | None":
        scope: _Scope | None = self
        while scope is not None and name not in scope.names:
            scope = scope.parent
        return scope


class Interpreter:
    def __init__(self, source: str):
        if len(source) > MAX_SOURCE:
            raise Unjudged("too long")
        try:
            self.tree = ast.parse(source)
        except (MemoryError, RecursionError) as exc:
            raise Unjudged("too deep") from exc
        self.steps = self.cells = self.depth = 0
        self.top = _Scope()
        self.builtins = self._builtins()
        try:
            self._block(self.tree.body, self.top)
        except RecursionError as exc:
            raise Unjudged("too deep") from exc

    def call(self, name: str, *args: Any) -> Any:
        """Raises LookupError when there is no such function, and whatever the function raises."""
        function = self.top.names.get(name)
        if not callable(function):
            raise LookupError(name)
        self.steps = self.cells = self.depth = 0
        try:
            return function(*args)
        except (RecursionError, MemoryError) as exc:
            raise Unjudged("too deep") from exc

    # -- counting --------------------------------------------------------------------------------
    def _step(self, count: int = 1) -> None:
        self.steps += count
        if self.steps > MAX_STEPS:
            raise Unjudged("too many steps")

    def _kept(self, value: Any) -> Any:
        """Counts what was made. Every new value goes through here."""
        if isinstance(value, int):
            if value.bit_length() > MAX_BITS:
                raise Unjudged("number too large")
        elif isinstance(value, (str, list, tuple, dict, set)):
            self._room(len(value))
        return value

    def _room(self, size: int) -> None:
        self.cells += size
        if size > MAX_SIZE or self.cells > MAX_CELLS:
            raise Unjudged("too much memory")

    def _items(self, value: Any) -> list:
        """Everything that can be looped over, as a list, and counted before it is made."""
        if not isinstance(value, (str, list, tuple, dict, set, range, *_VIEWS)):
            raise TypeError("not iterable")
        self._room(len(value))
        self._step(len(value) // 20)
        return list(value)

    # -- builtins ---------------------------------------------------------------------------------
    def _builtins(self) -> dict[str, Callable]:
        items, kept = self._items, self._kept

        def most(pick: Callable) -> Callable:
            def run(*args: Any, **more: Any) -> Any:
                if set(more) - {"key", "default"}:
                    raise Unjudged("argument")
                return pick(items(args[0]) if len(args) == 1 else list(args), **more)
            return run

        def integer(value: Any = 0, *base: Any) -> int:
            if isinstance(value, str) and len(value) > 1000:
                raise Unjudged("number too large")
            return kept(int(value, *base))

        def total(values: Any, start: Any = 0) -> Any:
            for value in items(values):
                start = self._binary(ast.Add, start, value)
            return start

        def ranged(*args: Any) -> range:
            made = range(*args)
            if made and max(abs(made[0]), abs(made[-1])).bit_length() > 62:
                raise Unjudged("number too large")
            return made

        def rounded(value: Any, digits: Any = None) -> Any:
            if digits is not None and not -20 <= digits <= 20:
                raise Unjudged("argument")
            return round(value, digits)

        def is_a(value: Any, kinds: Any) -> bool:
            names = kinds if isinstance(kinds, tuple) else (kinds,)
            if any(kind not in list(self.types) for kind in names):
                raise Unjudged("type")
            return isinstance(value, tuple(self.types[kind] for kind in names))

        def text(value: Any = "") -> str:
            self._room(_weight(value))
            return kept(str(value))
        made: dict[str, Callable] = {
            "len": lambda v: len(v), "range": ranged, "sum": total, "min": most(min), "max": most(max), "abs": abs, "int": integer, "isinstance": is_a, "str": text,
            "sorted": lambda v, *, key=None, reverse=False: sorted(items(v), key=key, reverse=reverse), "round": rounded, "bool": bool,
            "enumerate": lambda v, start=0: [(i, x) for i, x in enumerate(items(v), start)], "zip": lambda *v: list(zip(*[items(x) for x in v])),
            "list": lambda v=(): items(v), "tuple": lambda v=(): tuple(items(v)), "set": lambda v=(): set(items(v)),
            "dict": lambda v=(), **more: dict(v if isinstance(v, dict) else items(v), **more), "float": lambda v=0: float(v),
            "reversed": lambda v: items(v)[::-1], "any": lambda v: any(items(v)), "all": lambda v: all(items(v)), "divmod": divmod,
            "map": lambda f, *v: [f(*a) for a in zip(*[items(x) for x in v])], "filter": lambda f, v: [x for x in items(v) if (f(x) if f else x)],
            "ord": ord, "chr": chr, "print": lambda *a, **k: None,
        }
        self.types = {made[name]: kind for name, kind in _TYPES.items()}
        return made

    # -- statements -------------------------------------------------------------------------------
    def _block(self, body: list, scope: _Scope) -> None:
        for node in body:
            self._step()
            handler = getattr(self, "_do_" + type(node).__name__, None)
            if handler is None:
                raise Unjudged(type(node).__name__)
            handler(node, scope)

    def _do_Pass(self, node: Any, scope: _Scope) -> None:
        pass

    def _do_Expr(self, node: Any, scope: _Scope) -> None:
        self._eval(node.value, scope)

    def _do_FunctionDef(self, node: Any, scope: _Scope) -> None:
        if node.decorator_list or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(node)):
            raise Unjudged("function")
        scope.names[node.name] = self._function(node.args, node.body, scope)

    def _do_Import(self, node: Any, scope: _Scope) -> None:
        raise ImportError("the question says: without imports")

    _do_ImportFrom = _do_Import

    def _do_Return(self, node: Any, scope: _Scope) -> None:
        raise _Return(self._eval(node.value, scope) if node.value else None)

    def _do_Break(self, node: Any, scope: _Scope) -> None:
        raise _Break

    def _do_Continue(self, node: Any, scope: _Scope) -> None:
        raise _Continue

    def _do_Nonlocal(self, node: Any, scope: _Scope) -> None:
        scope.outer.update(node.names)

    _do_Global = _do_Nonlocal

    def _do_Assign(self, node: Any, scope: _Scope) -> None:
        value = self._eval(node.value, scope)
        for target in node.targets:
            self._bind(target, value, scope)

    def _do_AnnAssign(self, node: Any, scope: _Scope) -> None:
        if node.value is not None:
            self._bind(node.target, self._eval(node.value, scope), scope)

    def _do_AugAssign(self, node: Any, scope: _Scope) -> None:
        if isinstance(node.target, ast.Subscript):          # a[f()] += 1 calls f once
            if isinstance(node.target.slice, ast.Slice):
                raise Unjudged("slice")
            holder, at = self._eval(node.target.value, scope), self._index(node.target.slice, scope)
            if type(holder) not in (list, dict):
                raise TypeError("cannot be changed")
            old, value = holder[at], self._eval(node.value, scope)
            if type(old) is list and isinstance(node.op, ast.Add):
                old.extend(self._items(value))
                self._kept(old)
            else:
                holder[at] = self._binary(type(node.op), old, value)
            return
        old, value = self._eval(node.target, scope), self._eval(node.value, scope)
        if type(old) is list and isinstance(node.op, ast.Add):
            old.extend(self._items(value))          # the same list goes on, as in Python
            self._kept(old)
            return
        self._bind(node.target, self._binary(type(node.op), old, value), scope)

    def _do_Delete(self, node: Any, scope: _Scope) -> None:
        for target in node.targets:
            if not isinstance(target, ast.Subscript):
                raise Unjudged("del")
            del self._eval(target.value, scope)[self._index(target.slice, scope)]

    def _do_If(self, node: Any, scope: _Scope) -> None:
        self._block(node.body if self._eval(node.test, scope) else node.orelse, scope)

    def _do_While(self, node: Any, scope: _Scope) -> None:
        while self._eval(node.test, scope):
            self._step()
            try:
                self._block(node.body, scope)
            except _Break:
                return
            except _Continue:
                continue
        self._block(node.orelse, scope)

    def _do_For(self, node: Any, scope: _Scope) -> None:
        values = self._eval(node.iter, scope)
        for value in values if isinstance(values, (range, list)) else self._items(values):
            self._step()
            self._bind(node.target, value, scope)
            try:
                self._block(node.body, scope)
            except _Break:
                return
            except _Continue:
                continue
        self._block(node.orelse, scope)

    def _do_Raise(self, node: Any, scope: _Scope) -> None:
        name = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
        if not isinstance(name, ast.Name) or name.id not in _ERRORS:
            raise Unjudged("raise")
        raise _ERRORS[name.id]()

    def _do_Assert(self, node: Any, scope: _Scope) -> None:
        if not self._eval(node.test, scope):
            raise ValueError("assert")

    def _do_Try(self, node: Any, scope: _Scope) -> None:
        try:
            try:
                self._block(node.body, scope)
            except (Unjudged, _Return, _Break, _Continue, RecursionError, MemoryError):
                raise
            except Exception as exc:
                for handler in node.handlers:
                    names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type] if handler.type else []
                    if handler.name or any(not isinstance(n, ast.Name) or n.id not in _ERRORS for n in names):
                        raise Unjudged("except") from exc
                    if not names or isinstance(exc, tuple(_ERRORS[n.id] for n in names)):
                        self._block(handler.body, scope)
                        return
                raise
            self._block(node.orelse, scope)
        finally:
            self._block(node.finalbody, scope)

    def _bind(self, target: Any, value: Any, scope: _Scope) -> None:
        if isinstance(target, ast.Name):
            if target.id in scope.outer and scope.parent is not None:
                scope = scope.parent.find(target.id) or self.top
            scope.names[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            values = self._items(value)
            stars = [i for i, t in enumerate(target.elts) if isinstance(t, ast.Starred)]
            if stars:
                at, after = stars[0], len(target.elts) - stars[0] - 1
                if len(values) < at + after:
                    raise ValueError("not enough values")
                values = values[:at] + [values[at:len(values) - after]] + values[len(values) - after:]
            if len(values) != len(target.elts):
                raise ValueError("wrong number of values")
            for part, one in zip(target.elts, values):
                self._bind(part.value if isinstance(part, ast.Starred) else part, one, scope)
        elif isinstance(target, ast.Subscript):
            holder = self._eval(target.value, scope)
            if type(holder) not in (list, dict):
                raise TypeError("cannot be changed")
            holder[self._index(target.slice, scope)] = self._items(value) if isinstance(target.slice, ast.Slice) else value
            self._kept(holder) if isinstance(target.slice, ast.Slice) else self._room(1)
        else:
            raise Unjudged(type(target).__name__)

    # -- functions --------------------------------------------------------------------------------
    def _function(self, spec: ast.arguments, body: Any, scope: _Scope) -> Callable:
        if spec.kwarg or spec.posonlyargs:
            raise Unjudged("arguments")
        names = [a.arg for a in spec.args]
        defaults = dict(zip(names[len(names) - len(spec.defaults):], [self._eval(d, scope) for d in spec.defaults]))
        only = [a.arg for a in spec.kwonlyargs]
        defaults.update({name: self._eval(d, scope) for name, d in zip(only, spec.kw_defaults) if d is not None})

        def run(*args: Any, **more: Any) -> Any:
            self._step()
            if self.depth >= MAX_DEPTH:
                raise Unjudged("too deep")
            inner = _Scope(scope)
            inner.names.update(defaults)
            if len(args) > len(names) and not spec.vararg:
                raise TypeError("too many arguments")
            if spec.vararg:
                inner.names[spec.vararg.arg] = tuple(args[len(names):])
            given = {**dict(zip(names, args)), **more}
            if set(more) - set(names) - set(only) or set(more) & set(names[:len(args)]):
                raise TypeError("arguments")
            inner.names.update(given)
            if any(name not in inner.names for name in names + only):
                raise TypeError("an argument is missing")
            self.depth += 1
            try:
                if not isinstance(body, list):
                    return self._eval(body, inner)
                self._block(body, inner)
            except _Return as done:
                return done.value
            finally:
                self.depth -= 1
            return None
        return run

    # -- expressions ------------------------------------------------------------------------------
    def _eval(self, node: Any, scope: _Scope) -> Any:
        self._step()
        handler = getattr(self, "_get_" + type(node).__name__, None)
        if handler is None:
            raise Unjudged(type(node).__name__)
        return handler(node, scope)

    def _get_Constant(self, node: Any, scope: _Scope) -> Any:
        if node.value is not None and type(node.value) not in (int, float, str, bool):
            raise Unjudged("constant")
        return node.value

    def _get_Name(self, node: Any, scope: _Scope) -> Any:
        found = scope.find(node.id)
        if found is not None:
            return found.names[node.id]
        if node.id in self.builtins:
            return self.builtins[node.id]
        if hasattr(python, node.id):
            raise Unjudged("name")
        raise NameError(node.id)

    def _get_Lambda(self, node: Any, scope: _Scope) -> Any:
        return self._function(node.args, node.body, scope)

    def _get_IfExp(self, node: Any, scope: _Scope) -> Any:
        return self._eval(node.body if self._eval(node.test, scope) else node.orelse, scope)

    def _get_NamedExpr(self, node: Any, scope: _Scope) -> Any:
        value = self._eval(node.value, scope)
        while scope.loop and scope.parent is not None:
            scope = scope.parent
        self._bind(node.target, value, scope)
        return value

    def _get_BoolOp(self, node: Any, scope: _Scope) -> Any:
        value = None
        for part in node.values:
            value = self._eval(part, scope)
            if bool(value) != isinstance(node.op, ast.And):
                break
        return value

    def _get_UnaryOp(self, node: Any, scope: _Scope) -> Any:
        return _UNARY[type(node.op)](self._eval(node.operand, scope))

    def _get_BinOp(self, node: Any, scope: _Scope) -> Any:
        return self._binary(type(node.op), self._eval(node.left, scope), self._eval(node.right, scope))

    def _binary(self, op: type, a: Any, b: Any) -> Any:
        if op not in _BINARY:
            raise Unjudged("operator")
        if op is ast.Mod and isinstance(a, str):
            raise Unjudged("% with a text")
        if op is ast.Mult:
            for one, two in ((a, b), (b, a)):
                if isinstance(one, (str, list, tuple)) and isinstance(two, int):
                    self._room(len(one) * max(0, two))
        if op in (ast.Pow, ast.LShift) and isinstance(a, int) and isinstance(b, int) and b > 0:
            if (a.bit_length() * b if op is ast.Pow else a.bit_length() + b) > MAX_BITS:
                raise Unjudged("number too large")
        value = _BINARY[op](a, b)
        if isinstance(value, complex):
            raise Unjudged("complex number")
        return self._kept(value)

    def _get_Compare(self, node: Any, scope: _Scope) -> Any:
        left = self._eval(node.left, scope)
        for op, right_node in zip(node.ops, node.comparators):
            right = self._eval(right_node, scope)
            if isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, range) and type(left) is not int:
                raise Unjudged("range")         # Python would try every number
            self._step((_length(left) + _length(right)) // 50)
            if not _COMPARE[type(op)](left, right):
                return False
            left = right
        return True

    def _get_List(self, node: Any, scope: _Scope) -> Any:
        out: list = []
        for part in node.elts:
            if isinstance(part, ast.Starred):
                out += self._items(self._eval(part.value, scope))
            else:
                out.append(self._eval(part, scope))
        return self._kept(out)

    def _get_Tuple(self, node: Any, scope: _Scope) -> Any:
        return tuple(self._get_List(node, scope))

    def _get_Set(self, node: Any, scope: _Scope) -> Any:
        return set(self._get_List(node, scope))

    def _get_Dict(self, node: Any, scope: _Scope) -> Any:
        out: dict = {}
        for key, value in zip(node.keys, node.values):
            if key is None:
                out.update(self._eval(value, scope))
            else:
                out[self._eval(key, scope)] = self._eval(value, scope)
        return self._kept(out)

    def _index(self, node: Any, scope: _Scope) -> Any:
        if isinstance(node, ast.Slice):
            return slice(*[self._eval(part, scope) if part is not None else None for part in (node.lower, node.upper, node.step)])
        return self._eval(node, scope)

    def _get_Subscript(self, node: Any, scope: _Scope) -> Any:
        holder = self._eval(node.value, scope)
        if type(holder) not in (str, list, tuple, dict, range):
            raise TypeError("has no elements")
        value = holder[self._index(node.slice, scope)]
        return self._kept(value) if isinstance(node.slice, ast.Slice) else value

    def _get_JoinedStr(self, node: Any, scope: _Scope) -> Any:
        out = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                out.append(str(part.value))
                continue
            value = self._eval(part.value, scope)
            spec = self._get_JoinedStr(part.format_spec, scope) if part.format_spec is not None else ""
            if part.conversion not in (-1, 115) or not _SPEC.fullmatch(spec):
                raise Unjudged("format")
            self._room(_weight(value))
            out.append(format(value, spec))
        return self._kept("".join(out))

    def _comprehension(self, node: Any, scope: _Scope, take: Callable[[_Scope], None]) -> None:
        inner = _Scope(scope, loop=True)

        def level(number: int) -> None:
            if number == len(node.generators):
                take(inner)
                return
            part = node.generators[number]
            values = self._eval(part.iter, inner if number else scope)
            for value in values if isinstance(values, range) else self._items(values):
                self._step()
                self._bind(part.target, value, inner)
                if all(self._eval(test, inner) for test in part.ifs):
                    level(number + 1)
        level(0)

    def _get_ListComp(self, node: Any, scope: _Scope) -> Any:
        out: list = []
        self._comprehension(node, scope, lambda inner: out.append(self._eval(node.elt, inner)))
        return self._kept(out)

    _get_GeneratorExp = _get_ListComp

    def _get_SetComp(self, node: Any, scope: _Scope) -> Any:
        return set(self._get_ListComp(node, scope))

    def _get_DictComp(self, node: Any, scope: _Scope) -> Any:
        out: dict = {}

        def take(inner: _Scope) -> None:
            key = self._eval(node.key, inner)
            out[key] = self._eval(node.value, inner)
        self._comprehension(node, scope, take)
        return self._kept(out)

    def _get_Call(self, node: Any, scope: _Scope) -> Any:
        args: list = []
        for part in node.args:
            if isinstance(part, ast.Starred):
                args += self._items(self._eval(part.value, scope))
            else:
                args.append(self._eval(part, scope))
        if any(word.arg is None for word in node.keywords):
            raise Unjudged("**")
        more = {word.arg: self._eval(word.value, scope) for word in node.keywords}
        if isinstance(node.func, ast.Attribute):
            return self._method(self._eval(node.func.value, scope), node.func.attr, args, more)
        function = self._eval(node.func, scope)
        if not callable(function):
            raise TypeError("cannot be called")
        return self._kept(function(*args, **more))

    def _method(self, owner: Any, name: str, args: list, more: dict) -> Any:
        if name not in _METHODS.get(type(owner), ()):
            raise Unjudged("method")
        if set(more) - ({"key", "reverse"} if name == "sort" else {"sep", "maxsplit"} if name in ("split", "rsplit") else set()):
            raise Unjudged("argument")
        size = _length(owner)
        self._step(size // 50)
        if name == "join":
            args = [self._items(args[0])] if args else args
            self._room(sum(_length(a) for a in args[0]) + size * len(args[0]) if args else 0)
        elif name == "replace" and len(args) > 1:
            self._room((owner.count(args[0]) if args[0] else size + 1) * _length(args[1]))
        elif name in ("zfill", "ljust", "rjust", "center") and args and isinstance(args[0], int):
            self._room(max(0, args[0]))
        elif name in ("extend", "update", "union", "intersection", "difference", "symmetric_difference", "issubset", "issuperset", "isdisjoint"):
            args = [a if isinstance(a, dict) and isinstance(owner, dict) else self._items(a) for a in args]
        value = getattr(owner, name)(*args, **more)
        if name in ("append", "add", "insert", "setdefault"):
            self._room(1)
        elif name in ("extend", "update"):
            self._kept(owner)
        return self._kept(value)


def _length(value: Any) -> int:
    return len(value) if isinstance(value, (str, list, tuple, dict, set)) else 0


def _weight(value: Any) -> int:
    """How long this is as text, roughly, and never more than is allowed: the same list can stand in itself many times."""
    total, todo = 0, [value]
    while todo:
        one = todo.pop()
        total += 8 + (len(one) if isinstance(one, str) else one.bit_length() // 3 if isinstance(one, int) else 0)
        if total > MAX_SIZE:
            raise Unjudged("too much memory")
        if isinstance(one, dict):
            todo += [*one.keys(), *one.values()]
        elif isinstance(one, (list, tuple, set)):
            todo += one
    return total


def code_in(answer: str, name: str = "") -> str:
    """The code of an answer: the longest fenced block, if possible of those that define the function, or all of it."""
    answer = answer.replace("\r\n", "\n")
    blocks = [textwrap.dedent(found[1]) for found in re.findall(r"(?ms)^[ \t]*(```+|~~~+)[^\n`]*\n(.*?)(?:^[ \t]*\1|\Z)", answer)]
    right = [block for block in blocks if name and re.search(r"(?m)^def %s\b" % re.escape(name), block)]
    return max(right or blocks, key=len) if blocks else answer


def passes(answer: str, name: str, cases: list[tuple[tuple, Any]]) -> bool:
    """Does the function give the right result for every case? Raises Unjudged. Waits for a process, so not for the event loop."""
    try:
        done = subprocess.run([sys.executable, "-I", "-S", __file__], input=repr((code_in(answer, name), name, cases)).encode("utf-8", "replace"),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=WALL_SECONDS, env={}, cwd="/", check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise Unjudged("took too long") from exc
    if done.stdout.strip() not in (b"right", b"wrong"):
        raise Unjudged("too much, or not known here")
    return done.stdout.strip() == b"right"


def judge(source: str, name: str, cases: list[tuple[tuple, Any]]) -> bool:
    """What the process does."""
    try:
        program = Interpreter(source)
        for args, right in cases:
            value = program.call(name, *_copy(args))
            if isinstance(value, _VIEWS):
                value = list(value)
            if type(value) is not type(right) or value != right:
                return False
        return True
    except Unjudged:
        raise
    except Exception:           # wrong code fails in every way there is
        return False


def _copy(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return type(value)(_copy(v) for v in value)
    return dict(value) if isinstance(value, dict) else value


def _main() -> None:
    import resource
    for what, most in ((resource.RLIMIT_CPU, CPU_SECONDS), (resource.RLIMIT_AS, CHILD_BYTES), (resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 0)):
        try:
            resource.setrlimit(what, (most, most))
        except (ValueError, OSError):
            pass                        # a Mac does not know all of them
    source, name, cases = ast.literal_eval(sys.stdin.buffer.read().decode("utf-8"))
    try:
        word = "right" if judge(source, name, cases) else "wrong"
    except (Unjudged, MemoryError, RecursionError):
        word = "unjudged"
    sys.stdout.write(word)


if __name__ == "__main__":
    _main()
