#!/usr/bin/env python3
"""
自动化项目证据截图工具（Web 界面 / 本地前端服务 / CLI 终端实测输出）

设计目标：
1. 全自动截取真实项目界面或命令行实测输出，输出高分屏 PNG 供公众号正文直接嵌入；
2. 优先使用可选 Playwright（支持 CSS 选择器精准裁切），无 Playwright 时自动回退本机 Chrome / Edge / Brave / Chromium 无头模式，零强制第三方依赖；
3. 自动脱敏本地主目录路径与敏感密钥（API Key / Secret / Token）；
4. 截不到、超时、非 2xx 页面或环境不支持时返回非零退出码并清理残留文件——由上层 Skill 静默跳过，绝不留破损图片或要求用户手动补图。

用法:
    # 1. 截取在线页面或本地 HTML 文件
    python3 tools/capture_screenshot.py url https://example.com --out assets/ui.png
    python3 tools/capture_screenshot.py url ./demo.html --selector "#app" --out assets/card.png

    # 2. 自动拉起本地预览服务、等待端口就绪后截图，并自动清理进程组
    python3 tools/capture_screenshot.py url http://127.0.0.1:4173 --serve-cmd "npm run preview -- --port 4173" --serve-cwd ../my-app --out assets/app.png

    # 3. 自动执行只读/验证命令并将真实输出渲染为高清终端实测图
    python3 tools/capture_screenshot.py cmd "python3 tools/publish_to_wechat.py examples/demo-article.md --check" --out assets/check.png
"""

import argparse
import html
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MIN_VALID_PNG_BYTES = 2048
_ANSI_ESCAPE_RE = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
_SECRET_PATTERNS = (
    (re.compile(r'(?i)(Bearer\s+)[A-Za-z0-9._\-]{10,}'), r'\1****'),
    (re.compile(r'\b(sk-[A-Za-z0-9_-]{10,})\b'), 'sk-****'),
    (re.compile(r'\b(gh[pousr]_[A-Za-z0-9]{10,})\b'), 'gh*_****'),
    (re.compile(r'\b(wx[0-9a-fA-F]{14,18})\b'), lambda m: m.group(1)[:4] + '****' + m.group(1)[-4:]),
    (
        re.compile(
            r'(?i)((?:app_secret|secret|password|passwd|api_key|apikey|access_token)\s*[=:]\s*)(["\']?)([^\s"\',;]{6,})\2'
        ),
        r'\1\2****\2',
    ),
)


def strip_ansi(text: str) -> str:
    """移除终端 ANSI 颜色与控制转义序列，保留干净可读文本。"""
    cleaned = _ANSI_ESCAPE_RE.sub('', text or '').replace('\r\n', '\n')
    # 处理回车覆盖进度条（仅保留同行最后一次覆盖内容）
    out_lines = []
    for raw_line in cleaned.split('\n'):
        if '\r' in raw_line:
            parts = [p for p in raw_line.split('\r') if p]
            out_lines.append(parts[-1] if parts else '')
        else:
            out_lines.append(raw_line)
    return '\n'.join(out_lines)


def redact_sensitive_text(text: str, home_dir: str = None) -> str:
    """自动将本机用户主目录替换为 ~，并脱敏常见密钥/Token，防止截图泄露隐私。"""
    if not text:
        return ''
    result = text
    resolved_home = (home_dir or str(Path.home())).rstrip('/')
    if resolved_home and resolved_home != '/':
        result = result.replace(resolved_home, '~')
    for pattern, repl in _SECRET_PATTERNS:
        result = pattern.sub(repl, result)
    return result


def clamp_terminal_lines(text: str, max_lines: int = 28, max_cols: int = 92) -> str:
    """限制终端截图行数与单行字符宽度，保证手机端公众号阅读字号清晰不拥挤。"""
    lines = (text or '').strip('\n').splitlines()
    trimmed = []
    for line in lines:
        expanded = line.expandtabs(4).rstrip()
        if len(expanded) > max_cols:
            expanded = expanded[: max_cols - 1] + '…'
        trimmed.append(expanded)
    if len(trimmed) > max_lines:
        head_count = max(4, max_lines - 5)
        omitted = len(trimmed) - max_lines + 1
        trimmed = (
            trimmed[:head_count]
            + [f'…（中间省略 {omitted} 行输出）…']
            + trimmed[-4:]
        )
    return '\n'.join(trimmed)


