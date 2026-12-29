"""Offline Markdown + LaTeX to high-DPI PNG renderer for WeChat math replies.

Uses bundled offline KaTeX + marked.js with local Chrome/Edge headless and
Pillow auto-cropping to produce textbook-grade Retina PNG cards with zero
external network dependency.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from PIL import Image, ImageDraw

ASSETS_DIR = Path(__file__).parent / "assets"
KATEX_DIR = ASSETS_DIR / "katex"
CANVAS_BG_HEX = "#f4f6f9"
CANVAS_BG_RGB = (244, 246, 249)

_COMPLEX_LATEX_RE = re.compile(
    r"\\(?:d|t)?frac\s*\{"
    r"|\\int\b|\\sum\b|\\prod\b|\\lim\b|\\sqrt\s*\{"
    r"|\\begin\s*\{|\\left\b|\\right\b|\\partial\b|\\nabla\b"
    r"|\\omega\b|\\alpha\b|\\beta\b|\\gamma\b|\\delta\b|\\pi\b|\\theta\b|\\sigma\b"
    r"|\\sin\b|\\cos\b|\\tan\b|\\ln\b|\\log\b|\\exp\b"
)
_DISPLAY_MATH_RE = re.compile(r"\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]")
_INLINE_MATH_RE = re.compile(r"(?<!\$)\$(?!\s)([^\n$]+?)(?<!\s)\$(?!\$)|\\\((.+?)\\\)")


def has_complex_math(text: str) -> bool:
    """Return True when the reply contains math formulas worth rendering as an image."""
    if not text:
        return False
    # Ignore fenced code blocks when checking for math formulas
    no_code = re.sub(r"```[\s\S]*?```", "", text)
    if _DISPLAY_MATH_RE.search(no_code):
        return True
    if _COMPLEX_LATEX_RE.search(no_code):
        return True
    inline_matches = _INLINE_MATH_RE.findall(no_code)
    script_hits = sum(
        1 for m in inline_matches if any(ch in (m[0] or m[1]) for ch in ("^", "_", "\\"))
    )
    return script_hits >= 2


def find_browser_executable() -> str | None:
    """Locate local Chrome / Edge / Chromium binary for headless rendering."""
    env_override = os.environ.get("CHROME_PATH", "").strip()
    if env_override and Path(env_override).is_file():
        return env_override

    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for path in candidates:
        if Path(path).is_file():
            return path

    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <link rel="stylesheet" href="__KATEX_CSS__" />
  <script src="__MARKED_JS__"></script>
  <script src="__KATEX_JS__"></script>
  <script src="__AUTO_RENDER_JS__"></script>
  <style>
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      background: __CANVAS_BG__;
      font-family: "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", "Noto Sans SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: #1f2937;
      -webkit-font-smoothing: antialiased;
    }
    .wrap {
      width: 780px;
      padding: 28px 24px 36px;
      margin: 0 auto;
    }
    .card {
      background: #ffffff;
      border: 1px solid #e5e7eb;
      border-radius: 16px;
      padding: 28px 34px 32px;
      box-shadow: 0 4px 18px rgba(15, 23, 42, 0.06);
      font-size: 16.5px;
      line-height: 1.78;
    }
    .card h1 { font-size: 22px; margin: 0 0 14px; color: #111827; border-bottom: 2px solid #e5e7eb; padding-bottom: 8px; }
    .card h2 { font-size: 19px; margin: 20px 0 10px; color: #111827; }
    .card h3 { font-size: 17px; margin: 16px 0 8px; color: #1e3a8a; }
    .card p { margin: 10px 0; }
    .card ul, .card ol { margin: 8px 0 12px; padding-left: 24px; }
    .card li { margin: 5px 0; }
    .card blockquote {
      margin: 12px 0;
      padding: 10px 16px;
      border-left: 4px solid #07c160;
      background: #f0fdf4;
      border-radius: 0 8px 8px 0;
      color: #166534;
    }
    .card code {
      background: #f3f4f6;
      padding: 2px 6px;
      border-radius: 5px;
      font-family: Consolas, "Courier New", monospace;
      font-size: 14.5px;
    }
    .card pre {
      background: #111827;
      color: #f9fafb;
      padding: 14px 16px;
      border-radius: 10px;
      overflow-x: auto;
      font-size: 14px;
      line-height: 1.55;
    }
    .card pre code { background: transparent; padding: 0; color: inherit; }
    .card table {
      width: 100%;
      border-collapse: collapse;
      margin: 14px 0;
      font-size: 15px;
    }
    .card th, .card td {
      border: 1px solid #d1d5db;
      padding: 8px 12px;
      text-align: left;
    }
    .card th { background: #f9fafb; font-weight: 600; }
    .card hr { border: none; border-top: 1px solid #e5e7eb; margin: 18px 0; }
    .katex-display {
      margin: 14px 0 !important;
      padding: 10px 14px;
      background: #f8fafc;
      border-radius: 10px;
      border: 1px solid #eef2f7;
      overflow-x: auto;
    }
    .katex { font-size: 1.08em !important; }
    .footer {
      margin-top: 18px;
      padding-top: 10px;
      border-top: 1px dashed #e5e7eb;
      font-size: 12.5px;
      color: #9ca3af;
      text-align: right;
    }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div id="content"></div>
      <div class="footer">__FOOTER_TEXT__</div>
    </div>
  </div>
  <script>
    const rawMd = __ENCODED_MD__;
    const mathBlocks = [];
    function stash(match) {
      const idx = mathBlocks.length;
      mathBlocks.push(match);
      return `@@MATHBLOCK_${idx}@@`;
    }
    let protectedMd = rawMd
      .replace(/```[\s\S]*?```/g, stash)
      .replace(/\$\$[\s\S]+?\$\$/g, stash)
      .replace(/\\\[[\s\S]+?\\\]/g, stash)
      .replace(/\\\([\s\S]+?\\\)/g, stash)
      .replace(/(?<!\$)\$(?!\s)([^\n$]+?)(?<!\s)\$(?!\$)/g, stash);

    let html = marked.parse(protectedMd, { breaks: true, gfm: true });
    html = html.replace(/@@MATHBLOCK_(\d+)@@/g, (_, i) => {
      const original = mathBlocks[Number(i)];
      if (original.startsWith('```')) {
        return marked.parse(original, { gfm: true });
      }
      return original
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
    });

    const container = document.getElementById('content');
    container.innerHTML = html;
    renderMathInElement(container, {
      delimiters: [
        { left: '$$', right: '$$', display: true },
        { left: '\\[', right: '\\]', display: true },
        { left: '\\(', right: '\\)', display: false },
        { left: '$', right: '$', display: false }
      ],
      throwOnError: false,
      strict: false
    });
  </script>
</body>
</html>"""


