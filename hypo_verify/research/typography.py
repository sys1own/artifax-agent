"""Display typography for reports: SI units as Unicode and ASCII formulas as LaTeX.

Strictly presentational. Nothing here touches a sealed IR, a certificate or a Vault record: the reporter calls these
functions on strings it is about to print, so a hash, a receipt or a canonical signature never sees the result.

* :func:`pretty_unit` — ``mol/(m^3*s)`` -> ``mol/(m³·s)``, ``K^-1`` -> ``K⁻¹``, ``ohm`` -> ``Ω``.
* :func:`math_symbol` — ``P_load`` -> ``P_{\\text{load}}``, ``tau_T`` -> ``\\tau_{T}``.
* :func:`math_expression` / :func:`math_inline` — ``not ((P_load <= 6.5))`` -> ``$\\neg\\, (P_{\\text{load}} \\le 6.5)$``.

Every converter fails soft: an expression it cannot read is returned as a code span, never as half-converted TeX.
"""
from __future__ import annotations

import re

_SUPERSCRIPT = str.maketrans("0123456789+-()/.", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁽⁾ᐟ·")
_EXPONENT = re.compile(r"(?:\^|\*\*)\s*(\([-+]?\d+(?:[./]\d+)?\)|[-+]?\d+(?:\.\d+)?)")
_UNIT_TOKEN = {"ohm": "Ω", "ohms": "Ω"}
_FRACTIONS = {"1/2": "½", "1/3": "⅓", "2/3": "⅔", "1/4": "¼", "3/4": "¾", "0.5": "½"}


def _superscript(exponent: str) -> str:
    body = exponent.strip("()")
    if body.lstrip("+-") in _FRACTIONS:
        return ("⁻" if body.startswith("-") else "") + _FRACTIONS[body.lstrip("+-")]
    return body.translate(_SUPERSCRIPT)


def pretty_unit(unit: object) -> str:
    """The Unicode typography of an ASCII SI unit string; anything without ASCII operators comes back unchanged."""
    text = str(unit)
    if not any(c in text for c in "^*") and not re.search(r"\bohms?\b", text):
        return text
    text = _EXPONENT.sub(lambda m: _superscript(m.group(1)), text)
    text = re.sub(r"(?<=[\w)⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻ᐟ½⅓⅔¼¾])\s*\*\s*(?=[\w(])", "·", text)
    return re.sub(r"\b(ohms?)\b", lambda m: _UNIT_TOKEN[m.group(1)], text)


# ------------------------------------------------------------------------------------------------ identifiers

_GREEK = {name: f"\\{name}" for name in (
    "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi rho sigma tau phi chi psi omega "
    "Gamma Delta Theta Lambda Xi Sigma Phi Psi Omega").split()}
_GREEK.update(pi="\\pi", varepsilon="\\varepsilon", vartheta="\\vartheta", varphi="\\varphi")
_FUNCTIONS = {"exp", "log", "sin", "cos", "tan", "sinh", "cosh", "tanh", "ln", "min", "max", "abs", "erf"}
_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*$")


def _word(token: str) -> str:
    return _GREEK.get(token) or (token if len(token) == 1 else f"\\text{{{token}}}")


def _subscript(token: str) -> str:
    return token if len(token) == 1 or token.isdigit() else f"\\text{{{token.replace('_', ',')}}}"


def math_symbol(name: str) -> str:
    """TeX for one identifier: Greek names become letters, a trailing digit or ``_tag`` becomes a subscript."""
    name = str(name)
    if not _IDENT.match(name):
        return f"\\text{{{name}}}"
    base, _, tail = name.partition("_")
    digits = re.fullmatch(r"([A-Za-z]+?)(\d+)", base)
    if digits and base not in _GREEK and not tail and digits.group(1) not in {"pi"}:
        return f"{_word(digits.group(1))}_{{{digits.group(2)}}}"
    if digits and digits.group(1) in _GREEK and not tail:
        return f"{_GREEK[digits.group(1)]}_{{{digits.group(2)}}}"
    head = _word(base)
    return f"{head}_{{{_subscript(tail)}}}" if tail else head


def math_symbol_inline(name: str) -> str:
    return f"${math_symbol(name)}$"


# ------------------------------------------------------------------------------------------------ expressions

_TOKEN = re.compile(r"\s*(?:(?P<num>\d+(?:\.\d*)?(?:[eE][-+]?\d+)?|\.\d+)|(?P<id>[A-Za-z_][A-Za-z0-9_]*)"
                    r"|(?P<op><=|>=|==|!=|\*\*|[-+*/^(),<>=]))")
_RELATION = {"<=": "\\le", ">=": "\\ge", "==": "=", "!=": "\\ne", "<": "<", ">": ">", "=": "="}


class _Unreadable(Exception):
    pass


def _tokens(text: str) -> list[tuple[str, str]]:
    out, i = [], 0
    text = text.strip()
    while i < len(text):
        m = _TOKEN.match(text, i)
        if not m or m.end() == i:
            raise _Unreadable(text[i:])
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
        i = m.end()
    return out


def _number(text: str) -> str:
    mantissa, _, exponent = text.lower().partition("e")
    return f"{mantissa} \\times 10^{{{int(exponent)}}}" if exponent else text


class _Parser:
    """Recursive descent over the ASCII formula grammar the sealed expressions use; emits TeX."""

    def __init__(self, tokens: list[tuple[str, str]]):
        self.tokens, self.pos = tokens, 0

    def peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self, value: str | None = None) -> tuple[str, str]:
        token = self.peek()
        if token is None or (value is not None and token[1] != value):
            raise _Unreadable(value or "end")
        self.pos += 1
        return token

    def at(self, *values: str) -> bool:
        token = self.peek()
        return token is not None and token[1] in values and token[0] != "num"

    def logical(self) -> str:
        left = self.negation()
        while (token := self.peek()) and token[0] == "id" and token[1] in {"and", "or"}:
            self.take()
            word = "\\land" if token[1] == "and" else "\\lor"
            left = f"{left} \\;{word}\\; {self.negation()}"
        return left

    def negation(self) -> str:
        token = self.peek()
        if token and token[0] == "id" and token[1] == "not":
            self.take()
            return f"\\neg\\, {self.negation()}"
        return self.relation()

    def relation(self) -> str:
        left = self.additive()
        if not self.at("<=", ">=", "==", "!=", "<", ">", "="):
            return left
        left = _strip_redundant_parentheses(left)
        while self.at("<=", ">=", "==", "!=", "<", ">", "="):
            left += f" {_RELATION[self.take()[1]]} {_strip_redundant_parentheses(self.additive())}"
        return left

    def additive(self) -> str:
        left = self.term()
        while self.at("+", "-"):
            left += f" {self.take()[1]} {self.term()}"
        return left

    def term(self) -> str:
        left = self.unary()
        while self.at("*", "/"):
            op = self.take()[1]
            right = self.unary()
            left = f"{left} \\cdot {right}" if op == "*" else f"{left} / {right}"
        return left

    def unary(self) -> str:
        if self.at("-", "+"):
            return f"{self.take()[1]}{self.unary()}"
        return self.power()

    def power(self) -> str:
        base = self.atom()
        if self.at("^", "**"):
            self.take()
            exponent = self.unary_exponent()
            return f"{base}^{{{exponent}}}"
        return base

    def unary_exponent(self) -> str:
        if self.at("-", "+"):
            return f"{self.take()[1]}{self.unary_exponent()}"
        if self.at("("):
            self.take()
            inner = self.additive()
            self.take(")")
            return inner
        return self.atom()

    def atom(self) -> str:
        kind, value = self.take()
        if kind == "num":
            return _number(value)
        if kind == "id":
            if self.at("("):
                return self.call(value)
            if value in {"True", "False"}:
                return f"\\text{{{value.lower()}}}"
            return math_symbol(value)
        if value == "(":
            inner = self.logical()
            self.take(")")
            return f"({inner})"
        raise _Unreadable(value)

    def call(self, name: str) -> str:
        self.take("(")
        args = [self.logical()]
        while self.at(","):
            self.take()
            args.append(self.logical())
        self.take(")")
        if name == "sqrt" and len(args) == 1:
            return f"\\sqrt{{{args[0]}}}"
        if name == "abs" and len(args) == 1:
            return f"\\left|{args[0]}\\right|"
        if name in _FUNCTIONS - {"abs", "erf"}:
            head = "\\" + name
        else:
            head = "\\operatorname{" + name.replace("_", "\\_") + "}"
        return head + "\\left(" + ", ".join(args) + "\\right)"