def find_chromium_binary() -> str:
    """跨平台查找本机可用的 Chromium 内核浏览器可执行文件。"""
    env_bin = os.environ.get('CHROME_BIN') or os.environ.get('BROWSER_BIN')
    if env_bin and Path(env_bin).is_file():
        return env_bin

    for cmd_name in (
        'google-chrome',
        'google-chrome-stable',
        'chromium',
        'chromium-browser',
        'microsoft-edge',
        'brave-browser',
    ):
        found = shutil.which(cmd_name)
        if found:
            return found

    mac_candidates = (
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/Applications/Chromium.app/Contents/MacOS/Chromium',
        '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser',
        '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    )
    for candidate in mac_candidates:
        if Path(candidate).is_file():
            return candidate
    return ''


def inspect_png_dimensions(png_path: Path) -> tuple:
    """校验 PNG 文件头并读取宽高像素，返回 (width, height)；非法 PNG 抛出 ValueError。"""
    if not png_path.is_file():
        raise ValueError(f"截图文件未生成：{png_path}")
    size = png_path.stat().st_size
    if size < MIN_VALID_PNG_BYTES:
        raise ValueError(f"截图体积过小（{size} bytes），疑似空白或加载失败页")
    header = png_path.read_bytes()[:24]
    if len(header) < 24 or header[:8] != b'\x89PNG\r\n\x1a\n' or header[12:16] != b'IHDR':
        raise ValueError(f"输出文件不是合法 PNG：{png_path}")
    width, height = struct.unpack('>II', header[16:24])
    if width < 100 or height < 60:
        raise ValueError(f"截图尺寸异常（{width}x{height}）")
    return width, height


_ALLOWED_LOCAL_WEB_SUFFIXES = ('.html', '.htm', '.xhtml', '.svg')


def normalize_url_or_file(target: str) -> str:
    """支持 http(s):// URL 或受白名单保护的本地网页文件（自动转为 file:// URI）。"""
    stripped = target.strip()
    if stripped.startswith(('http://', 'https://')):
        return stripped
    if stripped.startswith('file://'):
        parsed_path = Path(urllib.parse.unquote(urllib.parse.urlparse(stripped).path))
        if parsed_path.suffix.lower() not in _ALLOWED_LOCAL_WEB_SUFFIXES:
            raise ValueError(
                f"本地截图仅允许网页文件（{', '.join(_ALLOWED_LOCAL_WEB_SUFFIXES)}），已拒绝：{target}"
            )
        if not parsed_path.is_file():
            raise FileNotFoundError(f"目标本地文件不存在：{target}")
        return stripped
    local_path = Path(stripped).expanduser().resolve()
    if local_path.suffix.lower() not in _ALLOWED_LOCAL_WEB_SUFFIXES:
        raise ValueError(
            f"本地截图仅允许网页文件（{', '.join(_ALLOWED_LOCAL_WEB_SUFFIXES)}），已拒绝：{target}"
        )
    if not local_path.is_file():
        raise FileNotFoundError(f"目标本地文件不存在：{target}")
    return local_path.as_uri()


def _wait_for_port_or_url(url: str, timeout_sec: float = 15.0) -> None:
    """轮询等待本地启动的服务端口就绪并返回非 5xx 响应。"""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or '127.0.0.1'
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    deadline = time.monotonic() + timeout_sec
    last_err = None

    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                req = urllib.request.Request(url, headers={'User-Agent': 'WeChat-Insight-Capture/1.0'})
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    if resp.status < 500:
                        return
        except Exception as e:
            last_err = e
        time.sleep(0.35)

    raise RuntimeError(f"等待服务就绪超时（{url}）：{last_err}")


def _terminate_process_group(proc: subprocess.Popen) -> None:
    """安全终止临时拉起的本地开发服务整个进程组，杜绝残留孤儿进程。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            os.killpg(pgid, signal.SIGKILL)
            proc.wait(timeout=2.0)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _capture_with_playwright(
    url: str,
    out_path: Path,
    width: int = 1280,
    height: int = 800,
    selector: str = None,
    wait_ms: int = 800,
    scale: int = 2,
) -> bool:
    """优先尝试用本机已安装的 Python Playwright 截图（支持元素级精准裁切与 HTTP 状态校验）。

    若未安装 playwright 或浏览器驱动未就绪，返回 False 以便无缝回退到系统 Chrome CLI。
    """
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError:
        return False

    chrome_bin = find_chromium_binary()
    try:
        with sync_playwright() as p:
            launch_kwargs = {'headless': True}
            try:
                browser = p.chromium.launch(**launch_kwargs)
            except Exception:
                if not chrome_bin:
                    return False
                launch_kwargs['executable_path'] = chrome_bin
                browser = p.chromium.launch(**launch_kwargs)

            try:
                context = browser.new_context(
                    viewport={'width': width, 'height': height},
                    device_scale_factor=scale,
                )
                page = context.new_page()
                resp = page.goto(url, wait_until='networkidle', timeout=20000)
                if resp is not None and resp.status >= 400:
                    raise RuntimeError(f"页面返回异常 HTTP 状态码：{resp.status}")
                if wait_ms > 0:
                    page.wait_for_timeout(wait_ms)

                # 检测典型登录拦截或验证码页，避免把无效登录框截进文章
                title_lower = (page.title() or '').lower()
                if any(bad in title_lower for bad in ('just a moment', 'attention required', 'access denied', '404 not found')):
                    raise RuntimeError(f"页面疑似被拦截或 404（title={page.title()!r}）")

                out_path.parent.mkdir(parents=True, exist_ok=True)
                if selector:
                    loc = page.locator(selector).first
                    loc.wait_for(state='visible', timeout=5000)
                    loc.screenshot(path=str(out_path))
                else:
                    page.screenshot(path=str(out_path), full_page=False)
                return True
            finally:
                browser.close()
    except RuntimeError:
        raise
    except Exception:
        return False


def _capture_with_chrome_cli(
    url: str,
    out_path: Path,
    width: int = 1280,
    height: int = 800,
    wait_ms: int = 1500,
    scale: int = 2,
) -> None:
    """使用系统自带 Chrome / Edge / Brave / Chromium 无头命令行直接输出高分屏截图。"""
    chrome_bin = find_chromium_binary()
    if not chrome_bin:
        raise RuntimeError("当前环境未检测到 Playwright 或 Chrome/Edge/Brave/Chromium 浏览器，无法自动截图")

    # 在线 URL 先做一次快速 HTTP 可达性校验，避免把 Chrome 默认错误页截下来
    if url.startswith(('http://', 'https://')):
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 WeChat-Insight-Skill'})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"目标地址返回 HTTP {resp.status}：{url}")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"目标地址返回 HTTP {e.code}：{url}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"目标地址无法访问（{url}）：{e}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    budget = max(1000, wait_ms)
    tmp_profile = tempfile.mkdtemp(prefix='wechat_shot_profile_')
    try:
        for headless_flag in ('--headless=new', '--headless'):
            cmd = [
                chrome_bin,
                headless_flag,
                '--disable-gpu',
                '--no-first-run',
                '--no-default-browser-check',
                '--hide-scrollbars',
                f'--user-data-dir={tmp_profile}',
                f'--window-size={width},{height}',
                f'--force-device-scale-factor={scale}',
                f'--virtual-time-budget={budget}',
                f'--screenshot={out_path}',
                url,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size >= MIN_VALID_PNG_BYTES:
                return
        raise RuntimeError("浏览器无头截图未生成有效图片")
    finally:
        shutil.rmtree(tmp_profile, ignore_errors=True)


def capture_url_screenshot(
    target: str,
    output_path: str,
    width: int = 1280,
    height: int = 800,
    selector: str = None,
    wait_ms: int = 1000,
    serve_cmd: str = None,
    serve_cwd: str = None,
) -> dict:
    """截取在线网页、本地 HTML 或自动拉起的本地开发预览页，失败时清理残留文件并抛异常。"""
    out_path = Path(output_path).expanduser().resolve()
    server_proc = None
    try:
        if serve_cmd:
            server_proc = subprocess.Popen(
                serve_cmd,
                shell=True,
                cwd=serve_cwd or None,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            url = normalize_url_or_file(target)
            _wait_for_port_or_url(url, timeout_sec=20.0)
        else:
            url = normalize_url_or_file(target)

        used_engine = 'playwright'
        ok = _capture_with_playwright(
            url=url,
            out_path=out_path,
            width=width,
            height=height,
            selector=selector,
            wait_ms=wait_ms,
        )
        if not ok:
            used_engine = 'chromium-cli'
            _capture_with_chrome_cli(
                url=url,
                out_path=out_path,
                width=width,
                height=height,
                wait_ms=max(1200, wait_ms),
            )

        px_w, px_h = inspect_png_dimensions(out_path)
        return {
            'path': str(out_path),
            'width': px_w,
            'height': px_h,
            'bytes': out_path.stat().st_size,
            'engine': used_engine,
        }
    except Exception:
        if out_path.exists():
            try:
                out_path.unlink()
            except OSError:
                pass
        raise
    finally:
        _terminate_process_group(server_proc)


def build_terminal_card_html(command_display: str, output_text: str, title: str = 'Terminal') -> str:
    """构建紧凑高对比度 macOS 终端实测卡片 HTML，适合手机端公众号清晰阅读。"""
    safe_title = html.escape(title or 'Terminal')
    safe_cmd = html.escape(command_display.strip())
    safe_out = html.escape(output_text)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #F6F5F1;
    padding: 24px;
    display: inline-block;
    min-width: 780px;
    max-width: 900px;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
  }}
  #capture-frame {{
    background: #F6F5F1;
    padding: 4px;
  }}
  .window {{
    background: #1E1E2E;
    border-radius: 14px;
    border: 1px solid #313244;
    box-shadow: 0 14px 34px rgba(15, 23, 42, 0.18);
    overflow: hidden;
  }}
  .titlebar {{
    height: 38px;
    background: #181825;
    border-bottom: 1px solid #313244;
    display: flex;
    align-items: center;
    padding: 0 16px;
    position: relative;
  }}
  .dots {{ display: flex; gap: 8px; }}
  .dot {{ width: 12px; height: 12px; border-radius: 50%; }}
  .dot.r {{ background: #F38BA8; }}
  .dot.y {{ background: #F9E2AF; }}
  .dot.g {{ background: #A6E3A1; }}
  .title {{
    position: absolute;
    left: 50%;
    transform: translateX(-50%);
    color: #9399B2;
    font-size: 12.5px;
    font-weight: 500;
    letter-spacing: 0.02em;
  }}
  .content {{
    padding: 18px 22px 22px;
    font-family: "SF Mono", "JetBrains Mono", Menlo, Consolas, "PingFang SC", monospace;
    font-size: 13.5px;
    line-height: 1.68;
    color: #CDD6F4;
    white-space: pre-wrap;
    word-break: break-all;
  }}
  .prompt {{
    color: #A6E3A1;
    font-weight: 600;
    margin-bottom: 10px;
  }}
  .prompt span {{ color: #89B4FA; }}
  .stdout {{ color: #E2E8F0; }}
</style>
</head>
<body>
  <div id="capture-frame">
    <div class="window">
      <div class="titlebar">
        <div class="dots"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span></div>
        <div class="title">{safe_title}</div>
      </div>
      <div class="content"><div class="prompt">$ <span>{safe_cmd}</span></div><div class="stdout">{safe_out}</div></div>
    </div>
  </div>
</body>
</html>"""


def capture_command_screenshot(
    command: str,
    output_path: str,
    cwd: str = None,
    title: str = '实测终端输出',
    timeout_sec: float = 20.0,
    max_lines: int = 28,
    allow_nonzero: bool = False,
) -> dict:
    """运行验证命令，自动清洗 ANSI 与敏感信息，并渲染为高清终端实测截图。"""
    proc = subprocess.run(
        command,
        shell=True,
        cwd=cwd or None,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
    )
    if proc.returncode != 0 and not allow_nonzero:
        raise RuntimeError(
            f"命令退出码非 0（exit={proc.returncode}），放弃生成项目截图：{proc.stderr.strip()[:200]}"
        )

    combined = proc.stdout or ''
    if proc.stderr and proc.stderr.strip():
        combined = (combined.rstrip() + '\n' + proc.stderr.strip()).strip()
    cleaned = redact_sensitive_text(strip_ansi(combined))
    clamped = clamp_terminal_lines(cleaned, max_lines=max_lines)
    if not clamped.strip():
        raise RuntimeError("命令没有任何可见文本输出，放弃生成空白终端截图")

    display_cmd = redact_sensitive_text(command.strip())
    card_html = build_terminal_card_html(display_cmd, clamped, title=title)
    line_total = len(clamped.splitlines()) + 2
    est_height = max(240, min(980, 130 + line_total * 24))

    fd, tmp_html_name = tempfile.mkstemp(prefix='wechat_term_card_', suffix='.html')
    os.close(fd)
    tmp_html = Path(tmp_html_name)
    try:
        tmp_html.write_text(card_html, encoding='utf-8')
        return capture_url_screenshot(
            target=str(tmp_html),
            output_path=output_path,
            width=860,
            height=est_height,
            selector='#capture-frame',
            wait_ms=150,
        )
    finally:
        try:
            if tmp_html.exists():
                tmp_html.unlink()
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(
        description='微信公众号文章真实项目截图自动采集工具（失败时安全退出不留空图）'
    )
    subparsers = parser.add_subparsers(dest='mode', required=True)

    p_url = subparsers.add_parser('url', help='截取在线页面、本地 HTML 或自动拉起的本地前端服务')
    p_url.add_argument('target', help='目标 URL（http/https）或本地 HTML 文件路径')
    p_url.add_argument('--out', required=True, help='输出 PNG 图片路径')
    p_url.add_argument('--width', type=int, default=1280, help='视口宽度（默认 1280，手机视图可传 390）')
    p_url.add_argument('--height', type=int, default=800, help='视口高度（默认 800）')
    p_url.add_argument('--mobile', action='store_true', help='使用 390x844 手机视口截图')
    p_url.add_argument('--selector', help='可选 CSS 选择器，精准裁切指定组件区域（Playwright 可用时生效）')
    p_url.add_argument('--wait-ms', type=int, default=1000, help='页面加载后额外等待毫秒数（默认 1000）')
    p_url.add_argument('--serve-cmd', help='可选：截图前临时拉起本地服务的命令（截图后自动销毁整个进程组）')
    p_url.add_argument('--serve-cwd', help='可选：本地服务启动工作目录')

    p_cmd = subparsers.add_parser('cmd', help='自动执行命令并将脱敏后的真实输出渲染为高清终端截图')
    p_cmd.add_argument('command', help='要执行的只读/验证命令字符串')
    p_cmd.add_argument('--out', required=True, help='输出 PNG 图片路径')
    p_cmd.add_argument('--cwd', help='命令执行工作目录')
    p_cmd.add_argument('--title', default='实测终端输出', help='终端窗口标题栏文字')
    p_cmd.add_argument('--timeout', type=float, default=20.0, help='命令执行超时秒数（默认 20s）')
    p_cmd.add_argument('--max-lines', type=int, default=28, help='最大保留输出行数（默认 28）')
    p_cmd.add_argument('--allow-nonzero', action='store_true', help='允许展示非 0 退出码报错现象（用于踩坑复盘）')

    args = parser.parse_args()

    try:
        if args.mode == 'url':
            w = 390 if args.mobile else args.width
            h = 844 if args.mobile else args.height
            info = capture_url_screenshot(
                target=args.target,
                output_path=args.out,
                width=w,
                height=h,
                selector=args.selector,
                wait_ms=args.wait_ms,
                serve_cmd=args.serve_cmd,
                serve_cwd=args.serve_cwd,
            )
        else:
            info = capture_command_screenshot(
                command=args.command,
                output_path=args.out,
                cwd=args.cwd,
                title=args.title,
                timeout_sec=args.timeout,
                max_lines=args.max_lines,
                allow_nonzero=args.allow_nonzero,
            )
        print(
            f"[OK] 自动项目截图已生成：{info['path']} "
            f"（{info['width']}x{info['height']}px, {info['bytes'] // 1024}KB, engine={info['engine']}）"
        )
    except Exception as e:
        print(f"[SKIP] 自动项目截图未生成（请按规则直接跳过，不要让用户手动补图）：{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
