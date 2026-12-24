"""Unit tests for WeChat LaTeX-to-Unicode formatter."""

from __future__ import annotations

from wechat_agent_bridge.formatter import format_for_wechat


def test_converts_display_and_inline_latex_formulas() -> None:
    raw = (
        "设输出为 $X_1(z)$ 和 $X_2(z)$，经过 $z^{-1}$ 后：\n"
        "$$X_2(z) = \\left(\\frac{5}{6} z^{-1} - \\frac{1}{6} z^{-2}\\right) X_1(z)$$\n"
        "整理得：$$\\left(1 - \\frac{5}{6} z^{-1} + \\frac{1}{6} z^{-2}\\right) X_1(z) = X(z)$$"
    )
    out = format_for_wechat(raw)
    assert "$" not in out
    assert "\\frac" not in out
    assert "\\left" not in out
    assert "\\right" not in out
    assert "X₁(z)" in out
    assert "X₂(z)" in out
    assert "5/6 z⁻¹" in out
    assert "1/6 z⁻²" in out


def test_preserves_fenced_code_blocks() -> None:
    raw = "公式 $a^2 + b^2 = c^2$，代码：\n```python\nprice = '$100'\n```"
    out = format_for_wechat(raw)
    assert "a² + b² = c²" in out
    assert "price = '$100'" in out