def build_render_html(
    markdown_text: str,
    footer_text: str = "WeChat Agent Bridge · 高清公式排版",
) -> str:
    """Build a self-contained offline HTML document rendering Markdown + KaTeX."""
    katex_css = (KATEX_DIR / "katex.min.css").resolve().as_uri()
    katex_js = (KATEX_DIR / "katex.min.js").resolve().as_uri()
    auto_render_js = (KATEX_DIR / "auto-render.min.js").resolve().as_uri()
    marked_js = (ASSETS_DIR / "marked.min.js").resolve().as_uri()
    encoded_md = json.dumps(markdown_text, ensure_ascii=False)
    safe_footer = (
        footer_text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )

    return (
        _HTML_TEMPLATE.replace("__KATEX_CSS__", katex_css)
        .replace("__MARKED_JS__", marked_js)
        .replace("__KATEX_JS__", katex_js)
        .replace("__AUTO_RENDER_JS__", auto_render_js)
        .replace("__CANVAS_BG__", CANVAS_BG_HEX)
        .replace("__ENCODED_MD__", encoded_md)
        .replace("__FOOTER_TEXT__", safe_footer)
    )


def _crop_bottom_canvas(png_path: Path, bottom_padding: int = 44) -> None:
    """Trim unused bottom background space from a tall headless screenshot."""
    with Image.open(png_path) as img:
        rgb = img.convert("RGB")
        width, height = rgb.size
        pixels = rgb.load()
        bg_r, bg_g, bg_b = CANVAS_BG_RGB

        last_content_y = 0
        # Scan from bottom upward (stepping by 2px for speed) to find last non-bg row
        for y in range(height - 1, -1, -2):
            row_has_content = False
            for x in range(0, width, 4):
                r, g, b = pixels[x, y]
                if abs(r - bg_r) > 6 or abs(g - bg_g) > 6 or abs(b - bg_b) > 6:
                    row_has_content = True
                    break
            if row_has_content:
                last_content_y = y
                break

        if last_content_y > 0:
            crop_h = min(height, last_content_y + bottom_padding)
            cropped = img.crop((0, 0, width, crop_h))
            cropped.save(png_path, format="PNG", optimize=True)