def _strip_redundant_parentheses(tex: str) -> str:
    while tex.startswith("(") and tex.endswith(")"):
        depth = 0
        for i, c in enumerate(tex):
            depth += (c == "(") - (c == ")")
            if depth == 0 and i < len(tex) - 1:
                return tex
        tex = tex[1:-1].strip()
    return tex


def math_expression(expression: str) -> str | None:
    """TeX for an ASCII formula or claim, or None when it is not a formula this grammar reads completely."""
    try:
        parser = _Parser(_tokens(str(expression)))
        tex = parser.logical()
        if parser.peek() is not None:
            return None
    except _Unreadable:
        return None
    # `not ((a <= b))` carries Python's redundant grouping: show one level
    return re.sub(r"\\neg\\, \((.*)\)$", lambda m: f"\\neg\\, ({_strip_redundant_parentheses(m.group(1))})", _strip_redundant_parentheses(tex))


def math_inline(expression: str) -> str:
    """``$...$`` for a formula, or its code span when unreadable (so a report never prints half-converted TeX)."""
    tex = math_expression(expression)
    return f"${tex}$" if tex else f"`{expression}`"


def metric_label(name: str) -> str:
    """The Metric Name cell: a symbol-like identifier (``I_tot``, ``tau_T``, ``x1``) as math, a descriptive name as words."""
    text = str(name)
    stem = re.sub(r"\d+$", "", text.split("_")[0]) if _IDENT.match(text) else ""
    if stem and (len(stem) == 1 or stem in _GREEK):
        return math_symbol_inline(text)
    return text.replace("_", " ").strip().capitalize()
