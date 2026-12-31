"""対応構文の判定。対象外は黙って落とさず理由と位置を返す。"""

from __future__ import annotations

import ast
from dataclasses import dataclass

SUPPORTED_STMTS: tuple[type[ast.stmt], ...] = (
    ast.If,
    ast.Return,
    ast.Raise,
    ast.Assign,
    ast.AnnAssign,
    ast.Expr,
    ast.Pass,
)


@dataclass(frozen=True)
class Unsupported:
    detail: str
    lineno: int


def unsupported_stmt(stmt: ast.stmt) -> Unsupported | None:
    if isinstance(stmt, SUPPORTED_STMTS):
        return None
    return Unsupported(f"{type(stmt).__name__} は対応外の構文", stmt.lineno)


def function_decorators(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    return [ast.unparse(d) for d in fn.decorator_list]
