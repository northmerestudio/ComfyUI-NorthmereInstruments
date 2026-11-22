"""Immutable syntax nodes shared by the prompt parser and both samplers.

A typed AST separates grammar from interpretation: adding syntax means adding a
node and explicitly teaching the compiler, validator, and samplers about it.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal, TypeAlias


@dataclass(frozen=True)
class Text:
    value: str


@dataclass(frozen=True)
class Ref:
    name: str


@dataclass(frozen=True)
class Computed:
    expression: str


@dataclass(frozen=True)
class Call:
    name: str
    args: tuple[str, ...]


@dataclass(frozen=True)
class Parameter:
    name: str
    kind: str
    default: str | None


@dataclass(frozen=True)
class Function:
    params: tuple[Parameter, ...]
    body: tuple[Node, ...]


@dataclass(frozen=True)
class Conditional:
    condition: str
    children: tuple[Node, ...]


@dataclass(frozen=True)
class Branch:
    children: tuple[Node, ...]
    facts: frozenset[str]
    weight: Fraction


@dataclass(frozen=True)
class Choice:
    branches: tuple[Branch, ...]


Node: TypeAlias = Text | Ref | Call | Computed | Conditional | Choice


@dataclass(frozen=True)
class NameExpr:
    name: str


@dataclass(frozen=True)
class NotExpr:
    operand: Expression


@dataclass(frozen=True)
class BinaryExpr:
    operator: Literal['and', 'or']
    left: Expression
    right: Expression


Expression: TypeAlias = NameExpr | NotExpr | BinaryExpr
Fragment: TypeAlias = str | tuple[Literal['if'], str, tuple['Fragment', ...]]
Derivation: TypeAlias = tuple[tuple[Fragment, ...], frozenset[str], Fraction]
Outcome: TypeAlias = tuple[str, frozenset[str], Fraction]
