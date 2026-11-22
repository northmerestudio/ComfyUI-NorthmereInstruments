"""Small lexical helpers for nested prompt constructs and source offsets.

Only arguments and computed expressions have quoted strings. Ordinary prompt
text (including quotation marks) remains literal, as in the original grammar.
"""
from __future__ import annotations

import re

ID = r'[A-Za-z][A-Za-z0-9_]*'
PATH = rf'{ID}(?:\.{ID})*'


class LanguageError(ValueError):
    """Invalid prompt syntax, semantics, or exact sampling budget."""

    def __init__(self, message: str, offset: int | None = None) -> None:
        super().__init__(message)
        self.offset = offset


def _closing(source: str, start: int, opening: str, closing: str, base: int = 0) -> int:
    """Return the position after a balanced group, skipping quoted delimiters."""
    depth = 0
    quote = ''
    escaped = False
    for pos in range(start, len(source)):
        char = source[pos]
        if escaped:
            escaped = False
        elif char == '\\':
            # Within strings this escapes a quote; elsewhere it escapes a delimiter.
            escaped = True
        elif quote:
            if char == quote:
                quote = ''
        elif char in '\"\'':
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return pos + 1
    raise LanguageError('unclosed computed expression' if opening == '{' else 'unclosed function call', base + start)


def split_args(source: str, base: int = 0) -> tuple[str, ...]:
    """Split comma-separated argument source at the top level only."""
    if not source.strip():
        return ()
    args: list[str] = []
    start = 0
    pos = 0
    while pos < len(source):
        char = source[pos]
        if char in '\"\'':
            quote = char
            pos += 1
            escaped = False
            while pos < len(source):
                current = source[pos]
                if escaped:
                    escaped = False
                elif current == '\\':
                    escaped = True
                elif current == quote:
                    break
                pos += 1
            if pos == len(source):
                raise LanguageError('unclosed function arguments', base + start)
        elif char == '(':
            pos = _closing(source, pos, '(', ')', base)
            continue
        elif char == ')':
            raise LanguageError('unbalanced function arguments', base + pos)
        elif char == ',':
            args.append(source[start:pos].strip())
            start = pos + 1
        pos += 1
    args.append(source[start:].strip())
    if not all(args):
        raise LanguageError('empty function argument', base + start)
    return tuple(args)


def read_call(source: str, start: int, base: int = 0) -> tuple[tuple[str, ...], int]:
    """Read an entire balanced call and return its arguments and end offset."""
    end = _closing(source, start, '(', ')', base)
    return split_args(source[start + 1:end - 1], base + start + 1), end


def read_computed(source: str, start: int, base: int = 0) -> tuple[str, int]:
    """Read ${...}, allowing `}` inside quoted strings."""
    try:
        end = _closing(source, start + 1, '{', '}', base)
    except LanguageError as exc:
        raise LanguageError('unclosed computed expression', base + start) from exc
    return source[start + 2:end - 1].strip(), end


def choice_sections(source: str, start: int, base: int = 0) -> tuple[list[tuple[str, int]], int]:
    """Split choices only on top-level pipes; skip calls and expressions."""
    sections: list[tuple[str, int]] = []
    segment_start = start
    depth = 0
    pos = start
    while pos < len(source):
        char = source[pos]
        if char == '\\':
            pos += 2
            continue
        if source.startswith('${', pos):
            _, pos = read_computed(source, pos, base)
            continue
        if char == '$':
            name = re.match(PATH, source[pos + 1:])
            if name:
                after = pos + 1 + len(name.group())
                while after < len(source) and source[after] in ' \t':
                    after += 1
                if after < len(source) and source[after] == '(':
                    _, pos = read_call(source, after, base)
                    continue
        if char == '{':
            depth += 1
        elif char == '}':
            if depth == 0:
                sections.append((source[segment_start:pos], segment_start))
                return sections, pos + 1
            depth -= 1
        elif char == '|' and depth == 0:
            sections.append((source[segment_start:pos], segment_start))
            segment_start = pos + 1
        pos += 1
    raise LanguageError('unclosed choice', base + start - 1)


def declaration_braces(statement: str) -> int:
    """Count structural braces in a partial declaration, not string content.

    This accepts incomplete prefixes so a multi-line `${...}` is not mistaken
    for the end of a statement. Call it with the accumulated statement text.
    """
    if re.match(r'\s*const\s+', statement):
        return 0  # A constant is a typed literal, not a prompt template.
    signature = re.match(rf'\s*fn\s+{PATH}\s*\(', statement)
    pos = 0
    if signature:
        try:
            pos = _closing(statement, signature.end() - 1, '(', ')')
        except LanguageError:
            return 0  # Existing signatures must complete before a body begins.
    depth = 0
    while pos < len(statement):
        char = statement[pos]
        if char == '\\':
            pos += 2
            continue
        if statement.startswith('${', pos):
            try:
                _, pos = read_computed(statement, pos)
            except LanguageError:
                return depth + 1  # Still inside a computed expression.
            continue
        if char == '$':
            name = re.match(PATH, statement[pos + 1:])
            if name:
                after = pos + 1 + len(name.group())
                while after < len(statement) and statement[after] in ' \t':
                    after += 1
                if after < len(statement) and statement[after] == '(':
                    try:
                        _, pos = read_call(statement, after)
                    except LanguageError:
                        return depth  # Call arguments contain no prompt braces.
                    continue
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
        pos += 1
    return depth
