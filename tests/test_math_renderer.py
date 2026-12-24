"""Tests for offline Markdown + LaTeX to PNG rendering and math detection."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from wechat_agent_bridge.math_renderer import (
    find_browser_executable,
    has_complex_math,
    render_markdown_math_to_png,
    split_tall_png_into_pages,
)


def test_has_complex_math_detection() -> None:
    assert has_complex_math("今天天气真好，适合出去散步。") is False
    assert has_complex_math("代码：\n```python\nx = '$100'\n```") is False
    assert has_complex_math("期望频率响应 $$H_d(e^{j\\omega}) = e^{-j\\alpha\\omega}$$") is True
    assert has_complex_math("系数为 $\\frac{5}{6} z^{-1}$") is True
    assert has_complex_math("已知 $X_1(z)$ 和 $X_2(z)$ 满足关系") is True


@pytest.mark.asyncio
async def test_render_fir_filter_math_to_png(tmp_path: Path) -> None:
    if not find_browser_executable():
        pytest.skip("No local Chrome/Edge found for headless rendering")

    sample_md = r"""### 窗函数法设计第一类线性相位高通 FIR 数字滤波器的步骤

**1. 确定指标，写出期望理想高通滤波器的频率响应 $H_d(e^{j\omega})$ 及单位脉冲响应 $h_d(n)$**

设通带截止频率为 $\omega_p$，阻带截止频率为 $\omega_s$（高通时 $\omega_s < \omega_p$），过渡带宽 $\Delta\omega = \omega_p - \omega_s$，理想截止频率取过渡带中点：

$$\omega_c = \frac{\omega_p + \omega_s}{2}$$

第一类线性相位要求 $h(n)$ 偶对称，延时常数 $\alpha = \frac{N - 1}{2}$（$N$ 为奇数，$\alpha$ 为整数）：

$$H_d(e^{j\omega}) = \begin{cases} e^{-j\alpha\omega}, & \omega_c \le |\omega| \le \pi \\ 0, & |\omega| < \omega_c \end{cases}$$

对其作离散时间傅里叶逆变换（IDTFT）：

$$h_d(n) = \frac{1}{2\pi} \int_{-\pi}^{\pi} H_d(e^{j\omega}) e^{j\omega n} \, d\omega = \begin{cases} -\dfrac{\sin[\omega_c(n-\alpha)]}{\pi(n-\alpha)}, & n \ne \alpha \\[8pt] 1 - \dfrac{\omega_c}{\pi}, & n = \alpha \end{cases}$$
"""
    png_path = await render_markdown_math_to_png(sample_md, tmp_path)
    assert png_path.is_file()
    assert png_path.stat().st_size > 20_000
    with Image.open(png_path) as img:
        w, h = img.size
        assert w == 1640  # 820 * 2x Retina scale
        assert 400 < h < 4000


def test_split_tall_png_into_pages_avoids_slicing_content_bands(tmp_path: Path) -> None:
    src = tmp_path / "math_tall.png"
    width, height = 1640, 4600
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Paint dark text-like bands (80px tall) separated by 40px pure-white gaps
    for y in range(60, height - 100, 120):
        draw.rectangle([160, y, width - 160, y + 80], fill=(31, 41, 55))
    img.save(src, format="PNG")

    pages = split_tall_png_into_pages(src, max_page_height=1800)
    assert len(pages) >= 2
    assert not src.exists()
    for idx, p in enumerate(pages):
        assert p.is_file()
        assert p.name.endswith(f"_p{idx + 1}.png")
        with Image.open(p) as page_img:
            pw, ph = page_img.size
            assert pw == width
            assert ph <= 2200
            # Verify the very top/bottom content edge of cut pages wasn't sliced mid-band
            if idx > 0:
                px = page_img.getpixel((width // 2, 38))
                assert px[0] >= 240 and px[1] >= 240 and px[2] >= 240


def test_split_short_png_stays_single_page(tmp_path: Path) -> None:
    src = tmp_path / "math_short.png"
    Image.new("RGB", (1640, 1500), (255, 255, 255)).save(src, format="PNG")
    pages = split_tall_png_into_pages(src, max_page_height=2400)
    assert pages == [src]
    assert src.is_file()
