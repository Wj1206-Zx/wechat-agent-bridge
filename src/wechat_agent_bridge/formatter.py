"""WeChat-friendly text formatter that converts raw LaTeX math into clean Unicode text."""

from __future__ import annotations

import re

_SUPERSCRIPT_MAP = str.maketrans("0123456789+-=()nijk", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱʲᵏ")
_SUBSCRIPT_MAP = str.maketrans("0123456789+-=()aeoxhklmnpst", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₗₘₙₚₛₜ")

_LATEX_SYMBOLS: list[tuple[str, str]] = [
    (r"\\times\b", "×"),
    (r"\\div\b", "÷"),
    (r"\\cdot\b", "·"),
    (r"\\pm\b", "±"),
    (r"\\mp\b", "∓"),
    (r"\\leq?\b", "≤"),
    (r"\\geq?\b", "≥"),
    (r"\\neq?\b", "≠"),
    (r"\\approx\b", "≈"),
    (r"\\equiv\b", "≡"),
    (r"\\infty\b", "∞"),
    (r"\\rightarrow\b|\\to\b", "→"),
    (r"\\leftarrow\b", "←"),
    (r"\\Rightarrow\b", "⇒"),
    (r"\\Leftrightarrow\b", "⇔"),
    (r"\\sum\b", "∑"),
    (r"\\prod\b", "∏"),
    (r"\\int\b", "∫"),
    (r"\\partial\b", "∂"),
    (r"\\nabla\b", "∇"),
    (r"\\alpha\b", "α"),
    (r"\\beta\b", "β"),
    (r"\\gamma\b", "γ"),
    (r"\\delta\b", "δ"),
    (r"\\Delta\b", "Δ"),
    (r"\\epsilon\b|\\varepsilon\b", "ε"),
    (r"\\theta\b", "θ"),
    (r"\\lambda\b", "λ"),
    (r"\\mu\b", "μ"),
    (r"\\pi\b", "π"),
    (r"\\sigma\b", "σ"),
    (r"\\tau\b", "τ"),
    (r"\\phi\b|\\varphi\b", "φ"),
    (r"\\omega\b", "ω"),
    (r"\\Omega\b", "Ω"),
    (r"\\quad\b|\\qquad\b", "  "),
    (r"\\[,;:!]", " "),
]

_SIMPLE_SUP_OK = re.compile(r"^[0-9+\-=()nijk]+$")
_SIMPLE_SUB_OK = re.compile(r"^[0-9+\-=()aeoxhklmnpst]+$")


def _replace_fracs(expr: str) -> str:
    """Convert nested or flat `\\frac{a}{b}` / `\\dfrac{a}{b}` into readable `(a)/(b)` or `a/b`."""
    pattern = re.compile(r"\\(?:d|t)?frac\{([^{}]+)\}\{([^{}]+)\}")
    for _ in range(6):
        def _sub(match: re.Match[str]) -> str:
            num = match.group(1).strip()
            den = match.group(2).strip()
            num_simple = re.fullmatch(r"[A-Za-z0-9_.+-]+", num) and not any(op in num[1:] for op in "+-")
            den_simple = re.fullmatch(r"[A-Za-z0-9_.]+", den)
            num_fmt = num if num_simple else f"({num})"
            den_fmt = den if den_simple else f"({den})"
            return f"{num_fmt}/{den_fmt}"

        updated = pattern.sub(_sub, expr)
        if updated == expr:
            break
        expr = updated
    return expr


def _replace_sqrts(expr: str) -> str:
    pattern = re.compile(r"\\sqrt\{([^{}]+)\}")
    for _ in range(4):
        updated = pattern.sub(lambda m: f"√({m.group(1).strip()})", expr)
        if updated == expr:
            break
        expr = updated
    return expr


def _replace_scripts(expr: str) -> str:
    def _sup(match: re.Match[str]) -> str:
        val = (match.group(1) or match.group(2) or "").strip()
        if _SIMPLE_SUP_OK.match(val):
            return val.translate(_SUPERSCRIPT_MAP)
        return f"^({val})"

    def _sub(match: re.Match[str]) -> str:
        val = (match.group(1) or match.group(2) or "").strip()
        if _SIMPLE_SUB_OK.match(val):
            return val.translate(_SUBSCRIPT_MAP)
        return f"_{val}"

    expr = re.sub(r"\^\{([^{}]+)\}|\^([0-9nijk])", _sup, expr)
    expr = re.sub(r"_\{([^{}]+)\}|_([0-9a-zA-Z])", _sub, expr)
    return expr


def _convert_latex_expr(expr: str) -> str:
    out = expr.strip()
    # Unwrap styling commands like \text{...}, \mathrm{...}, \mathbf{...}
    for _ in range(4):
        updated = re.sub(
            r"\\(?:text|mathrm|mathbf|mathit|operatorname|boldsymbol)\{([^{}]*)\}",
            r"\1",
            out,
        )
        if updated == out:
            break
        out = updated

    # Strip \left and \right sizing directives
    out = re.sub(r"\\(?:left|right)\s*", "", out)
    out = _replace_fracs(out)
    out = _replace_sqrts(out)
    for pat, repl in _LATEX_SYMBOLS:
        out = re.sub(pat, repl, out)
    out = _replace_scripts(out)
    # Remove any leftover bare braces from LaTeX grouping
    out = out.replace("{", "").replace("}", "")
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def format_for_wechat(text: str) -> str:
    """Convert LaTeX formulas inside `text` to readable Unicode while keeping code blocks intact."""
    if not text:
        return text

    # Preserve fenced code blocks untouched
    code_blocks: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_blocks)
        code_blocks.append(match.group(0))
        return f"\x00CODEBLOCK{idx}\x00"

    working = re.sub(r"```[\s\S]*?```", _stash_code, text)

    # Display math: $$...$$ and \[...\]
    working = re.sub(
        r"\$\$([\s\S]+?)\$\$",
        lambda m: _convert_latex_expr(m.group(1)),
        working,
    )
    working = re.sub(
        r"\\\[([\s\S]+?)\\\]",
        lambda m: _convert_latex_expr(m.group(1)),
        working,
    )

    # Inline math: \(...\) and $...$ (avoid matching currency like $100)
    working = re.sub(
        r"\\\((.+?)\\\)",
        lambda m: _convert_latex_expr(m.group(1)),
        working,
    )
    working = re.sub(
        r"(?<!\$)\$(?!\s)([^\n$]+?)(?<!\s)\$(?!\$)",
        lambda m: _convert_latex_expr(m.group(1)),
        working,
    )

    # Catch any unwrapped stray LaTeX fragments if a model omitted $ delimiters
    if any(tok in working for tok in (r"\frac{", r"\left", r"\right", r"\times", r"\cdot")):
        working = _convert_latex_expr(working)

    for idx, block in enumerate(code_blocks):
        working = working.replace(f"\x00CODEBLOCK{idx}\x00", block)

    return working.strip()