def _find_safe_cut_y(
    rgb: Image.Image,
    y_start: int,
    max_page_height: int,
) -> int:
    """Find a clean horizontal cut row near `y_start + max_page_height` without slicing text or formulas."""
    width, height = rgb.size
    target = min(height, y_start + max_page_height)
    if target >= height:
        return height

    pixels = rgb.load()
    x_left = max(0, int(width * 0.12))
    x_right = min(width, int(width * 0.88))
    x_step = 3

    def _classify_row(y: int) -> tuple[bool, bool, int]:
        pure_white = True
        ink_pixels = 0
        for x in range(x_left, x_right, x_step):
            r, g, b = pixels[x, y]
            if r < 252 or g < 252 or b < 252:
                pure_white = False
            if min(r, g, b) < 230 or (max(r, g, b) - min(r, g, b)) > 16:
                ink_pixels += 1
        return pure_white, (ink_pixels == 0), ink_pixels

    # Priority 1: nearest pure-white card gap (>= 10px tall, safely outside text/boxes/formulas)
    min_y_p1 = min(target - 1, y_start + int(max_page_height * 0.45))
    white_run = 0
    for y in range(target, min_y_p1 - 1, -1):
        is_white, _, _ = _classify_row(y)
        if is_white:
            white_run += 1
        else:
            if white_run >= 10:
                return y + 1 + white_run // 2
            white_run = 0
    if white_run >= 10:
        return min_y_p1 + white_run // 2

    # Priority 2: nearest ink-free row band (>= 8px tall, e.g. inside a very tall shaded block)
    min_y_p2 = min(target - 1, y_start + int(max_page_height * 0.55))
    clear_run = 0
    best_y = target
    best_ink = 10**9
    for y in range(target, min_y_p2 - 1, -1):
        _, is_clear, ink = _classify_row(y)
        if ink < best_ink:
            best_ink = ink
            best_y = y
        if is_clear:
            clear_run += 1
        else:
            if clear_run >= 8:
                return y + 1 + clear_run // 2
            clear_run = 0
    if clear_run >= 8:
        return min_y_p2 + clear_run // 2

    return best_y


