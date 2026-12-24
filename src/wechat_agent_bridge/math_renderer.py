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
import tempfile
import uuid
from pathlib import Path

from PIL import Image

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
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=25.0)
        if proc.returncode != 0 or not out_png.is_file():
            err = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Headless Chrome 渲染失败 (exit={proc.returncode}): {err[:300]}")
    finally:
        html_file.unlink(missing_ok=True)

    await asyncio.to_thread(_crop_bottom_canvas, out_png)
    return out_png