def _draw_page_dots(canvas: Image.Image, page_idx: int, total_pages: int) -> None:
    """Draw minimalist WeChat-green pagination pill dots centered at bottom of a split page."""
    if total_pages <= 1:
        return
    draw = ImageDraw.Draw(canvas)
    width, height = canvas.size
    dot_h = 10
    active_w = 28
    inactive_w = 10
    gap = 10
    total_w = active_w + (total_pages - 1) * inactive_w + (total_pages - 1) * gap
    x = (width - total_w) // 2
    y = height - 26
    for idx in range(total_pages):
        w = active_w if idx == page_idx else inactive_w
        color = (7, 193, 96) if idx == page_idx else (203, 213, 225)
        draw.rounded_rectangle([x, y, x + w, y + dot_h], radius=dot_h // 2, fill=color)
        x += w + gap


def split_tall_png_into_pages(
    png_path: Path,
    *,
    max_page_height: int = 2400,
    tail_tolerance: int = 260,
) -> list[Path]:
    """Split a tall rendered math card PNG into crisp, WeChat-friendly pages without cutting text."""
    if max_page_height <= 0:
        return [png_path]

    with Image.open(png_path) as raw_img:
        rgb = raw_img.convert("RGB")
        width, height = rgb.size
        if height <= max_page_height + tail_tolerance:
            return [png_path]

        cuts: list[tuple[int, int]] = []
        y = 0
        while y < height:
            if height - y <= max_page_height + tail_tolerance:
                cuts.append((y, height))
                break
            cut_y = _find_safe_cut_y(rgb, y, max_page_height)
            if cut_y <= y + 100:
                cut_y = min(height, y + max_page_height)
            cuts.append((y, cut_y))
            y = cut_y

        if len(cuts) <= 1:
            return [png_path]

        total = len(cuts)
        page_paths: list[Path] = []
        stem = png_path.stem
        parent = png_path.parent

        for idx, (y0, y1) in enumerate(cuts):
            crop = rgb.crop((0, y0, width, y1))
            top_pad = 36 if idx > 0 else 0
            # Always reserve clean bottom padding for pagination pill dots
            bottom_pad = 48 if idx < total - 1 else 30
            page_h = top_pad + crop.height + bottom_pad
            canvas = Image.new("RGB", (width, page_h), CANVAS_BG_RGB)
            canvas.paste(crop, (0, top_pad))
            draw = ImageDraw.Draw(canvas)
            if idx > 0:
                draw.line([(48, top_pad), (width - 48, top_pad)], fill=(229, 231, 235), width=2)
            if idx < total - 1:
                y_bot = top_pad + crop.height
                draw.line([(48, y_bot), (width - 48, y_bot)], fill=(229, 231, 235), width=2)
            _draw_page_dots(canvas, idx, total)

            page_path = (parent / f"{stem}_p{idx + 1}.png").resolve()
            canvas.save(page_path, format="PNG", optimize=True)
            page_paths.append(page_path)

    png_path.unlink(missing_ok=True)
    return page_paths


async def render_markdown_math_to_png(
    markdown_text: str,
    output_dir: Path,
    *,
    width: int = 820,
    max_height: int = 6400,
    footer_text: str = "WeChat Agent Bridge · 高清公式排版",
) -> Path:
    """Render Markdown + LaTeX into a crisp 2x Retina PNG image."""
    browser = find_browser_executable()
    if not browser:
        raise RuntimeError("未找到本机 Chrome / Edge 浏览器，无法渲染高清公式图片。")
    if not (KATEX_DIR / "katex.min.js").is_file() or not (ASSETS_DIR / "marked.min.js").is_file():
        raise RuntimeError("缺少离线 KaTeX / marked 渲染资源。")

    output_dir.mkdir(parents=True, exist_ok=True)
    out_png = (output_dir / f"math_{uuid.uuid4().hex[:8]}.png").resolve()

    env_tmp = os.environ.get("TEMP_RENDER_DIR", "").strip()
    if env_tmp:
        tmp_root = Path(env_tmp)
    elif os.name == "nt" and Path("D:/").exists():
        tmp_root = Path("D:/temp")
    else:
        tmp_root = Path(tempfile.gettempdir())
    tmp_root.mkdir(parents=True, exist_ok=True)
    html_file = (tmp_root / f"render_{uuid.uuid4().hex[:8]}.html").resolve()
    html_file.write_text(build_render_html(markdown_text, footer_text=footer_text), encoding="utf-8")

    try:
        sub_kwargs: dict[str, object] = {}
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if flags:
                sub_kwargs["creationflags"] = flags
        proc = await asyncio.create_subprocess_exec(
            browser,
            "--headless=new",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--hide-scrollbars",
            "--force-device-scale-factor=2",
            f"--window-size={width},{max_height}",
            "--virtual-time-budget=2500",
            f"--screenshot={out_png}",
            html_file.as_uri(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **sub_kwargs,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=25.0)
        if proc.returncode != 0 or not out_png.is_file():
            err = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Headless Chrome 渲染失败 (exit={proc.returncode}): {err[:300]}")
    finally:
        html_file.unlink(missing_ok=True)

    await asyncio.to_thread(_crop_bottom_canvas, out_png)
    return out_png


async def render_markdown_math_to_pages(
    markdown_text: str,
    output_dir: Path,
    *,
    width: int = 820,
    max_height: int = 6400,
    max_page_height: int = 2400,
    footer_text: str = "WeChat Agent Bridge · 高清公式排版",
) -> list[Path]:
    """Render Markdown + LaTeX into one or more crisp paginated Retina PNG images."""
    png_path = await render_markdown_math_to_png(
        markdown_text,
        output_dir,
        width=width,
        max_height=max_height,
        footer_text=footer_text,
    )
    return await asyncio.to_thread(
        split_tall_png_into_pages,
        png_path,
        max_page_height=max_page_height,
    )
