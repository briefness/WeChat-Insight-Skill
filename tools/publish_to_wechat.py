#!/usr/bin/env python3
"""
微信公众号成稿校验、HTML 预览与草稿发布工具
将 Markdown 文章执行确定性质量门控、转换为公众号兼容 HTML 并上传到草稿箱

用法:
    python3 publish_to_wechat.py <markdown_file> [--cover <cover_image>] [--thumb-media-id <media_id>]
                                 [--config <config_file>] [--author <author_name>] [--digest <digest_text>]
                                 [--theme warm|minimal|tech] [--no-link-footnotes]
                                 [--upload-remote-images] [--check | --html-only | --dry-run]

环境变量:
    WECHAT_APP_ID      公众号 AppID（优先于配置文件）
    WECHAT_APP_SECRET  公众号 AppSecret（优先于配置文件）
"""

import argparse
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path

INLINE_IMAGE_MAX_BYTES = 1024 * 1024        # 微信公众号 uploadimg 正文图上限 1MB
COVER_IMAGE_MAX_BYTES = 2 * 1024 * 1024     # 微信公众号永久图片素材稳妥上限 2MB（避免 40006）
CONTENT_MAX_BYTES = 1024 * 1024             # 微信公众号草稿 content 字段上限 1MB
CONTENT_MAX_CHARS = 20000                   # 微信公众号草稿正文纯字符上限 2 万字
SKILL_ROOT = Path(__file__).resolve().parents[1]

# 支持一层平衡括号的 Markdown URL 子模式（兼容维基百科或文件名如 flow(1).png）
_MD_URL_PATTERN = r'(?:[^()\s]+|\([^()\s]*\))+'
_MD_IMAGE_LINE_RE = re.compile(
    rf'^!\[([^\]]*)\]\(({_MD_URL_PATTERN})(?:\s+"[^"]*")?\)$'
)
_MD_IMAGE_INLINE_RE = re.compile(
    rf'!\[([^\]]*)\]\(({_MD_URL_PATTERN})(?:\s+"[^"]*")?\)'
)
_MD_LINK_INLINE_RE = re.compile(
    rf'\[([^\]]+)\]\(({_MD_URL_PATTERN})(?:\s+(?:"[^"]*"|&quot;.*?&quot;))?\)'
)
_HEX_COLOR_RE = re.compile(r'^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$')
_UNSAFE_SCHEME_RE = re.compile(r'^(?:javascript|vbscript|data):', re.IGNORECASE)
_EMOJI_RE = re.compile(
    r'[\U0001F300-\U0001FAFF\u2600-\u27BF]'
)


# ─── Markdown → 公众号 HTML ───────────────────────────────────────────

HTML_THEMES = {
    'warm': {
        'accent': '#F4845F',
        'quote_bg': '#FFF7F3',
        'quote_bg_end': '#FFFAF8',
        'inline_code_color': '#d6336c',
        'mark_bg': '#FEF3C7',
    },
    'minimal': {
        'accent': '#1a1a1a',
        'quote_bg': '#f7f7f7',
        'quote_bg_end': '#fafafa',
        'inline_code_color': '#333333',
        'mark_bg': '#EAEAEA',
    },
    'tech': {
        'accent': '#2563EB',
        'quote_bg': '#EFF6FF',
        'quote_bg_end': '#F8FAFC',
        'inline_code_color': '#1D4ED8',
        'mark_bg': '#DBEAFE',
    },
    'editorial': {
        'accent': '#0F766E',
        'quote_bg': '#F0FDFA',
        'quote_bg_end': '#F8FAFC',
        'inline_code_color': '#115E59',
        'mark_bg': '#CCFBF1',
    },
}

_CALLOUT_STYLES = {
    'TIP': ('实用建议', '#0F766E', '#F0FDFA', '#99F6E4'),
    'IMPORTANT': ('核心判断', '#C2410C', '#FFF7ED', '#FED7AA'),
    'WARNING': ('避坑提醒', '#B45309', '#FFFBEB', '#FDE68A'),
    'NOTE': ('补充说明', '#1D4ED8', '#EFF6FF', '#BFDBFE'),
}


def sanitize_color(color: str, fallback: str = '#F4845F') -> str:
    """校验十六进制颜色值，防止非法值破坏内联 CSS 或注入样式。"""
    if not color or not isinstance(color, str):
        return fallback
    candidate = color.strip()
    if _HEX_COLOR_RE.fullmatch(candidate):
        return candidate
    print(f"[WARN] 非法十六进制颜色值 {color!r}，回退到 {fallback}", file=sys.stderr)
    return fallback


def resolve_theme(theme: str = 'warm', primary_color: str = None) -> dict:
    """解析内置 HTML 主题，并允许合法的显式 primary_color 覆盖主色。"""
    key = (theme or 'warm').strip().lower()
    if key not in HTML_THEMES:
        print(f"[WARN] 未知主题 {theme!r}，回退到 'warm'", file=sys.stderr)
        key = 'warm'
    resolved = dict(HTML_THEMES[key])
    resolved['name'] = key
    if primary_color:
        resolved['accent'] = sanitize_color(primary_color, resolved['accent'])
    return resolved


def _is_external_wechat_link(href: str) -> bool:
    """判断链接是否为非微信公众号域名的外部 HTTP(S) 链接。"""
    if not (href.startswith('http://') or href.startswith('https://')):
        return False
    host = (urllib.parse.urlparse(href).hostname or '').lower()
    return host != 'mp.weixin.qq.com' and not host.endswith('.mp.weixin.qq.com')


def _is_wechat_cdn_image(src: str) -> bool:
    """判断远程图片 URL 是否已位于微信官方图床域名。"""
    host = (urllib.parse.urlparse(src).hostname or '').lower()
    return (
        host in ('mmbiz.qpic.cn', 'mmbiz.qlogo.cn', 'wx.qlogo.cn')
        or host.endswith('.qpic.cn')
        or host.endswith('.qlogo.cn')
    )


def _join_markdown_lines(lines: list) -> str:
    """智能拼接换行的中英文段落：中文之间直接相连，英文/数字单词之间保留空格。"""
    parts = [s.strip() for s in lines if s and s.strip()]
    if not parts:
        return ''
    out = parts[0]
    for nxt in parts[1:]:
        if out and nxt and out[-1].isascii() and out[-1].isalnum() and nxt[0].isascii() and nxt[0].isalnum():
            out += ' ' + nxt
        else:
            out += nxt
    return out


def strip_inline_markdown(text: str) -> str:
    """剥离行内 Markdown 语法，生成适合微信摘要和字数统计的纯文本。"""
    if not text:
        return ''
    code_stash = []

    def _save_code(m: re.Match) -> str:
        idx = len(code_stash)
        code_stash.append(m.group(1))
        return f'\x00PLAINCODE{idx}\x00'

    cleaned = re.sub(r'`([^`]+)`', _save_code, text)
    cleaned = _MD_IMAGE_INLINE_RE.sub('', cleaned)
    cleaned = re.sub(rf'\[([^\]]+)\]\(({_MD_URL_PATTERN})(?:\s+"[^"]*")?\)', r'\1', cleaned)
    cleaned = re.sub(r'\*\*(.+?)\*\*', r'\1', cleaned)
    cleaned = re.sub(r'(?<!\*)\*([^*]+)\*(?!\*)', r'\1', cleaned)
    cleaned = re.sub(r'~~(.+?)~~', r'\1', cleaned)
    cleaned = re.sub(r'==(.+?)==', r'\1', cleaned)
    for idx, code_txt in enumerate(code_stash):
        cleaned = cleaned.replace(f'\x00PLAINCODE{idx}\x00', code_txt)
    return re.sub(r'\s+', ' ', cleaned).strip()


def _smart_truncate(text: str, max_len: int) -> str:
    """超长时优先在句读标点处优雅截断并补省略号，避免硬劈半截词。"""
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    budget = max_len - 1
    window = text[:budget]
    # 优先在后 35% 区间寻找自然标点断点
    min_cut = max(1, int(budget * 0.65))
    for idx in range(len(window) - 1, min_cut - 1, -1):
        if window[idx] in '。！？；，、,.!?;':
            return window[:idx].rstrip('，、,;； ') + '…'
    return window.rstrip() + '…'


def compute_article_stats(md_text: str) -> dict:
    """统计可发布正文的中英文字数、纯字符数与预计阅读分钟数（约 350 字/分钟）。"""
    _, body = extract_title_and_body(md_text)
    body = strip_delivery_metadata(body)
    plain_no_code = re.sub(r'```[\s\S]*?```', ' ', body)
    plain = _MD_IMAGE_INLINE_RE.sub(' ', plain_no_code)
    plain = strip_inline_markdown(plain)
    cjk_count = len(re.findall(r'[\u4e00-\u9fff]', plain))
    word_count = len(re.findall(r'[A-Za-z0-9_]+', plain))
    total = cjk_count + word_count
    char_count = len(re.sub(r'\s+', '', plain_no_code))
    read_minutes = max(1, round(total / 350)) if total else 1
    return {
        'word_count': total,
        'char_count': char_count,
        'read_minutes': read_minutes,
    }


def extract_title_and_body(md_text: str):
    """从 Markdown 中提取标题和正文。首行 # 开头的是标题，其余为正文。"""
    lines = md_text.strip().split('\n')
    title = ""
    body_start = 0

    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith('# '):
            title = stripped[2:].strip()
            body_start = i + 1
            break
        elif stripped:
            break

    body = '\n'.join(lines[body_start:]).strip()
    return title, body


def _normalize_h2_heading(line: str) -> str:
    """提取二级标题的归一化文本，非二级标题返回空字符串。"""
    heading_match = re.fullmatch(r'##\s+(.+?)\s*', line.strip())
    if not heading_match:
        return ''
    return heading_match.group(1).strip('*` ').rstrip('：:')


_TRAILING_METADATA_HEADINGS = ('转发文案', '发布前检查', '本次修改说明')


def _is_image_suggestion_quote(stripped_line: str) -> bool:
    """判断是否为纯文字降级模式的 `> 【配图建议：...】` 指导块。"""
    return bool(re.match(r'^>\s*(?:\*\*)?【配图建议[：:]', stripped_line))


def strip_delivery_metadata(body: str, strip_image_suggestions: bool = True) -> str:
    """移除 Skill 交付信息与未生成的配图建议块，仅保留可发布正文所需的 Markdown。"""
    lines = body.split('\n')
    filtered = []
    in_code_block = False
    i = 0

    while i < len(lines):
        stripped = lines[i].strip()

        if stripped.startswith('```'):
            in_code_block = not in_code_block
            filtered.append(lines[i])
            i += 1
            continue

        if in_code_block:
            filtered.append(lines[i])
            i += 1
            continue

        heading = _normalize_h2_heading(lines[i])

        # 截掉尾部交付区块及其前的空行和分隔线
        if heading in _TRAILING_METADATA_HEADINGS:
            while filtered and filtered[-1].strip() in ('---', '***', '___', ''):
                filtered.pop()
            break

        is_delivery_section = (
            heading in ('使用假设', '摘要', '封面图', '封面')
            or heading.startswith('备选标题')
        )
        if is_delivery_section:
            i += 1
            while i < len(lines) and not re.match(r'^##\s+', lines[i].strip()):
                i += 1
            continue

        # “正文”只是交付包的包装标题，不应出现在公众号正文中。
        if heading == '正文':
            i += 1
            continue

        if re.match(r'^>\s*(?:\*\*)?使用假设(?:\*\*)?\s*[：:]?', stripped):
            while i < len(lines) and lines[i].strip().startswith('>'):
                i += 1
            continue

        if re.match(r'^(?:\*\*)?使用假设(?:\*\*)?\s*[：:]', stripped):
            i += 1
            continue

        # 过滤纯文字降级的内部配图建议块，防止把橘猫角色/比例等提示词发给读者
        if strip_image_suggestions and _is_image_suggestion_quote(stripped):
            while i < len(lines) and lines[i].strip().startswith('>'):
                i += 1
            continue

        filtered.append(lines[i])
        i += 1

    return '\n'.join(filtered).strip()


def md_to_wechat_html(
    md_text: str,
    primary_color: str = None,
    theme: str = 'warm',
    external_link_footnotes: bool = True,
    signature: str = '',
) -> str:
    """
    将 Markdown 转换为公众号编辑器兼容的 HTML。
    使用 inline 样式，不依赖外部 CSS，确保粘贴后样式不丢失。

    Args:
        md_text: Markdown 文本内容
        primary_color: 品牌主色（可选，传入时覆盖主题主色）
        theme: 内置主题名称（warm / minimal / tech），默认 warm
        external_link_footnotes: 是否将非微信域名外链转为文末编号脚注，默认 True
        signature: 可选固定签名档文本（配置了 author.signature 且未在正文出现时追加）
    """
    theme_cfg = resolve_theme(theme, primary_color)
    accent = theme_cfg['accent']
    quote_bg = theme_cfg['quote_bg']
    quote_bg_end = theme_cfg['quote_bg_end']
    inline_code_color = theme_cfg['inline_code_color']
    mark_bg = theme_cfg.get('mark_bg', '#FEF3C7')

    _, body = extract_title_and_body(md_text)
    body = strip_delivery_metadata(body, strip_image_suggestions=True)
    lines = body.split('\n')
    html_parts = []
    ol_counter = [0]
    ol_sub_counter = [0]
    footnotes = []       # [(plain_label, escaped_href), ...]
    footnote_index = {}  # escaped_href -> 1-based index

    def _format_emphasis(segment: str) -> str:
        """对已转义的文本处理加粗、斜体与删除线（支持加粗内含单星号如 **2 * 3**）。"""
        segment = re.sub(
            r'\*\*(.+?)\*\*',
            lambda m: f'<strong style="font-weight: bold; color: {accent};">{m.group(1)}</strong>',
            segment
        )
        segment = re.sub(
            r'(?<!\*)\*([^*\n]+)\*(?!\*)',
            lambda m: f'<em>{m.group(1)}</em>',
            segment
        )
        segment = re.sub(
            r'~~(.+?)~~',
            lambda m: f'<del style="color: #888; text-decoration: line-through;">{m.group(1)}</del>',
            segment
        )
        segment = re.sub(
            r'==([^=\n]+)==',
            lambda m: (
                f'<mark style="background: {mark_bg}; color: #1f2937; '
                f'padding: 1px 5px; border-radius: 3px;">{m.group(1)}</mark>'
            ),
            segment
        )
        return segment

    def inline_format(text: str) -> str:
        """处理行内格式：先保护行内代码并转义 HTML，再处理链接、加粗、斜体。"""
        code_tokens = []
        code_plain_texts = []

        def _stash_code(m: re.Match) -> str:
            idx = len(code_tokens)
            escaped_code = escape_html(m.group(1))
            code_plain_texts.append(escaped_code)
            code_tokens.append(
                f'<code style="background: #f6f8fa; padding: 2px 6px; '
                f'border-radius: 3px; font-size: 13px; '
                f'font-family: Consolas, Monaco, monospace; '
                f'color: {inline_code_color};">{escaped_code}</code>'
            )
            return f'\x00CODE{idx}\x00'

        # 1. 先提取行内代码，避免内部符号被后续正则误改
        text = re.sub(r'`([^`]+)`', _stash_code, text)
        # 2. 转义正文中的原生 HTML 字符（如 Array<string>、a < b）
        text = escape_html(text)

        # 3. 提取链接，防止 URL 中的星号或括号被强调语法破坏
        link_tokens = []

        def _stash_link(m: re.Match) -> str:
            idx = len(link_tokens)
            raw_label = m.group(1)
            label = _format_emphasis(raw_label)
            href = m.group(2).strip()
            if _UNSAFE_SCHEME_RE.match(href):
                href = '#'

            if external_link_footnotes and _is_external_wechat_link(href):
                if href not in footnote_index:
                    plain_label = re.sub(r'\*+|~~', '', raw_label)
                    for c_idx, c_plain in enumerate(code_plain_texts):
                        plain_label = plain_label.replace(f'\x00CODE{c_idx}\x00', c_plain)
                    footnote_index[href] = len(footnotes) + 1
                    footnotes.append((plain_label.strip() or href, href))
                num = footnote_index[href]
                link_tokens.append(
                    f'<span style="color: {accent}; border-bottom: 1px solid {accent};">'
                    f'{label}</span>'
                    f'<sup style="color: {accent}; font-size: 11px; margin-left: 2px;">[{num}]</sup>'
                )
            else:
                link_tokens.append(
                    f'<a href="{href}" '
                    f'style="color: {accent}; text-decoration: none;">{label}</a>'
                )
            return f'\x00LINK{idx}\x00'

        text = _MD_LINK_INLINE_RE.sub(_stash_link, text)
        # 4. 加粗与斜体
        text = _format_emphasis(text)

        # 5. 先还原链接，再还原行内代码（支持链接文本内嵌套行内代码）
        for idx, html in enumerate(link_tokens):
            text = text.replace(f'\x00LINK{idx}\x00', html)
        for idx, html in enumerate(code_tokens):
            text = text.replace(f'\x00CODE{idx}\x00', html)
        return text

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()

        # 空行
        if not line.strip():
            i += 1
            continue

        # 二级标题
        if line.startswith('## '):
            ol_counter[0] = 0
            ol_sub_counter[0] = 0
            text = line[3:].strip()
            html_parts.append(
                f'<h2 style="font-size: 19px; font-weight: bold; '
                f'margin: 32px 0 14px 0; color: #1a1a1a; '
                f'line-height: 1.5; padding-left: 14px; '
                f'border-left: 4px solid {accent}; '
                f'letter-spacing: 0.02em;">{inline_format(text)}</h2>'
            )
            i += 1
            continue

        # 三级标题
        if line.startswith('### '):
            ol_counter[0] = 0
            ol_sub_counter[0] = 0
            text = line[4:].strip()
            html_parts.append(
                f'<h3 style="font-size: 16px; font-weight: bold; '
                f'margin: 24px 0 10px 0; color: #3a3a3a; '
                f'line-height: 1.6; padding-left: 10px; '
                f'border-left: 3px solid {accent}; '
                f'letter-spacing: 0.01em;">{inline_format(text)}</h3>'
            )
            i += 1
            continue

        # 四级标题
        if line.startswith('#### '):
            ol_counter[0] = 0
            ol_sub_counter[0] = 0
            text = line[5:].strip()
            html_parts.append(
                f'<h4 style="font-size: 15px; font-weight: bold; '
                f'margin: 18px 0 8px 0; color: #444; '
                f'line-height: 1.6;">{inline_format(text)}</h4>'
            )
            i += 1
            continue

        # Markdown 表格兜底（支持从技术博客/文档直接迁移，外层加横向滚动容器）
        if (
            '|' in line
            and i + 1 < len(lines)
            and _is_table_separator(lines[i + 1])
        ):
            ol_counter[0] = 0
            ol_sub_counter[0] = 0
            headers = _split_table_row(line)
            i += 2  # 跳过表头与分隔行
            rows = []
            while i < len(lines) and lines[i].strip() and '|' in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_cells = ''.join(
                f'<th style="padding: 8px 10px; border: 1px solid #e5e7eb; '
                f'background: {quote_bg}; color: #222; font-weight: bold; '
                f'text-align: left;">{inline_format(cell)}</th>'
                for cell in headers
            )
            body_rows_html = []
            for r_idx, row in enumerate(rows):
                row_bg = '#ffffff' if r_idx % 2 == 0 else '#fafafa'
                padded = row + [''] * max(0, len(headers) - len(row))
                td_cells = ''.join(
                    f'<td style="padding: 8px 10px; border: 1px solid #e5e7eb; '
                    f'background: {row_bg}; color: #333; vertical-align: top;">'
                    f'{inline_format(cell)}</td>'
                    for cell in padded[:len(headers)]
                )
                body_rows_html.append(f'<tr>{td_cells}</tr>')
            html_parts.append(
                '<section style="overflow-x: auto; margin: 20px 0;">'
                '<table style="width: 100%; border-collapse: collapse; '
                'font-size: 13.5px; line-height: 1.6;">'
                f'<thead><tr>{th_cells}</tr></thead>'
                f'<tbody>{"".join(body_rows_html)}</tbody>'
                '</table></section>'
            )
            continue

        # 引用块与 GFM 语义提示卡（> [!TIP] / [!IMPORTANT] / [!WARNING] / [!NOTE]，微信安全 <section> 渲染）
        if line.startswith('> ') or line.strip() == '>':
            ol_counter[0] = 0
            ol_sub_counter[0] = 0
            raw_quote_lines = []
            while i < len(lines) and (lines[i].startswith('> ') or lines[i].strip() == '>'):
                raw = lines[i][2:].strip() if lines[i].startswith('> ') else ''
                raw_quote_lines.append(raw)
                i += 1

            callout_match = (
                re.fullmatch(r'\[!(TIP|IMPORTANT|WARNING|NOTE)\](?:\s+(.*))?', raw_quote_lines[0], re.IGNORECASE)
                if raw_quote_lines else None
            )
            if callout_match:
                c_type = callout_match.group(1).upper()
                c_label, c_color, c_bg, c_border = _CALLOUT_STYLES[c_type]
                inline_first = (callout_match.group(2) or '').strip()
                body_items = ([inline_first] if inline_first else []) + raw_quote_lines[1:]
                # 去掉首尾空行
                while body_items and not body_items[0]:
                    body_items.pop(0)
                while body_items and not body_items[-1]:
                    body_items.pop()
                card_inner = '<br/>'.join(inline_format(x) if x else '' for x in body_items)
                html_parts.append(
                    f'<section style="margin: 22px 0; padding: 14px 18px; '
                    f'background: {c_bg}; border: 1px solid {c_border}; '
                    f'border-left: 4px solid {c_color}; border-radius: 8px;">'
                    f'<p style="margin: 0 0 6px 0; font-size: 13.5px; font-weight: bold; '
                    f'color: {c_color}; letter-spacing: 0.03em;">{c_label}</p>'
                    f'<p style="margin: 0; font-size: 14.5px; line-height: 1.85; color: #374151;">'
                    f'{card_inner}</p></section>'
                )
            else:
                quote_lines = [inline_format(raw) if raw else '' for raw in raw_quote_lines]
                quote_inner = '<br/>'.join(quote_lines)
                html_parts.append(
                    f'<blockquote style="border-left: 5px solid {accent}; '
                    f'padding: 14px 18px; margin: 20px 0; '
                    f'background-color: {quote_bg}; '
                    f'background: linear-gradient(135deg, {quote_bg} 0%, {quote_bg_end} 100%); '
                    f'color: #555; border-radius: 0 8px 8px 0; '
                    f'font-size: 14.5px; line-height: 1.9;">'
                    f'{quote_inner}</blockquote>'
                )
            continue

        # 无序列表与任务列表（支持顶层及一层缩进子列表，避开微信对 ul/li 的默认样式覆盖）
        ul_match = re.match(r'^(\s*)[-*+]\s+(.*)$', line)
        if ul_match:
            indent_spaces = len(ul_match.group(1).expandtabs(2))
            is_sub = indent_spaces >= 2
            if not is_sub:
                ol_counter[0] = 0
            ol_sub_counter[0] = 0
            raw_item = ul_match.group(2).strip()
            task_match = re.match(r'^\[([ xX])\]\s+(.*)$', raw_item)
            if task_match:
                checked = task_match.group(1).lower() == 'x'
                bullet = '☑' if checked else '☐'
                text = task_match.group(2).strip()
            else:
                bullet = '◦' if is_sub else '●'
                text = raw_item
            pad_left = '2.4em' if is_sub else '1.2em'
            html_parts.append(
                f'<p style="font-size: 15px; line-height: 1.9; margin: 0 0 8px 0; '
                f'color: #333; padding-left: {pad_left}; text-indent: -1.2em;">'
                f'<span style="color: {accent}; font-size: 13px; '
                f'margin-right: 6px;">{bullet}</span>'
                f'{inline_format(text)}</p>'
            )
            i += 1
            continue

        # 有序列表（支持顶层及一层缩进子列表，手动拼序号）
        ol_match = re.match(r'^(\s*)(\d+)\.\s+(.*)$', line)
        if ol_match:
            indent_spaces = len(ol_match.group(1).expandtabs(2))
            is_sub = indent_spaces >= 2
            text = ol_match.group(3).strip()
            if is_sub:
                ol_sub_counter[0] += 1
                num_label = ol_sub_counter[0]
                pad_left = '3.0em'
            else:
                ol_counter[0] += 1
                ol_sub_counter[0] = 0
                num_label = ol_counter[0]
                pad_left = '1.8em'
            html_parts.append(
                f'<p style="font-size: 15px; line-height: 1.9; margin: 0 0 10px 0; '
                f'color: #333; padding-left: {pad_left}; text-indent: -1.8em;">'
                f'<span style="color: {accent}; font-weight: bold; '
                f'margin-right: 6px;">{num_label}.</span>'
                f'{inline_format(text)}</p>'
            )
            i += 1
            continue
        else:
            ol_counter[0] = 0
            ol_sub_counter[0] = 0

        # 代码块（Mac 极简三色圆点顶栏 + 语言标识 + white-space: pre 防粘贴缩进塌缩）
        if line.strip().startswith('```'):
            code_lang = line.strip()[3:].strip().split()[0] if line.strip()[3:].strip() else ''
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith('```'):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1  # 跳过结束 ```
            code_text = '\n'.join(code_lines)
            lang_badge = (
                f'<span style="font-size: 11px; color: #9399b2; '
                f'font-family: Consolas, Monaco, monospace; text-transform: uppercase;">'
                f'{escape_html(code_lang)}</span>'
                if code_lang else ''
            )
            html_parts.append(
                f'<section style="margin: 20px 0; border-radius: 10px; overflow: hidden; '
                f'border: 1px solid #313244; box-shadow: 0 4px 12px rgba(0,0,0,0.15); '
                f'background: #1e1e2e;">'
                f'<section style="display: flex; align-items: center; justify-content: space-between; '
                f'padding: 8px 14px; background: #181825; border-bottom: 1px solid #313244;">'
                f'<span style="display: inline-flex; gap: 6px;">'
                f'<span style="width: 10px; height: 10px; border-radius: 50%; background: #f38ba8; display: inline-block;"></span>'
                f'<span style="width: 10px; height: 10px; border-radius: 50%; background: #f9e2af; display: inline-block;"></span>'
                f'<span style="width: 10px; height: 10px; border-radius: 50%; background: #a6e3a1; display: inline-block;"></span>'
                f'</span>{lang_badge}</section>'
                f'<pre style="background: #1e1e2e; margin: 0; '
                f'padding: 14px 18px 16px; '
                f'font-size: 13px; font-family: Consolas, Monaco, \'Courier New\', monospace; '
                f'line-height: 1.7; overflow-x: auto; white-space: pre; word-wrap: normal; '
                f'-webkit-overflow-scrolling: touch; color: #cdd6f4;">'
                f'<code style="display: block; background: none; padding: 0; '
                f'color: inherit; font-size: inherit; white-space: pre;">'
                f'{escape_html(code_text)}</code></pre></section>'
            )
            continue

        # 独立图片行（锚定整行，防止吞掉同行后续文字；拦截危险协议）
        img_match = _MD_IMAGE_LINE_RE.match(line.strip())
        if img_match:
            alt = img_match.group(1).strip()
            src = img_match.group(2).strip()
            if _UNSAFE_SCHEME_RE.match(src):
                src = ''
            img_block = (
                f'<p style="margin: 24px 0 {"8px" if alt else "24px"} 0; text-align: center;">'
                f'<img src="{escape_html(src)}" alt="{escape_html(alt)}" '
                f'style="max-width: 100%; height: auto; '
                f'border-radius: 10px; display: block; margin: 0 auto; '
                f'box-shadow: 0 4px 16px rgba(0,0,0,0.10);" />'
                f'</p>'
            )
            if alt:
                img_block += (
                    f'<p style="margin: 4px 0 20px; text-align: center; font-size: 12px; '
                    f'color: #999; line-height: 1.6;">{escape_html(alt)}</p>'
                )
            html_parts.append(img_block)
            i += 1
            continue

        # 分隔线 — Unicode 字符装饰，微信完全兼容，有设计感
        if line.strip() in ('---', '***', '___'):
            html_parts.append(
                f'<p style="text-align: center; margin: 36px 0; '
                f'font-size: 16px; letter-spacing: 4px; '
                f'color: {accent}; line-height: 1; '
                f'font-weight: normal;">────◆────</p>'
            )
            i += 1
            continue

        # 普通段落
        para_lines = [line]
        i += 1
        while i < len(lines) and lines[i].strip() and not is_block_start(lines[i]):
            para_lines.append(lines[i].rstrip())
            i += 1

        para_text = _join_markdown_lines(para_lines)
        html_parts.append(
            f'<p style="font-size: 15.5px; line-height: 2.1; '
            f'margin: 0 0 20px 0; color: #333; '
            f'text-align: justify; letter-spacing: 0.01em;">{inline_format(para_text)}</p>'
        )

    # 可选作者签名档（配置了 author.signature 且正文中尚未包含时追加）
    sig_clean = (signature or '').strip()
    if sig_clean and sig_clean not in body:
        html_parts.append(
            f'<p style="margin: 32px 0 12px 0; padding-top: 16px; '
            f'border-top: 1px dashed #e5e7eb; font-size: 13.5px; '
            f'line-height: 1.8; color: #777;">{inline_format(sig_clean)}</p>'
        )

    # 微信公众号正文禁止外部超链接，外链自动汇总为文末编号脚注方便复制
    if footnotes:
        html_parts.append(
            '<p style="font-size: 14px; font-weight: bold; color: #666; '
            'margin: 28px 0 10px 0; padding-top: 14px; '
            'border-top: 1px solid #eaeaea;">参考链接</p>'
        )
        for num, (fn_label, fn_url) in enumerate(footnotes, 1):
            html_parts.append(
                f'<p style="font-size: 12.5px; line-height: 1.7; margin: 0 0 6px 0; '
                f'color: #666; word-break: break-all;">'
                f'<span style="color: {accent}; font-weight: bold; margin-right: 4px;">[{num}]</span>'
                f'{fn_label}：{fn_url}</p>'
            )

    return '\n'.join(html_parts)


def _is_table_separator(line: str) -> bool:
    """判断是否为 Markdown 表格的第二行分隔线（如 |---|---|）。"""
    return bool(re.match(r'^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$', line))


def _split_table_row(line: str) -> list:
    """按管道符拆分 Markdown 表格行并清理首尾竖线与空格。"""
    stripped = line.strip()
    if stripped.startswith('|'):
        stripped = stripped[1:]
    if stripped.endswith('|'):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split('|')]


def _has_markdown_table(md_text: str) -> bool:
    """检测可发布正文中是否包含 Markdown 表格（忽略代码块）。"""
    _, body = extract_title_and_body(md_text)
    lines = strip_delivery_metadata(body).split('\n')
    in_code_block = False
    for idx, line in enumerate(lines):
        if line.strip().startswith('```'):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        if '|' in line and idx + 1 < len(lines) and _is_table_separator(lines[idx + 1]):
            return True
    return False


def is_block_start(line: str) -> bool:
    """判断一行是否是块级元素的开始。"""
    stripped = line.strip()
    if stripped.startswith('## '): return True
    if stripped.startswith('### '): return True
    if stripped.startswith('#### '): return True
    if stripped.startswith('> ') or stripped == '>': return True
    if re.match(r'^[-*+]\s+', stripped): return True
    if re.match(r'^\d+\.\s+', stripped): return True
    if stripped.startswith('```'): return True
    if _MD_IMAGE_LINE_RE.match(stripped): return True
    if stripped in ('---', '***', '___'): return True
    return False


def escape_html(text: str) -> str:
    """HTML 转义。"""
    return (text
            .replace('&', '&amp;')
            .replace('<', '&lt;')
            .replace('>', '&gt;')
            .replace('"', '&quot;'))


# ─── 成稿质量、排版与平台合规确定性门控（--check）─────────────────────

_AI_CLICHES = (
    '值得注意的是',
    '综上所述',
    '总而言之',
    '归根结底',
    '由此可见',
    '在此基础上',
    '不言而喻',
    '毋庸置疑',
    '革命性的',
    '令人惊叹的',
    '无缝衔接',
    '未来可期',
    '赋能',
    '抓手',
    '颗粒度',
    '范式转移',
    '你可能会问',
    '那么问题来了',
    '让我们一起来看看',
    '今天给大家分享',
    '本文将分为',
)

_COMPLIANCE_RED_LINES = (
    '转发后解锁',
    '关注后解锁',
    '关注后查看全文',
    '关注后继续阅读',
    '回复关键词领',
    '转发到朋友圈领',
    '宇宙第一',
    '全网第一',
    '国家级最高',
    '稳赚不赔',
)

_FENCE_SITTING_PHRASES = (
    '各有优劣',
    '按需选择',
    '见仁见智',
    '仅供参考',
    '结合自身实际情况',
    '双刃剑',
)

_PUBLIC_POOL_THROTTLE_MARKERS = (
    '加我微信',
    '添加微信',
    '微信号：',
    '微信号:',
    '扫码进群',
    '扫码加群',
    '私信领',
    '后台回复领',
)

_BLAND_TITLE_PATTERNS = (
    r'^关于.+的(?:思考|探讨|总结|实践|复盘)',
    r'^(?:浅谈|初探|试论|漫谈|聊聊|谈谈)\s*\S+',
    r'(?:实践与总结|设计与实现|总结与思考|技术总结|经验分享)$',
    r'^我做了一个',
)

_INTERNAL_LEAK_MARKERS = (
    '[GLOBAL STYLE',
    'WeChat-Insight-Skill]',
    '当前状态：需要补素材',
    '我不能写成可直接发布稿',
    '以下是文章骨架',
    '此处放截图',
    '此处补充截图',
    '请手动补充截图',
    '请手动添加截图',
    '手动补项目截图',
)


def _mask_quoted_and_inline_code(text: str) -> str:
    """屏蔽行内代码与双引号直接引语，避免讨论反例词句时误报 AI 黑话或合规词。"""
    masked = re.sub(r'`[^`]+`', ' ', text)
    masked = re.sub(r'“[^”\n]{1,60}”', ' ', masked)
    masked = re.sub(r'"[^"\n]{1,60}"', ' ', masked)
    return masked


def _extract_section_lines(md_text: str, target_predicate) -> list:
    """提取指定二级标题区块内的非代码块原始行。"""
    lines = md_text.strip().split('\n')
    in_code = False
    collecting = False
    collected = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('```'):
            in_code = not in_code
        if not in_code:
            h2 = _normalize_h2_heading(line)
            if h2:
                if collecting:
                    break
                if target_predicate(h2):
                    collecting = True
                    continue
        if collecting:
            collected.append(line)
    return collected


def extract_cover_image(md_text: str, md_dir: Path = None) -> str:
    """从交付稿的 `## 封面图`（或 `## 封面`）区块提取本地封面图片路径。"""
    cover_lines = _extract_section_lines(md_text, lambda h: h in ('封面图', '封面'))
    for line in cover_lines:
        m = _MD_IMAGE_INLINE_RE.search(line.strip())
        if not m:
            continue
        src = m.group(2).strip()
        if src.startswith(('http://', 'https://')) or _UNSAFE_SCHEME_RE.match(src):
            continue
        if md_dir is not None and not Path(src).is_absolute():
            return str((md_dir / src).resolve())
        return src
    return ''


def audit_article(
    md_text: str,
    config: dict = None,
    md_dir: Path = None,
) -> dict:
    """
    对照 SKILL.md、writing-playbook.md、wechat-layout.md 与 recommendation-signals.md
    执行确定性成稿体检，返回 {'errors': [...], 'warnings': [...], 'metrics': {...}}。
    """
    config = config or {}
    output_cfg = config.get('output', {}) if isinstance(config.get('output'), dict) else {}
    brand_cfg = config.get('brand', {}) if isinstance(config.get('brand'), dict) else {}
    digest_min = output_cfg.get('digest_min_length', 40)
    digest_max = output_cfg.get('digest_max_length', 80)
    expected_titles = output_cfg.get('title_count', 3)
    image_mode = output_cfg.get('image_mode', 'auto')

    errors = []
    warnings = []

    title, raw_body = extract_title_and_body(md_text)
    if not title:
        errors.append("缺少首行一级标题（`# <推荐标题>`）")
    elif len(title) > 64:
        errors.append(f"一级标题超出微信 64 字上限（当前 {len(title)} 字）")
    else:
        if len(title) > 30:
            warnings.append(
                f"标题偏长（当前 {len(title)} 字）：手机信息流黄金长度为 16–26 字（前 14 字定点击），过长易折三行削弱吸引力"
            )
        if any(re.search(pat, title) for pat in _BLAND_TITLE_PATTERNS):
            warnings.append(
                f"标题偏平淡汇报腔（《{title}》）：建议改用反直觉结果、扎心痛点提问或具体动作反差，把核心钩子顶到前 14 字"
            )

    # 1. 内部提示词/质检话术残留检查（代码块外）
    non_code_all = re.sub(r'```[\s\S]*?```', '', md_text)
    for marker in _INTERNAL_LEAK_MARKERS:
        if marker in non_code_all:
            errors.append(f"检测到内部规则/质检标识泄漏：{marker!r}")

    # 2. 备选标题与推荐标题一致性检查
    title_section = _extract_section_lines(md_text, lambda h: h.startswith('备选标题'))
    candidate_items = [
        re.sub(r'^\s*(?:\d+\.|[-*+])\s+', '', l).strip()
        for l in title_section
        if re.match(r'^\s*(?:\d+\.|[-*+])\s+', l)
    ]
    recommended_title = ''
    for item in candidate_items:
        cleaned = re.sub(r'\*+', '', item).strip()
        m_rec = re.match(r'^(?:【?推荐】?[：:\s]+)(.+)$', cleaned)
        if not m_rec:
            m_rec = re.match(r'^(.+?)\s*[（(]推荐[)）]$', cleaned)
        if m_rec:
            recommended_title = m_rec.group(1).strip()
            break
    if candidate_items:
        if isinstance(expected_titles, int) and len(candidate_items) < expected_titles:
            warnings.append(
                f"备选标题数量不足：当前 {len(candidate_items)} 个（配置期望 {expected_titles} 个）"
            )
        if not recommended_title:
            warnings.append("备选标题未标记“推荐”项")
        elif title and recommended_title != title:
            errors.append(
                f"首行一级标题与备选“推荐”标题不一致：首行为《{title}》，推荐项为《{recommended_title}》"
            )

    # 3. 摘要区块长度与重复检查
    summary_section = _extract_section_lines(md_text, lambda h: h == '摘要')
    if summary_section:
        explicit_summary = strip_inline_markdown(_join_markdown_lines(summary_section))
        if explicit_summary:
            if explicit_summary == title:
                warnings.append("摘要与标题完全重复，应补充适合人群、证据或核心收益")
            if isinstance(digest_min, int) and len(explicit_summary) < digest_min:
                warnings.append(
                    f"摘要偏短：当前 {len(explicit_summary)} 字（建议 {digest_min}–{digest_max} 字）"
                )
            elif isinstance(digest_max, int) and len(explicit_summary) > digest_max:
                warnings.append(
                    f"摘要超出建议区间：当前 {len(explicit_summary)} 字（建议 {digest_min}–{digest_max} 字，微信硬上限 120 字）"
                )
            if len(explicit_summary) > 120:
                errors.append(f"摘要超出微信 120 字上限：当前 {len(explicit_summary)} 字")

    # 4. 正文结构、排版、配图建议与去 AI 味检查
    body_with_suggestions = strip_delivery_metadata(raw_body, strip_image_suggestions=False)
    clean_body = strip_delivery_metadata(raw_body, strip_image_suggestions=True)
    body_lines = body_with_suggestions.split('\n')

    in_code = False
    code_line_count = 0
    long_code_blocks = 0
    wide_code_lines = 0
    suggestion_count = 0
    callout_count = 0
    inline_image_count = 0
    consecutive_plain_paras = 0
    max_consecutive_plain_paras = 0
    plain_wall_anchor = ''
    current_h2 = '开头首屏'
    has_h3_in_section = False
    headings_h2_h3 = []

    idx = 0
    while idx < len(body_lines):
        raw_l = body_lines[idx]
        s = raw_l.strip()

        if s.startswith('```'):
            if not in_code:
                in_code = True
                code_line_count = 0
            else:
                if code_line_count > 15:
                    long_code_blocks += 1
                in_code = False
            consecutive_plain_paras = 0
            idx += 1
            continue

        if in_code:
            code_line_count += 1
            if len(raw_l) > 100:
                wide_code_lines += 1
            idx += 1
            continue

        if not s:
            idx += 1
            continue

        if s.startswith('# '):
            errors.append(f"正文内部不应再次出现一级标题：{s[:30]}")
            consecutive_plain_paras = 0
            idx += 1
            continue

        h2 = _normalize_h2_heading(raw_l)
        if h2:
            current_h2 = h2
            has_h3_in_section = False
            headings_h2_h3.append(h2)
            consecutive_plain_paras = 0
            if h2 in ('资料来源', '参考资料', '参考文献'):
                errors.append(f"正文禁止单列“## {h2}”板块，外部来源应在首次提及处自然带出")
            if h2 == '目录':
                warnings.append("正文不建议放置“## 目录”，小标题本身即移动端导航")
            idx += 1
            continue

        if s.startswith('### '):
            has_h3_in_section = True
            headings_h2_h3.append(s[4:].strip())
            consecutive_plain_paras = 0
            idx += 1
            continue

        if s.startswith('#### '):
            if not has_h3_in_section:
                warnings.append(f"标题跳级：小节“{current_h2}”下直接出现四级标题“{s[5:].strip()}”")
            consecutive_plain_paras = 0
            idx += 1
            continue

        if _is_image_suggestion_quote(s):
            suggestion_count += 1
            consecutive_plain_paras = 0
            while idx < len(body_lines) and body_lines[idx].strip().startswith('>'):
                idx += 1
            continue

        if s.startswith('> ') or s == '>':
            first_q = s[2:].strip() if s.startswith('> ') else ''
            if re.match(r'^\[!(?:TIP|IMPORTANT|WARNING|NOTE)\]', first_q, re.IGNORECASE):
                callout_count += 1
            consecutive_plain_paras = 0
            while idx < len(body_lines) and (body_lines[idx].strip().startswith('>') or body_lines[idx].strip() == '>'):
                idx += 1
            continue

        if (
            '|' in s
            and idx + 1 < len(body_lines)
            and _is_table_separator(body_lines[idx + 1])
        ):
            consecutive_plain_paras = 0
            idx += 2
            while idx < len(body_lines) and body_lines[idx].strip() and '|' in body_lines[idx]:
                idx += 1
            continue

        if re.match(r'^[-*+]\s+', s) or re.match(r'^\d+\.\s+', s) or s in ('---', '***', '___'):
            consecutive_plain_paras = 0
            idx += 1
            continue

        if _MD_IMAGE_LINE_RE.match(s):
            inline_image_count += 1
            consecutive_plain_paras = 0
            idx += 1
            continue

        # 普通段落收集
        para_buf = [s]
        idx += 1
        while idx < len(body_lines) and body_lines[idx].strip() and not is_block_start(body_lines[idx]):
            para_buf.append(body_lines[idx].strip())
            idx += 1
        para_joined = _join_markdown_lines(para_buf)
        if _MD_IMAGE_INLINE_RE.search(para_joined):
            inline_image_count += len(_MD_IMAGE_INLINE_RE.findall(para_joined))

        # 结构化信息标签（如 `**触发场景：** ...`）属于扫读锚点，不计入无锚点纯文字墙
        is_labeled_block = bool(re.match(r'^\*\*[^*]{2,12}[：:]\*\*', para_joined))
        if is_labeled_block:
            consecutive_plain_paras = 0
        else:
            consecutive_plain_paras += 1
            if consecutive_plain_paras > max_consecutive_plain_paras:
                max_consecutive_plain_paras = consecutive_plain_paras
                if consecutive_plain_paras == 5 and not plain_wall_anchor:
                    plain_wall_anchor = current_h2

    if max_consecutive_plain_paras > 4:
        warnings.append(
            f"连续纯文字达 {max_consecutive_plain_paras} 段（位于“{plain_wall_anchor}”），超过 ≤ 4 段移动阅读上限"
        )

    if long_code_blocks > 0:
        warnings.append(f"存在 {long_code_blocks} 处超过 15 行的长代码块，建议精简为 5–10 行核心片段")
    if wide_code_lines > 0:
        warnings.append(f"代码块存在 {wide_code_lines} 行超宽代码（> 100 字符），手机端会产生横向滚动")
    if callout_count > 2:
        warnings.append(
            f"正文使用了 {callout_count} 处语义提示卡（>[!TIP] 等），超过 ≤ 2 处克制上限，过多易显说明书感"
        )

    # 小标题 emoji 密度检查
    if headings_h2_h3:
        emoji_headings = 0
        distinct_emojis = set()
        for h in headings_h2_h3:
            found = _EMOJI_RE.findall(h)
            if found:
                emoji_headings += 1
                distinct_emojis.update(found)
        if emoji_headings > len(headings_h2_h3) / 2:
            warnings.append(
                f"带 emoji 的小标题占比过高（{emoji_headings}/{len(headings_h2_h3)}，上限不超过一半）"
            )
        if len(distinct_emojis) > 3:
            warnings.append(f"小标题使用了 {len(distinct_emojis)} 种不同 emoji（上限 ≤ 3 种）")

    # Markdown 脚注语法禁用检查
    clean_no_code = re.sub(r'```[\s\S]*?```', '', clean_body)
    if re.search(r'\[\^[^\]]+\]', clean_no_code):
        errors.append("正文包含 Markdown 脚注语法 `[^...]`，复制到公众号编辑器会丢失引用关系")

    # 配图、封面与发布前检查协同检查
    prepublish_lines = _extract_section_lines(md_text, lambda h: h == '发布前检查')
    prepublish_text = '\n'.join(prepublish_lines)
    cover_section_lines = _extract_section_lines(md_text, lambda h: h in ('封面图', '封面'))
    cover_path_in_doc = extract_cover_image(md_text, md_dir)
    all_raw_suggestions = [
        l.strip() for l in (cover_section_lines + body_with_suggestions.split('\n'))
        if _is_image_suggestion_quote(l.strip())
    ]
    has_cover_suggestion = any('封面' in s for s in all_raw_suggestions)
    is_full_delivery = bool(summary_section or candidate_items or cover_section_lines or prepublish_lines)

    if cover_path_in_doc and md_dir is not None and not Path(cover_path_in_doc).is_file():
        errors.append(f"“## 封面图”引用的本地封面文件不存在：{cover_path_in_doc}")
    elif is_full_delivery and image_mode != 'text-only' and not cover_path_in_doc and not has_cover_suggestion:
        warnings.append(
            "未检测到封面图：完整图文模式必须按 cover-image.md 生成 2.35:1 封面图并写入“## 封面图”区块（不可被项目截图替代）"
        )

    if inline_image_count == 0 and suggestion_count == 0 and image_mode != 'text-only':
        warnings.append("正文既无内嵌图片也无【配图建议】（完整图文稿至少需 1 张有信息价值的正文图）")
    if suggestion_count > 0 or has_cover_suggestion:
        if prepublish_lines and not any(k in prepublish_text for k in ('图', '封面')):
            warnings.append("成稿含未生成的【配图建议】，但“发布前检查”未注明图片尚未生成")
        if brand_cfg.get('use_orange_cat_ip', True):
            for sug in all_raw_suggestions:
                if '封面' in sug and ('橘猫' not in sug or '固定 IP' not in sug):
                    warnings.append("纯文字降级的封面【配图建议】应明确写明“不使用橘猫或固定 IP”")

    # 本地图片存在性检查
    if md_dir is not None:
        _, missing_imgs = _collect_body_local_images(md_text, md_dir)
        for miss in missing_imgs:
            warnings.append(f"正文引用的本地图片不存在：{miss}")

    # 工单/技术文档表单腔检查（防止写成 Jira 故障单或 README 参数表）
    tech_doc_labels = ('触发场景', '看到的现象', '根本原因', '实际处理', '验证结果', '前置条件')
    hit_doc_labels = [
        lbl for lbl in tech_doc_labels
        if re.search(rf'\*\*{lbl}[：:]?\*\*', clean_no_code)
    ]
    if len(hit_doc_labels) >= 2:
        warnings.append(
            f"正文包含工单/技术文档式表单标签（{'、'.join(hit_doc_labels)}），建议改为自然叙事口吻，避免像写技术文档"
        )

    # 去 AI 味与平台合规扫描（排除代码块、引用块和引号内反例）
    prose_lines = [
        l for l in clean_no_code.split('\n')
        if not l.strip().startswith('>')
    ]
    prose_masked = _mask_quoted_and_inline_code('\n'.join(prose_lines))

    for bad in _COMPLIANCE_RED_LINES:
        if bad in prose_masked:
            errors.append(f"触发平台安全/合规红线词：{bad!r}")

    hit_cliches = [w for w in _AI_CLICHES if w in prose_masked]
    if hit_cliches:
        warnings.append(f"检测到 AI 腔/套话词汇：{', '.join(hit_cliches)}（建议按去 AI 味规则直白改写）")

    hit_fence = [w for w in _FENCE_SITTING_PHRASES if w in prose_masked]
    if hit_fence:
        warnings.append(
            f"检测到 AI 端水套话：{', '.join(hit_fence)}（建议直接给出有前提的真实取舍与好恶，不要和稀泥）"
        )

    hit_throttle = [w for w in _PUBLIC_POOL_THROTTLE_MARKERS if w in prose_masked]
    if hit_throttle:
        warnings.append(
            f"检测到疑似导流高危词（{', '.join(hit_throttle)}）：易被微信剔除出公域推荐池，建议改放公众号菜单或自动回复"
        )

    # 句长毛刺感检查（防止整篇都是 25~45 字的 AI 等距长句、毫无短句呼吸）
    narrative_lines = [
        strip_inline_markdown(l.strip())
        for l in prose_lines
        if l.strip()
        and not l.strip().startswith('#')
        and not re.match(r'^(?:[-*+]|\d+\.)\s+', l.strip())
        and l.strip() not in ('---', '***', '___')
    ]
    sentences = [
        seg.strip()
        for line_txt in narrative_lines
        for seg in re.split(r'[。！？!?]+', line_txt)
        if len(seg.strip()) >= 2
    ]
    if len(sentences) >= 12:
        short_sentences = [s for s in sentences if len(s) <= 14]
        avg_sent_len = sum(len(s) for s in sentences) / len(sentences)
        if len(short_sentences) == 0 or avg_sent_len > 38:
            warnings.append(
                f"正文句式过于匀称绵长（平均句长 {avg_sent_len:.0f} 字，缺少 ≤14 字短句停顿），"
                f"建议在长句后穿插 5–12 字短句制造真人说话的呼吸感"
            )

    em_dash_count = clean_no_code.count('——')
    if em_dash_count > 3:
        warnings.append(f"全文破折号“——”共 {em_dash_count} 处，超过 ≤ 3 处硬上限")

    antithesis_patterns = (
        r'不是[^。！？；\n]{1,40}而是',
        r'与其说[^。！？；\n]{1,40}不如说',
        r'不仅[^。！？；\n]{1,40}更',
    )
    antithesis_count = sum(len(re.findall(p, prose_masked)) for p in antithesis_patterns)
    if antithesis_count > 2:
        warnings.append(f"对立/递进金句句式共 {antithesis_count} 处，超过 ≤ 2 处硬上限")

    if _has_markdown_table(md_text):
        warnings.append("正文包含 Markdown 表格：建议改为分组列表或对比图，或确认手机端横向滚动体验")

    stats = compute_article_stats(md_text)
    max_rec_words = output_cfg.get('max_recommended_words', 2500)
    if isinstance(max_rec_words, int) and max_rec_words > 0 and stats['word_count'] > max_rec_words:
        warnings.append(
            f"正文字数偏长（约 {stats['word_count']} 字，建议上限 {max_rec_words} 字）："
            f"微信公域冷启动首看完读率（日常稿黄金区间 1000–1800 字），非深度长复盘建议砍掉旁支"
        )
    return {
        'errors': errors,
        'warnings': warnings,
        'metrics': {
            'word_count': stats['word_count'],
            'char_count': stats['char_count'],
            'read_minutes': stats['read_minutes'],
            'inline_images': inline_image_count,
            'image_suggestions': suggestion_count,
            'em_dashes': em_dash_count,
            'antithesis_count': antithesis_count,
            'max_consecutive_plain_paragraphs': max_consecutive_plain_paras,
        },
    }


# ─── 微信公众号 API 与图片处理 ──────────────────────────────────────────

def generate_blank_cover_png(
    output_path: Path,
    width: int = 900,
    height: int = 383,
    rgb: tuple = (250, 250, 248),
) -> Path:
    """使用纯标准库（struct + zlib）生成 2.35:1 暖白极简占位封面图，避免无封面时微信返回 40007。"""
    def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack('>I', len(data)) + chunk_type + data + struct.pack('>I', crc)

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    row = b'\x00' + bytes(rgb) * width
    compressed = zlib.compress(row * height, level=9)
    png_bytes = (
        b'\x89PNG\r\n\x1a\n'
        + _png_chunk(b'IHDR', ihdr)
        + _png_chunk(b'IDAT', compressed)
        + _png_chunk(b'IEND', b'')
    )
    output_path.write_bytes(png_bytes)
    return output_path


def compress_inline_image_if_needed(
    image_path: str,
    max_bytes: int = INLINE_IMAGE_MAX_BYTES,
    label: str = '正文图片',
) -> tuple:
    """当图片超过微信接口体积上限时，尝试用系统 sips（macOS）或可选 Pillow 压缩为临时 JPEG。

    返回 (实际上传路径, 需清理的临时文件路径或 None)。零强制第三方依赖。
    """
    src = Path(image_path)
    if not src.exists() or src.stat().st_size <= max_bytes:
        return image_path, None

    orig_kb = src.stat().st_size // 1024
    fd, tmp_name = tempfile.mkstemp(prefix='wechat_img_', suffix='.jpg')
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        # 1. 优先使用 macOS 自带 sips（零依赖）
        sips_bin = shutil.which('sips')
        if sips_bin:
            for max_dim, quality in ((None, '82'), ('1600', '75'), ('1280', '65')):
                cmd = [sips_bin, '-s', 'format', 'jpeg', '-s', 'formatOptions', quality]
                if max_dim:
                    cmd += ['-Z', max_dim]
                cmd += [str(src), '--out', str(tmp_path)]
                proc = subprocess.run(cmd, capture_output=True)
                if proc.returncode == 0 and tmp_path.exists() and 0 < tmp_path.stat().st_size <= max_bytes:
                    new_kb = tmp_path.stat().st_size // 1024
                    print(f"[INFO] {label}已自动压缩（sips）：{src.name} {orig_kb}KB → {new_kb}KB")
                    return str(tmp_path), str(tmp_path)

        # 2. 可选降级：若本机安装了 Pillow 则使用 Pillow 压缩
        try:
            from PIL import Image  # type: ignore
            with Image.open(src) as im:
                rgb = im.convert('RGB')
                for max_dim, quality in ((None, 82), (1600, 75), (1280, 65)):
                    work = rgb.copy()
                    if max_dim and max(work.size) > max_dim:
                        work.thumbnail((max_dim, max_dim))
                    work.save(tmp_path, format='JPEG', quality=quality, optimize=True)
                    if tmp_path.stat().st_size <= max_bytes:
                        new_kb = tmp_path.stat().st_size // 1024
                        print(f"[INFO] {label}已自动压缩（Pillow）：{src.name} {orig_kb}KB → {new_kb}KB")
                        return str(tmp_path), str(tmp_path)
        except ImportError:
            pass
    except Exception as e:
        print(f"[WARN] 自动压缩{label}失败（将尝试原图上传）：{e}", file=sys.stderr)

    # 压缩未达标或环境无压缩工具，清理临时文件并回退原图
    try:
        if tmp_path.exists():
            tmp_path.unlink()
    except OSError:
        pass
    limit_mb = max_bytes / (1024 * 1024)
    print(
        f"[WARN] {label} {src.name} 体积 {orig_kb}KB 超过微信 {limit_mb:.0f}MB 建议上限，请手动压缩以免上传被拒",
        file=sys.stderr,
    )
    return image_path, None


def _is_safe_public_url(url: str) -> bool:
    """校验远程图片 URL 仅指向公网 HTTP(S) 地址，阻断本地回环与内网 SSRF。"""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        ):
            return False
    return True


def _download_remote_image(url: str, max_bytes: int = 10 * 1024 * 1024) -> Path:
    """安全下载公网远程图片到临时文件，供上传微信 CDN 转存。"""
    if not _is_safe_public_url(url):
        raise ValueError(f"不安全或无法解析的远程图片地址：{url}")
    req = urllib.request.Request(
        url,
        headers={'User-Agent': 'WeChat-Insight-Skill/1.0'},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        content_type = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("远程图片超过 10MB 上限")
    ext_map = {
        'image/png': '.png',
        'image/jpeg': '.jpg',
        'image/gif': '.gif',
        'image/webp': '.webp',
    }
    suffix = ext_map.get(content_type) or Path(urllib.parse.urlparse(url).path).suffix or '.jpg'
    if suffix.lower() not in ('.png', '.jpg', '.jpeg', '.gif', '.webp'):
        suffix = '.jpg'
    fd, tmp_name = tempfile.mkstemp(prefix='wechat_remote_', suffix=suffix)
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.write_bytes(data)
    return tmp_path


class WechatAPI:
    """微信公众号 API 封装，只实现草稿箱相关接口。"""

    BASE_URL = 'https://api.weixin.qq.com'

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self._access_token = None

    def _fetch_access_token(self) -> str:
        """从微信服务器获取新的 access_token。"""
        url = (
            f'{self.BASE_URL}/cgi-bin/token?'
            f'grant_type=client_credential'
            f'&appid={urllib.parse.quote(self.app_id)}'
            f'&secret={urllib.parse.quote(self.app_secret)}'
        )
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.URLError as e:
            raise RuntimeError(f"获取 access_token 失败：网络错误 {e}")

        if 'access_token' not in data:
            err_code = data.get('errcode', 'unknown')
            err_msg = data.get('errmsg', 'unknown error')
            if err_code == 40164:
                raise RuntimeError(
                    "获取 access_token 失败：IP 不在白名单。\n"
                    "请登录微信公众平台 → 设置与开发 → 基本配置 → "
                    "IP 白名单，将当前服务器 IP 加入白名单。"
                )
            raise RuntimeError(f"获取 access_token 失败：errcode={err_code}, errmsg={err_msg}")

        self._access_token = data['access_token']
        return self._access_token

    def get_access_token(self) -> str:
        """获取 access_token，带缓存。token 过期（40001）时自动重新获取一次。"""
        if not self._access_token:
            self._fetch_access_token()
        return self._access_token

    def invalidate_token(self):
        """清除缓存 token，下次调用时重新获取（用于处理 40001 过期）。"""
        self._access_token = None

    def _post_json(self, path: str, payload: dict, _retry: bool = True) -> dict:
        """发送 POST JSON 请求。token 过期（40001）时自动刷新重试一次。"""
        token = self.get_access_token()
        url = f'{self.BASE_URL}{path}?access_token={urllib.parse.quote(token)}'
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            url, data=data,
            headers={'Content-Type': 'application/json; charset=utf-8'},
            method='POST'
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read().decode('utf-8'))
        except urllib.error.URLError as e:
            raise RuntimeError(f"请求 {path} 失败：{e}")

        if result.get('errcode') == 40001 and _retry:
            print("[INFO] access_token 已过期，正在重新获取...")
            self.invalidate_token()
            return self._post_json(path, payload, _retry=False)

        return result

    def _upload_multipart(
        self,
        path: str,
        file_path: str,
        extra_query: str = '',
        label: str = '图片',
        _retry: bool = True,
    ) -> dict:
        """发送 multipart/form-data 图片上传请求，token 过期（40001）时自动刷新重试一次。"""
        img_path = Path(file_path)
        if not img_path.exists():
            raise FileNotFoundError(f"{label}不存在：{file_path}")

        file_size = img_path.stat().st_size
        if file_size > 10 * 1024 * 1024:
            raise ValueError(f"{label}不能超过 10MB")

        mime_type = mimetypes.guess_type(file_path)[0] or 'image/jpeg'
        if not mime_type.startswith('image/'):
            raise ValueError(f"{label}必须是图片文件，当前文件类型：{mime_type}")

        token = self.get_access_token()
        url = f'{self.BASE_URL}{path}?access_token={urllib.parse.quote(token)}{extra_query}'
        boundary = f'----WebKitFormBoundary{uuid.uuid4().hex}'

        body = [
            f'--{boundary}',
            f'Content-Disposition: form-data; name="media"; filename="{img_path.name}"',
            f'Content-Type: {mime_type}',
            '',
            img_path.read_bytes(),
            f'--{boundary}--',
            '',
        ]
        body_bytes = b'\r\n'.join(
            b if isinstance(b, bytes) else b.encode('utf-8') for b in body
        )

        req = urllib.request.Request(
            url, data=body_bytes,
            headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},
            method='POST'
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read().decode('utf-8'))
        except urllib.error.URLError as e:
            raise RuntimeError(f"上传{label}失败：{e}")

        if result.get('errcode') == 40001 and _retry:
            print("[INFO] access_token 已过期，正在重新获取...")
            self.invalidate_token()
            return self._upload_multipart(
                path, file_path, extra_query=extra_query, label=label, _retry=False
            )

        return result

    def _upload_media(self, file_path: str, media_type: str = 'image') -> dict:
        """上传永久素材，返回接口响应。"""
        return self._upload_multipart(
            '/cgi-bin/material/add_material',
            file_path,
            extra_query=f'&type={urllib.parse.quote(media_type)}',
            label='封面图',
        )

    def upload_cover_image(self, image_path: str) -> str:
        """上传封面图为永久素材（超过 2MB 时自动尝试压缩避免 40006），返回 media_id。"""
        upload_path, tmp_cleanup = compress_inline_image_if_needed(
            image_path, max_bytes=COVER_IMAGE_MAX_BYTES, label='封面图'
        )
        try:
            result = self._upload_media(upload_path, 'image')
        finally:
            if tmp_cleanup:
                try:
                    Path(tmp_cleanup).unlink()
                except OSError:
                    pass
        if 'media_id' not in result:
            err_code = result.get('errcode', 'unknown')
            err_msg = result.get('errmsg', 'unknown error')
            raise RuntimeError(f"上传封面图失败：errcode={err_code}, errmsg={err_msg}")
        return result['media_id']

    def create_draft(self, articles: list) -> str:
        """创建草稿，返回 media_id。"""
        result = self._post_json('/cgi-bin/draft/add', {'articles': articles})
        if 'media_id' not in result:
            err_code = result.get('errcode', 'unknown')
            err_msg = result.get('errmsg', 'unknown error')
            raise RuntimeError(f"创建草稿失败：errcode={err_code}, errmsg={err_msg}")
        return result['media_id']

    def get_draft_count(self) -> int:
        """获取草稿总数（用于验证）。"""
        result = self._post_json('/cgi-bin/draft/count', {})
        return result.get('total_count', 0)

    def upload_inline_image(self, image_path: str) -> str:
        """上传正文图片，返回微信 CDN URL。
        使用 /cgi-bin/media/uploadimg 接口，专用于图文正文中的图片。
        超过 1MB 时自动尝试压缩；未认证账号会返回 48001。
        """
        upload_path, tmp_cleanup = compress_inline_image_if_needed(image_path)
        try:
            result = self._upload_multipart(
                '/cgi-bin/media/uploadimg',
                upload_path,
                label='正文图片',
            )
        finally:
            if tmp_cleanup:
                try:
                    Path(tmp_cleanup).unlink()
                except OSError:
                    pass

        if 'url' not in result:
            err_code = result.get('errcode', 'unknown')
            if err_code == 48001:
                raise RuntimeError(
                    "上传正文图片失败：账号未认证（errcode=48001）。"
                    "正文本地图片上传需要已认证的公众号，"
                    "请在公众号后台手动替换图片，或改用外部图片链接。"
                )
            raise RuntimeError(
                f"上传正文图片失败：errcode={err_code}, "
                f"errmsg={result.get('errmsg', 'unknown')}"
            )
        return result['url']


# ─── 主流程 ────────────────────────────────────────────────────────────

def upload_local_images(
    md_text: str,
    api: 'WechatAPI',
    md_dir: Path,
    upload_remote: bool = False,
) -> str:
    """扫描 Markdown 正文中的图片，上传本地图片（及可选的公网远程图片）到微信 CDN 并替换 URL。

    跳过代码块、前置元信息区块与尾部交付元信息；上传失败时打印 WARN 并保留原路径。
    """
    uploaded_cache = {}

    def replace_img(m: re.Match) -> str:
        alt = m.group(1)
        src = m.group(2).strip()
        if src in uploaded_cache:
            return f'![{alt}]({uploaded_cache[src]})'

        if src.startswith('http://') or src.startswith('https://'):
            if not upload_remote or _is_wechat_cdn_image(src):
                return m.group(0)
            tmp_remote = None
            try:
                tmp_remote = _download_remote_image(src)
                cdn_url = api.upload_inline_image(str(tmp_remote))
                uploaded_cache[src] = cdn_url
                print(f"[INFO] 远程正文图片已转存微信 CDN：{src[:50]}... → {cdn_url[:60]}...")
                return f'![{alt}]({cdn_url})'
            except Exception as e:
                print(f"[WARN] 远程图片转存失败，保留原 URL（{src}）：{e}", file=sys.stderr)
                return m.group(0)
            finally:
                if tmp_remote and tmp_remote.exists():
                    try:
                        tmp_remote.unlink()
                    except OSError:
                        pass

        img_path = Path(src) if Path(src).is_absolute() else md_dir / src
        if not img_path.exists():
            print(f"[WARN] 正文图片不存在，跳过上传：{src}", file=sys.stderr)
            return m.group(0)
        try:
            resolved_key = str(img_path.resolve())
            if resolved_key in uploaded_cache:
                cdn_url = uploaded_cache[resolved_key]
            else:
                cdn_url = api.upload_inline_image(str(img_path))
                uploaded_cache[resolved_key] = cdn_url
                print(f"[INFO] 正文图片已上传：{img_path.name} → {cdn_url[:60]}...")
            return f'![{alt}]({cdn_url})'
        except Exception as e:
            print(f"[WARN] 正文图片上传失败，保留原路径（{src}）：{e}", file=sys.stderr)
            return m.group(0)

    out_lines = []
    in_code_block = False
    in_leading_delivery = False
    in_trailing_meta = False

    for line in md_text.split('\n'):
        stripped = line.strip()
        if stripped.startswith('```'):
            in_code_block = not in_code_block
            out_lines.append(line)
            continue

        if not in_code_block:
            h2 = _normalize_h2_heading(line)
            if h2 in _TRAILING_METADATA_HEADINGS:
                in_trailing_meta = True
            elif h2:
                in_leading_delivery = h2 in ('使用假设', '摘要', '封面图', '封面') or h2.startswith('备选标题')

        if in_code_block or in_leading_delivery or in_trailing_meta:
            out_lines.append(line)
        else:
            out_lines.append(_MD_IMAGE_INLINE_RE.sub(replace_img, line))

    return '\n'.join(out_lines)


def validate_config(config: dict) -> None:
    """校验配置文件结构和必填字段类型，发现问题时打印具体提示。"""
    wechat = config.get('wechat', {})
    if not isinstance(wechat, dict):
        print("[WARN] 配置文件 wechat 节必须是对象（{}），当前格式有误", file=sys.stderr)
        return

    str_fields = ['app_id', 'app_secret', 'default_author', 'default_digest_source', 'default_thumb_media_id']
    for field in str_fields:
        val = wechat.get(field)
        if val is not None and not isinstance(val, str):
            print(f"[WARN] 配置文件 wechat.{field} 应为字符串，当前值：{val!r}", file=sys.stderr)

    int_fields = ['need_open_comment', 'only_fans_can_comment']
    for field in int_fields:
        val = wechat.get(field)
        if val is not None and val not in (0, 1, True, False):
            print(f"[WARN] 配置文件 wechat.{field} 应为布尔值或 0/1，当前值：{val!r}", file=sys.stderr)

    brand = config.get('brand', {})
    if not isinstance(brand, dict):
        print("[WARN] 配置文件 brand 节必须是对象（{}），当前格式有误", file=sys.stderr)
    else:
        for color_key in ('primary_color', 'secondary_color'):
            c_val = brand.get(color_key)
            if c_val and (not isinstance(c_val, str) or not _HEX_COLOR_RE.fullmatch(c_val.strip())):
                print(f"[WARN] 配置文件 brand.{color_key} 应为十六进制色值（如 #F4845F），当前值：{c_val!r}", file=sys.stderr)


def append_history(title: str, media_id: str, md_file: str) -> None:
    """将发布记录追加到 ~/.local/share/wechat-writer/history.jsonl。"""
    import datetime
    history_dir = Path.home() / '.local' / 'share' / 'wechat-writer'
    history_dir.mkdir(parents=True, exist_ok=True)
    history_file = history_dir / 'history.jsonl'
    record = {
        'time': datetime.datetime.now().isoformat(timespec='seconds'),
        'title': title,
        'media_id': media_id,
        'file': str(Path(md_file).resolve()),
    }
    with open(history_file, 'a', encoding='utf-8') as f:
        f.write(json.dumps(record, ensure_ascii=False) + '\n')
    print(f"[INFO] 发布记录已保存：{history_file}")


def load_dotenv_if_present(search_dirs: list = None) -> None:
    """按需从本地 .env.local / .env 加载 WECHAT_* 环境变量（已存在的系统环境变量优先）。"""
    dirs = search_dirs if search_dirs is not None else [Path.cwd(), SKILL_ROOT]
    seen = set()
    for d in dirs:
        if not d:
            continue
        resolved = d.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        for env_name in ('.env.local', '.env'):
            env_path = resolved / env_name
            if not env_path.is_file():
                continue
            try:
                for raw_line in env_path.read_text(encoding='utf-8').splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith('#') or '=' not in line:
                        continue
                    if line.startswith('export '):
                        line = line[7:].strip()
                    k, v = line.split('=', 1)
                    k = k.strip()
                    v = v.strip().strip('\'"')
                    if k in ('WECHAT_APP_ID', 'WECHAT_APP_SECRET') and v:
                        os.environ.setdefault(k, v)
            except OSError:
                continue


def load_config(
    config_path: str = None,
    cwd: Path = None,
    skill_root: Path = None,
    home: Path = None,
) -> dict:
    """按优先级加载配置文件并校验字段类型（兼容 .wechat-writer-config.json 与 config.local.json）。"""
    cwd = cwd or Path.cwd()
    skill_root = skill_root or SKILL_ROOT
    home = home or Path.home()

    search_paths = []
    if config_path:
        search_paths.append(Path(config_path).expanduser())
    search_paths.extend([
        cwd / '.wechat-writer-config.json',
        cwd / 'config.local.json',
        skill_root / '.wechat-writer-config.json',
        skill_root / 'config.local.json',
        home / '.config' / 'wechat-writer' / 'config.json',
    ])

    seen = set()
    for path in search_paths:
        if not path:
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if path.is_file():
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                print(f"[INFO] 读取配置：{path}", file=sys.stderr)
                validate_config(config)
                return config
            except json.JSONDecodeError as e:
                print(f"[WARN] 配置文件格式错误：{path} ({e})", file=sys.stderr)
                continue

    return {}


def mask_secret(secret: str) -> str:
    """脱敏显示密钥。"""
    if len(secret) <= 8:
        return '****'
    return secret[:4] + '****' + secret[-4:]


def extract_digest(
    md_text: str,
    max_len: int = 120,
    source: str = 'summary_section'
) -> str:
    """优先读取“摘要”交付区块（剥离 Markdown 符号），缺失时回退到正文第一段并智能截断。"""
    lines = md_text.strip().split('\n')

    if source == 'summary_section':
        for index, line in enumerate(lines):
            heading = _normalize_h2_heading(line)
            if heading != '摘要':
                continue

            summary_lines = []
            for summary_line in lines[index + 1:]:
                if re.match(r'^##\s+', summary_line.strip()):
                    break
                stripped = summary_line.strip()
                if stripped:
                    summary_lines.append(stripped)
            summary = strip_inline_markdown(_join_markdown_lines(summary_lines))
            if summary:
                return _smart_truncate(summary, max_len)

    _, body = extract_title_and_body(md_text)
    lines = strip_delivery_metadata(body, strip_image_suggestions=True).split('\n')
    content_lines = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if content_lines:
                break
            continue
        if stripped.startswith('#'):
            continue
        if stripped in ('---', '***', '___'):
            continue
        if _MD_IMAGE_LINE_RE.match(stripped):
            continue
        if stripped == '>':
            continue
        if stripped.startswith('> '):
            inner = stripped[2:].strip()
            if inner.startswith('【配图建议'):
                continue
            inner = re.sub(r'^\[!(?:TIP|IMPORTANT|WARNING|NOTE)\]\s*', '', inner, flags=re.IGNORECASE)
            stripped = inner
        if not stripped:
            continue
        content_lines.append(stripped)
        if sum(len(l) for l in content_lines) >= max_len * 2:
            break

    digest = strip_inline_markdown(_join_markdown_lines(content_lines))
    return _smart_truncate(digest, max_len)


def _collect_body_images(md_text: str, md_dir: Path) -> tuple:
    """扫描可发布正文中的图片引用，返回 (存在的本地图列表, 缺失的本地图列表, 外部非微信图列表)。"""
    found = []
    missing = []
    external_remote = []
    _, raw_body = extract_title_and_body(md_text)
    clean_body = strip_delivery_metadata(raw_body, strip_image_suggestions=True)
    in_code_block = False

    for line in clean_body.split('\n'):
        stripped = line.strip()
        if stripped.startswith('```'):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        for m in _MD_IMAGE_INLINE_RE.finditer(line):
            src = m.group(2).strip()
            if src.startswith(('http://', 'https://')):
                if not _is_wechat_cdn_image(src):
                    external_remote.append(src)
                continue
            img_path = Path(src) if Path(src).is_absolute() else md_dir / src
            if img_path.exists():
                found.append(str(img_path))
            else:
                missing.append(src)
    return found, missing, external_remote


def _collect_body_local_images(md_text: str, md_dir: Path) -> tuple:
    """兼容旧调用签名，返回 (存在列表, 缺失列表)。"""
    found, missing, _ = _collect_body_images(md_text, md_dir)
    return found, missing


def validate_draft_payload(
    title: str,
    author: str,
    digest: str,
    html_content: str,
    md_text: str,
    md_dir: Path,
    cover_image: str = None,
    thumb_media_id: str = None,
    upload_remote_images: bool = False,
) -> dict:
    """按微信公众号草稿接口限制执行发布前预检，返回 errors / warnings / local_images / missing_images。"""
    errors = []
    warnings = []

    if not title:
        errors.append("缺少一级标题（# 开头的行）")
    elif len(title) > 64:
        errors.append(f"标题超出微信上限：{len(title)} 字（上限 64 字）")

    if author and len(author) > 8:
        errors.append(f"作者名超出微信上限：{len(author)} 字（上限 8 字）")

    if digest and len(digest) > 120:
        errors.append(f"摘要超出微信上限：{len(digest)} 字（上限 120 字）")

    if cover_image:
        cover_path = Path(cover_image)
        if not cover_path.exists():
            errors.append(f"封面图不存在：{cover_image}")
        else:
            if cover_path.stat().st_size > 10 * 1024 * 1024:
                errors.append(f"封面图超过 10MB 限制：{cover_image}")
            elif cover_path.stat().st_size > COVER_IMAGE_MAX_BYTES:
                warnings.append(
                    f"封面图 {cover_path.name} 超过 2MB（正式上传时将自动压缩，避免微信 40006 报错）"
                )
            mime_type = mimetypes.guess_type(cover_image)[0] or 'image/jpeg'
            if not mime_type.startswith('image/'):
                errors.append(f"封面图不是有效图片格式：{mime_type}")
    elif not thumb_media_id:
        warnings.append("未提供封面图，发布时将自动上传空白占位封面（请在公众号后台替换为正式封面）")

    local_images, missing_images, external_remote_images = _collect_body_images(md_text, md_dir)
    for src in missing_images:
        warnings.append(f"正文引用的本地图片不存在：{src}")
    for img_str in local_images:
        img_p = Path(img_str)
        img_size = img_p.stat().st_size
        if img_size > INLINE_IMAGE_MAX_BYTES:
            warnings.append(
                f"正文图片 {img_p.name} 体积 {img_size / (1024 * 1024):.2f}MB 超过微信 1MB 上限（正式上传时将尝试自动压缩）"
            )
    if external_remote_images and not upload_remote_images:
        warnings.append(
            f"正文包含 {len(external_remote_images)} 张非微信图床远程图片：微信草稿接口会过滤外链图片，"
            f"建议加 --upload-remote-images 自动转存或改为本地图片"
        )

    # 检测正文是否含未生成的【配图建议】块（HTML 已自动剥离，但需提醒作者）
    _, raw_body = extract_title_and_body(md_text)
    body_keep = strip_delivery_metadata(raw_body, strip_image_suggestions=False)
    suggestion_blocks = sum(
        1 for l in body_keep.split('\n') if _is_image_suggestion_quote(l.strip())
    )
    if suggestion_blocks > 0:
        warnings.append(
            f"正文包含 {suggestion_blocks} 处未生成的【配图建议】（已从 HTML 正文中自动过滤，发布前建议补齐配图）"
        )

    if _has_markdown_table(md_text):
        warnings.append("正文包含 Markdown 表格：已自动渲染为横向可滚表格，发布前请在手机视图确认宽度或改为列表")

    stats = compute_article_stats(md_text)
    if stats['char_count'] > CONTENT_MAX_CHARS:
        errors.append(
            f"正文字符数超出微信草稿接口上限：{stats['char_count']} 字（上限 {CONTENT_MAX_CHARS} 字）"
        )

    html_bytes = len(html_content.encode('utf-8'))
    if html_bytes >= CONTENT_MAX_BYTES:
        errors.append(f"正文 HTML 体积超出微信 1MB 硬上限（当前 {html_bytes // 1024} KB）")
    elif html_bytes > 800 * 1024:
        warnings.append(f"正文 HTML 体积较大（{html_bytes // 1024} KB），接近微信 1MB 接口上限")

    return {
        'errors': errors,
        'warnings': warnings,
        'local_images': local_images,
        'missing_images': missing_images,
        'external_remote_images': external_remote_images,
        'html_bytes': html_bytes,
    }


def _resolve_brand_theme_and_color(brand_cfg: dict, cli_theme: str = None) -> tuple:
    """根据 CLI --theme 与配置文件决定最终主题名与可选主色覆盖。"""
    theme_name = (cli_theme or brand_cfg.get('html_theme') or 'warm').strip().lower()
    cfg_color = brand_cfg.get('primary_color')
    # 当切换非 warm 主题且配置中的 primary_color 仍为默认暖橙时，采用目标主题自带主色
    if theme_name != 'warm' and cfg_color in (None, '', '#F4845F'):
        override_color = None
    else:
        override_color = cfg_color or None
    return theme_name, override_color


def _resolve_digest(md_text: str, wechat_cfg: dict, output_cfg: dict, digest: str = None) -> str:
    """解析文章摘要（优先 CLI 传入；显式摘要区块在微信 120 字上限内保留完整句，首段回退按配置截断）。"""
    if digest:
        return digest
    digest_source = wechat_cfg.get('default_digest_source', 'summary_section')
    if digest_source == 'manual':
        raise ValueError(
            "配置 wechat.default_digest_source 为 manual 时，必须通过 --digest 提供摘要"
        )
    if digest_source not in ('summary_section', 'first_paragraph'):
        print(
            f"[WARN] 未知的摘要来源 {digest_source!r}，回退到 summary_section",
            file=sys.stderr
        )
        digest_source = 'summary_section'
    digest_max_length = output_cfg.get('digest_max_length', 80)
    if not isinstance(digest_max_length, int) or digest_max_length <= 0:
        print("[WARN] output.digest_max_length 必须是正整数，回退到 80", file=sys.stderr)
        digest_max_length = 80

    # 若使用显式“摘要”区块且作者未专门缩小上限，允许在微信 120 字上限内保留完整句，不劈断末尾几个字
    if digest_source == 'summary_section':
        summary_lines = _extract_section_lines(md_text, lambda h: h == '摘要')
        explicit_summary = strip_inline_markdown(_join_markdown_lines(summary_lines))
        if explicit_summary:
            hard_cap = digest_max_length if 'digest_max_length' in output_cfg else 120
            return _smart_truncate(explicit_summary, min(120, hard_cap))

    return extract_digest(md_text, min(120, digest_max_length), 'first_paragraph')


def publish_article(
    md_file: str,
    cover_image: str = None,
    thumb_media_id: str = None,
    config: dict = None,
    author: str = None,
    digest: str = None,
    theme: str = None,
    external_link_footnotes: bool = True,
    upload_remote_images: bool = False,
    dry_run: bool = False,
) -> dict:
    """
    将 Markdown 文章发布到微信公众号草稿箱；dry_run=True 时仅执行本地预检不调网络 API。

    返回包含 media_id（dry_run 为 None）和文章信息的字典。
    """
    config = config or {}
    wechat_cfg = config.get('wechat', {}) if isinstance(config.get('wechat'), dict) else {}
    brand_cfg = config.get('brand', {}) if isinstance(config.get('brand'), dict) else {}
    output_cfg = config.get('output', {}) if isinstance(config.get('output'), dict) else {}
    author_cfg = config.get('author', {}) if isinstance(config.get('author'), dict) else {}

    md_path = Path(md_file)
    if not md_path.exists():
        raise FileNotFoundError(f"Markdown 文件不存在：{md_file}")

    md_text = md_path.read_text(encoding='utf-8')
    title, _ = extract_title_and_body(md_text)

    if not title:
        raise ValueError("Markdown 文件中未找到一级标题（# 开头的行）")

    theme_name, override_color = _resolve_brand_theme_and_color(brand_cfg, theme)
    resolved_digest = _resolve_digest(md_text, wechat_cfg, output_cfg, digest)
    resolved_author = (
        author
        if author is not None
        else (wechat_cfg.get('default_author') or author_cfg.get('name', ''))
    )
    signature = author_cfg.get('signature', '') if isinstance(author_cfg.get('signature'), str) else ''
    configured_thumb_id = (thumb_media_id or wechat_cfg.get('default_thumb_media_id') or '').strip()
    if not cover_image and not configured_thumb_id:
        auto_cover = extract_cover_image(md_text, md_path.parent)
        if auto_cover:
            cover_image = auto_cover

    # 预渲染 HTML 并执行字段硬限制预检（上传图片前尽早暴露错误）
    preview_html = md_to_wechat_html(
        md_text,
        primary_color=override_color,
        theme=theme_name,
        external_link_footnotes=external_link_footnotes,
        signature=signature,
    )
    validation = validate_draft_payload(
        title=title,
        author=resolved_author,
        digest=resolved_digest,
        html_content=preview_html,
        md_text=md_text,
        md_dir=md_path.parent,
        cover_image=cover_image,
        thumb_media_id=configured_thumb_id,
        upload_remote_images=upload_remote_images,
    )
    audit = audit_article(md_text, config=config, md_dir=md_path.parent)
    stats = compute_article_stats(md_text)
    user_supplied_cover = bool(
        (cover_image and Path(cover_image).exists()) or configured_thumb_id
    )

    if dry_run:
        return {
            'dry_run': True,
            'media_id': None,
            'title': title,
            'author': resolved_author,
            'digest': resolved_digest,
            'theme': resolve_theme(theme_name, override_color)['name'],
            'has_cover': user_supplied_cover,
            'stats': stats,
            'validation': validation,
            'audit': audit,
        }

    if validation['errors']:
        raise ValueError("发布前校验失败：\n  - " + "\n  - ".join(validation['errors']))

    # 凭证：环境变量优先
    app_id = os.environ.get('WECHAT_APP_ID') or wechat_cfg.get('app_id', '')
    app_secret = os.environ.get('WECHAT_APP_SECRET') or wechat_cfg.get('app_secret', '')

    if not app_id or not app_secret:
        raise RuntimeError(
            "缺少公众号凭证。请通过以下任一方式提供：\n"
            "  1. 设置环境变量 WECHAT_APP_ID 和 WECHAT_APP_SECRET\n"
            "  2. 在配置文件的 wechat 节中填写 app_id 和 app_secret"
        )

    print(f"[INFO] AppID: {mask_secret(app_id)}")
    print(f"[INFO] AppSecret: {mask_secret(app_secret)}")
    print(f"[INFO] 文章标题：{title}")

    api = WechatAPI(app_id, app_secret)

    # 上传本地正文图片（及可选的远程图片）并替换 URL
    md_text = upload_local_images(
        md_text, api, md_path.parent, upload_remote=upload_remote_images
    )

    # 转换为最终 HTML（使用替换 CDN 后的文本）
    html_content = md_to_wechat_html(
        md_text,
        primary_color=override_color,
        theme=theme_name,
        external_link_footnotes=external_link_footnotes,
        signature=signature,
    )
    print(f"[INFO] HTML 转换完成，约 {len(html_content)} 字符（主题：{theme_name}）")

    # 解析或上传封面图（微信草稿接口必填 thumb_media_id，缺失时自动上传极简暖白占位图避免 40007）
    final_thumb_id = configured_thumb_id
    if cover_image:
        print(f"[INFO] 上传封面图：{cover_image}")
        final_thumb_id = api.upload_cover_image(cover_image)
        print(f"[INFO] 封面图 media_id：{str(final_thumb_id)[:10]}...")
    elif final_thumb_id:
        print(f"[INFO] 复用已配置封面 media_id：{final_thumb_id[:10]}...")
    else:
        print("[WARN] 未提供封面图，正在生成空白占位封面上传（可在公众号后台替换为正式封面）")
        fd, blank_name = tempfile.mkstemp(prefix='wechat_blank_cover_', suffix='.png')
        os.close(fd)
        blank_path = Path(blank_name)
        try:
            generate_blank_cover_png(blank_path)
            uploaded_id = api.upload_cover_image(str(blank_path))
            final_thumb_id = uploaded_id if isinstance(uploaded_id, str) else str(uploaded_id)
        finally:
            try:
                if blank_path.exists():
                    blank_path.unlink()
            except OSError:
                pass

    article = {
        'title': title,
        'author': resolved_author,
        'digest': resolved_digest,
        'content': html_content,
        'thumb_media_id': final_thumb_id,
        'need_open_comment': int(bool(wechat_cfg.get('need_open_comment', 1))),
        'only_fans_can_comment': int(bool(wechat_cfg.get('only_fans_can_comment', 0))),
        'content_source_url': '',
    }

    print("[INFO] 创建草稿...")
    media_id = api.create_draft([article])
    print(f"[OK] 草稿创建成功！media_id: {media_id}")

    try:
        append_history(title, media_id, md_file)
    except Exception as e:
        print(f"[WARN] 历史记录写入失败（不影响发布）：{e}", file=sys.stderr)

    return {
        'media_id': media_id,
        'title': title,
        'author': resolved_author,
        'digest': resolved_digest,
        'has_cover': user_supplied_cover,
        'theme': theme_name,
        'stats': stats,
    }


def _safe_js_json(value: str) -> str:
    """安全序列化为内嵌 <script> 的 JSON 字符串，防止 </script> 提前闭合。"""
    return json.dumps(value, ensure_ascii=False).replace('</', '<\\/')


def extract_cover_src_for_preview(md_text: str) -> str:
    """提取 `## 封面图` 区块中的原始图片引用路径（支持相对路径或 http(s) URL，供本地 HTML 预览展示）。"""
    cover_lines = _extract_section_lines(md_text, lambda h: h in ('封面图', '封面'))
    for line in cover_lines:
        m = _MD_IMAGE_INLINE_RE.search(line.strip())
        if not m:
            continue
        src = m.group(2).strip()
        if not _UNSAFE_SCHEME_RE.match(src):
            return src
    return ''


def build_preview_html(
    title: str,
    article_html: str,
    primary_color: str = '#F4845F',
    digest: str = '',
    stats: dict = None,
    theme: str = 'warm',
    audit: dict = None,
    cover_src: str = '',
    author: str = '',
) -> str:
    """构建带封面+标题头部预览、手机/桌面切换、体检摘要和一键纯正文复制的本地 HTML 预览页。"""
    safe_primary = sanitize_color(primary_color, '#F4845F')
    safe_title = escape_html(title) or '未命名文章'
    safe_author = escape_html(author) if author else ''
    safe_cover = escape_html(cover_src) if cover_src and not _UNSAFE_SCHEME_RE.match(cover_src) else ''
    article_html_json = _safe_js_json(article_html)
    title_json = _safe_js_json(title or '')
    digest_json = _safe_js_json(digest or '')
    stats = stats or {}
    word_count = stats.get('word_count')
    read_minutes = stats.get('read_minutes')

    cover_preview_html = ''
    if safe_cover:
        cover_preview_html = (
            f'<div class="wx-cover-wrap">'
            f'<img class="wx-cover-img" src="{safe_cover}" alt="文章封面预览" />'
            f'<span class="wx-cover-badge">封面预览（2.35:1）· 复制正文时自动排除</span>'
            f'</div>'
        )

    meta_items = []
    if safe_author:
        meta_items.append(f'<span class="wx-author">{safe_author}</span>')
    if read_minutes is not None:
        meta_items.append(f'<span>预计阅读 {read_minutes} 分钟</span>')
    meta_items.append('<span class="wx-preview-only-hint">标题与封面仅供预览，一键复制只含纯正文</span>')
    meta_line_html = '<div class="wx-meta">' + ''.join(meta_items) + '</div>'

    stats_block = ''
    if word_count is not None:
        stats_block = (
            f'<div class="meta-card">'
            f'<div><strong>字数</strong>：约 {word_count} 字</div>'
            f'<div><strong>预计阅读</strong>：{read_minutes} 分钟</div>'
            f'<div><strong>排版主题</strong>：{escape_html(theme)}</div>'
            f'</div>'
        )

    audit_block = ''
    if audit is not None:
        a_errors = audit.get('errors', [])
        a_warnings = audit.get('warnings', [])
        if not a_errors and not a_warnings:
            audit_block = '<div class="audit-card ok"><strong>完稿体检</strong>：通过全部硬门槛</div>'
        else:
            items_html = ''.join(
                f'<li>[阻塞] {escape_html(item)}</li>' for item in a_errors[:3]
            ) + ''.join(
                f'<li>{escape_html(item)}</li>' for item in a_warnings[:4]
            )
            cls = 'err' if a_errors else 'warn'
            audit_block = (
                f'<div class="audit-card {cls}">'
                f'<div><strong>完稿提醒（{len(a_errors) + len(a_warnings)}）</strong></div>'
                f'<ul>{items_html}</ul>'
                f'</div>'
            )

    digest_btn = (
        '<button class="sub-btn" onclick="copyPlain(ARTICLE_DIGEST, this, \'复制摘要\')">复制摘要</button>'
        if digest else ''
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{safe_title} — 微信公众号预览</title>
<style>
  :root {{ --primary: {safe_primary}; }}
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    background: #f0f2f5;
    display: flex;
    min-height: 100vh;
  }}
  /* ── 左侧预览 ── */
  #preview-wrap {{
    flex: 1;
    overflow-y: auto;
    padding: 36px 24px;
    display: flex;
    justify-content: center;
    align-items: flex-start;
  }}
  #preview {{
    background: #fff;
    width: 100%;
    max-width: 680px;
    min-height: 100vh;
    padding: 40px 32px 60px;
    border-radius: 12px;
    box-shadow: 0 4px 24px rgba(0,0,0,.08);
    transition: max-width .2s ease, padding .2s ease, border-radius .2s ease;
  }}
  #preview.mobile-view {{
    max-width: 375px;
    padding: 24px 16px 48px;
    border-radius: 28px;
    border: 8px solid #1f2937;
  }}
  /* ── 公众号头部预览区（不进入剪贴板） ── */
  #preview-header {{
    margin-bottom: 26px;
    padding-bottom: 18px;
    border-bottom: 1px solid #f0f0f0;
  }}
  .wx-cover-wrap {{
    position: relative;
    margin: -8px 0 20px;
    border-radius: 10px;
    overflow: hidden;
    background: #f5f5f5;
    aspect-ratio: 2.35 / 1;
  }}
  .wx-cover-img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }}
  .wx-cover-badge {{
    position: absolute;
    right: 10px;
    bottom: 8px;
    background: rgba(17, 24, 39, 0.68);
    color: #fff;
    font-size: 11px;
    padding: 3px 8px;
    border-radius: 999px;
    backdrop-filter: blur(4px);
  }}
  .wx-title {{
    margin: 0 0 12px 0;
    font-size: 22px;
    font-weight: 700;
    line-height: 1.4;
    color: #191919;
    letter-spacing: 0.01em;
  }}
  #preview.mobile-view .wx-title {{
    font-size: 20px;
  }}
  .wx-meta {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    font-size: 13px;
    color: rgba(0, 0, 0, 0.45);
  }}
  .wx-author {{
    color: #576b95;
    font-weight: 500;
  }}
  .wx-preview-only-hint {{
    font-size: 11.5px;
    color: #9ca3af;
  }}
  /* ── 右侧操作面板 ── */
  #sidebar {{
    width: 256px;
    flex-shrink: 0;
    padding: 36px 16px;
    display: flex;
    flex-direction: column;
    gap: 14px;
    position: sticky;
    top: 0;
    height: 100vh;
    overflow-y: auto;
  }}
  #sidebar h2 {{
    font-size: 13px;
    font-weight: 600;
    color: #888;
    text-transform: uppercase;
    letter-spacing: .06em;
    margin: 0;
  }}
  .view-switch {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 6px;
    background: #e5e7eb;
    padding: 4px;
    border-radius: 10px;
  }}
  .view-btn {{
    border: none;
    background: transparent;
    color: #555;
    font-size: 12.5px;
    font-weight: 600;
    padding: 7px 0;
    border-radius: 7px;
    cursor: pointer;
    transition: background .15s, color .15s;
  }}
  .view-btn.active {{
    background: #fff;
    color: var(--primary);
    box-shadow: 0 1px 4px rgba(0,0,0,.08);
  }}
  .meta-card {{
    background: #fff;
    border: 1px solid #e8e8e8;
    border-radius: 8px;
    padding: 10px 12px;
    font-size: 12.5px;
    color: #555;
    line-height: 1.8;
  }}
  .meta-card strong {{ color: #222; }}
  .audit-card {{
    border-radius: 8px;
    padding: 9px 11px;
    font-size: 12px;
    line-height: 1.6;
  }}
  .audit-card.ok {{ background: #f0fdf4; border: 1px solid #bbf7d0; color: #166534; }}
  .audit-card.warn {{ background: #fffbeb; border: 1px solid #fde68a; color: #92400e; }}
  .audit-card.err {{ background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }}
  .audit-card ul {{ margin: 4px 0 0; padding-left: 16px; }}
  #copy-btn {{
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    width: 100%;
    padding: 13px 0;
    background: var(--primary);
    color: #fff;
    border: none;
    border-radius: 10px;
    font-size: 15px;
    font-weight: 600;
    cursor: pointer;
    transition: opacity .15s, transform .1s, box-shadow .15s;
    box-shadow: 0 4px 12px rgba(0,0,0,.15);
  }}
  #copy-btn:hover {{ opacity: .92; box-shadow: 0 6px 16px rgba(0,0,0,.20); }}
  #copy-btn:active {{ transform: scale(.97); }}
  #copy-btn.success {{ background: #34c759; box-shadow: 0 4px 12px rgba(52,199,89,.35); }}
  #copy-btn svg {{ width: 18px; height: 18px; fill: currentColor; flex-shrink: 0; }}
  .sub-actions {{
    display: flex;
    gap: 8px;
  }}
  .sub-btn {{
    flex: 1;
    padding: 8px 6px;
    background: #fff;
    color: #333;
    border: 1px solid #d9d9d9;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: border-color .15s, color .15s;
  }}
  .sub-btn:hover {{ border-color: var(--primary); color: var(--primary); }}
  .sub-btn.success {{ border-color: #34c759; color: #34c759; }}
  #status {{
    font-size: 12.5px;
    color: #555;
    line-height: 1.7;
    background: #fff;
    border-radius: 8px;
    padding: 12px 14px;
    border: 1px solid #e8e8e8;
  }}
  #status strong {{ color: var(--primary); }}
  .step {{
    display: flex;
    align-items: flex-start;
    gap: 8px;
    font-size: 12.5px;
    color: #555;
    line-height: 1.6;
  }}
  .step-num {{
    flex-shrink: 0;
    width: 20px;
    height: 20px;
    background: var(--primary);
    color: #fff;
    border-radius: 50%;
    font-size: 11px;
    font-weight: 700;
    display: flex;
    align-items: center;
    justify-content: center;
    margin-top: 1px;
  }}
  #err {{
    font-size: 12px;
    color: #e74c3c;
    display: none;
    background: #fff5f5;
    border: 1px solid #fecaca;
    border-radius: 8px;
    padding: 10px 12px;
    line-height: 1.6;
  }}
</style>
</head>
<body>

<!-- 左侧文章预览（头部含封面与标题预览，#article-body 为纯正文区） -->
<div id="preview-wrap">
  <div id="preview">
    <header id="preview-header">
      {cover_preview_html}
      <h1 class="wx-title">{safe_title}</h1>
      {meta_line_html}
    </header>
    <div id="article-body">
      {article_html}
    </div>
  </div>
</div>

<!-- 右侧操作面板 -->
<div id="sidebar">
  <h2>预览视图</h2>
  <div class="view-switch">
    <button id="btn-desktop" class="view-btn active" onclick="setView('desktop')">桌面 680px</button>
    <button id="btn-mobile" class="view-btn" onclick="setView('mobile')">手机 375px</button>
  </div>

  {stats_block}
  {audit_block}

  <h2>复制操作</h2>

  <button id="copy-btn" onclick="copyArticle()">
    <svg viewBox="0 0 24 24"><path d="M16 1H4C2.9 1 2 1.9 2 3v14h2V3h12V1zm3 4H8C6.9 5 6 5.9 6 7v14c0 1.1.9 2 2 2h11c1.1 0 2-.9 2-2V7c0-1.1-.9-2-2-2zm0 16H8V7h11v14z"/></svg>
    一键复制正文
  </button>

  <div class="sub-actions">
    <button class="sub-btn" onclick="copyPlain(ARTICLE_TITLE, this, '复制标题')">复制标题</button>
    {digest_btn}
  </div>

  <div id="err"></div>

  <div id="status">
    复制后打开微信公众号编辑器，<strong>直接 ⌘V / Ctrl+V 粘贴</strong>，样式完整保留。
  </div>

  <div class="step">
    <span class="step-num">1</span>
    <span>切到「手机 375px」检查首屏与分段</span>
  </div>
  <div class="step">
    <span class="step-num">2</span>
    <span>点击「一键复制正文」并粘贴到编辑器</span>
  </div>
  <div class="step">
    <span class="step-num">3</span>
    <span>按需复制标题/摘要并上传封面图</span>
  </div>
</div>

<script>
// 正文 HTML（只含文章内容，不含预览页框架）
const ARTICLE_HTML = {article_html_json};
const ARTICLE_TITLE = {title_json};
const ARTICLE_DIGEST = {digest_json};

function setView(mode) {{
  const preview = document.getElementById('preview');
  const isMobile = mode === 'mobile';
  preview.classList.toggle('mobile-view', isMobile);
  document.getElementById('btn-mobile').classList.toggle('active', isMobile);
  document.getElementById('btn-desktop').classList.toggle('active', !isMobile);
}}

function fallbackCopyHtml(html) {{
  const div = document.createElement('div');
  div.innerHTML = html;
  div.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;';
  document.body.appendChild(div);
  try {{
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(div);
    sel.removeAllRanges();
    sel.addRange(range);
    const ok = document.execCommand('copy');
    sel.removeAllRanges();
    if (!ok) throw new Error('execCommand copy 返回 false');
  }} finally {{
    document.body.removeChild(div);
  }}
}}

function fallbackCopyText(text) {{
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;';
  document.body.appendChild(ta);
  try {{
    ta.select();
    const ok = document.execCommand('copy');
    if (!ok) throw new Error('execCommand copy 返回 false');
  }} finally {{
    document.body.removeChild(ta);
  }}
}}

async function copyPlain(text, btn, defaultLabel) {{
  const err = document.getElementById('err');
  err.style.display = 'none';
  try {{
    let copied = false;
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      try {{
        await navigator.clipboard.writeText(text);
        copied = true;
      }} catch (_e) {{
        copied = false;
      }}
    }}
    if (!copied) {{
      fallbackCopyText(text);
    }}
    btn.classList.add('success');
    btn.textContent = '已复制';
    setTimeout(() => {{
      btn.classList.remove('success');
      btn.textContent = defaultLabel;
    }}, 2000);
  }} catch (e) {{
    err.textContent = '复制失败：' + e.message;
    err.style.display = 'block';
  }}
}}

async function copyArticle() {{
  const btn = document.getElementById('copy-btn');
  const err = document.getElementById('err');
  err.style.display = 'none';

  try {{
    let copied = false;
    if (navigator.clipboard && window.ClipboardItem) {{
      try {{
        const htmlBlob = new Blob([ARTICLE_HTML], {{ type: 'text/html' }});
        const bodyEl = document.getElementById('article-body');
        const plainBlob = new Blob([bodyEl ? bodyEl.innerText : ''], {{ type: 'text/plain' }});
        await navigator.clipboard.write([new ClipboardItem({{
          'text/html': htmlBlob,
          'text/plain': plainBlob,
        }})]);
        copied = true;
      }} catch (_clipboardErr) {{
        copied = false;
      }}
    }}
    if (!copied) {{
      fallbackCopyHtml(ARTICLE_HTML);
    }}

    btn.classList.add('success');
    btn.innerHTML = '<svg viewBox="0 0 24 24"><path d="M9 16.17L4.83 12l-1.42 1.41L9 19 21 7l-1.41-1.41L9 16.17z"/></svg> 已复制！去粘贴吧';
    setTimeout(() => {{
      btn.classList.remove('success');
      btn.innerHTML = '<svg viewBox="0 0 24 24"><path d="M16 1H4C2.9 1 2 1.9 2 3v14h2V3h12V1zm3 4H8C6.9 5 6 5.9 6 7v14c0 1.1.9 2 2 2h11c1.1 0 2-.9 2-2V7c0-1.1-.9-2-2-2zm0 16H8V7h11v14z"/></svg> 一键复制正文';
    }}, 3000);

  }} catch (e) {{
    err.textContent = '复制失败：' + e.message + '。请尝试在浏览器地址栏直接打开此文件，或用 Chrome/Edge 打开。';
    err.style.display = 'block';
  }}
}}
</script>

</body>
</html>"""


def main():
    parser = argparse.ArgumentParser(
        description='微信公众号成稿校验、HTML 预览与草稿箱发布工具'
    )
    parser.add_argument('markdown', help='Markdown 文章文件路径')
    parser.add_argument('--cover', help='封面图路径（可选）')
    parser.add_argument('--thumb-media-id', help='直接复用已上传的微信永久素材 media_id 作封面（可选）')
    parser.add_argument('--config', help='配置文件路径（可选）')
    parser.add_argument('--author', help='作者名（可选，覆盖配置）')
    parser.add_argument('--digest', help='摘要（可选，默认自动提取）')
    parser.add_argument('--theme', choices=tuple(HTML_THEMES.keys()),
                        help='HTML 排版主题（warm / minimal / tech / editorial）')
    parser.add_argument('--no-link-footnotes', action='store_true',
                        help='禁用外部链接自动转为文末编号脚注')
    parser.add_argument('--upload-remote-images', action='store_true',
                        help='发布时自动下载非微信图床的公网远程图片并转存到微信 CDN')
    parser.add_argument('--check', action='store_true',
                        help='执行 Skill 成稿质量、去 AI 味、排版与平台合规门控检查')
    parser.add_argument('--json', dest='json_output', action='store_true',
                        help='以 JSON 机读格式输出 --check 或 --dry-run 报告（方便 Agent 解析）')
    parser.add_argument('--html-only', action='store_true',
                        help='只输出 HTML 预览页，不上传到公众号')
    parser.add_argument('--dry-run', action='store_true',
                        help='只执行发布前字段与资源预检，不调用微信 API')

    args = parser.parse_args()

    load_dotenv_if_present()
    config = load_config(args.config)
    brand_cfg = config.get('brand', {}) if isinstance(config.get('brand'), dict) else {}
    wechat_cfg = config.get('wechat', {}) if isinstance(config.get('wechat'), dict) else {}
    output_cfg = config.get('output', {}) if isinstance(config.get('output'), dict) else {}
    author_cfg = config.get('author', {}) if isinstance(config.get('author'), dict) else {}
    theme_name, override_color = _resolve_brand_theme_and_color(brand_cfg, args.theme)
    resolved_theme = resolve_theme(theme_name, override_color)
    link_footnotes = not args.no_link_footnotes
    signature = author_cfg.get('signature', '') if isinstance(author_cfg.get('signature'), str) else ''

    # 成稿质量门控模式（--check）
    if args.check:
        md_path = Path(args.markdown)
        if not md_path.exists():
            print(f"[ERROR] 文件不存在：{args.markdown}", file=sys.stderr)
            sys.exit(1)
        md_text = md_path.read_text(encoding='utf-8')
        report = audit_article(md_text, config=config, md_dir=md_path.parent)
        if args.json_output:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            if report['errors']:
                sys.exit(1)
            return
        m = report['metrics']
        print("\n" + "=" * 50)
        print("  Skill 成稿质量、排版与合规门控报告")
        print("=" * 50)
        print(
            f"  正文字数：约 {m['word_count']} 字（约 {m['read_minutes']} 分钟） | "
            f"内嵌图：{m['inline_images']} | 配图建议：{m['image_suggestions']}"
        )
        print(
            f"  破折号：{m['em_dashes']}/3 | 对立递进句：{m['antithesis_count']}/2 | "
            f"最长连续纯文字段：{m['max_consecutive_plain_paragraphs']}/4"
        )
        if report['warnings']:
            print("\n  [WARN] 改进提醒：")
            for w in report['warnings']:
                print(f"    - {w}")
        if report['errors']:
            print("\n  [ERROR] 硬红线阻塞项：")
            for err in report['errors']:
                print(f"    - {err}")
            print("=" * 50)
            sys.exit(1)
        print("\n  [OK] 成稿硬红线全部通过。")
        print("=" * 50)
        return

    # 只生成 HTML 模式
    if args.html_only:
        md_path = Path(args.markdown)
        if not md_path.exists():
            print(f"[ERROR] 文件不存在：{args.markdown}", file=sys.stderr)
            sys.exit(1)
        md_text = md_path.read_text(encoding='utf-8')
        article_html = md_to_wechat_html(
            md_text,
            primary_color=override_color,
            theme=theme_name,
            external_link_footnotes=link_footnotes,
            signature=signature,
        )
        title, _ = extract_title_and_body(md_text)
        preview_cfg = dict(wechat_cfg)
        if preview_cfg.get('default_digest_source') == 'manual' and not args.digest:
            preview_cfg['default_digest_source'] = 'summary_section'
        preview_digest = _resolve_digest(md_text, preview_cfg, output_cfg, args.digest)
        stats = compute_article_stats(md_text)
        audit = audit_article(md_text, config=config, md_dir=md_path.parent)
        preview_author = (
            args.author
            if args.author is not None
            else (wechat_cfg.get('default_author') or author_cfg.get('name', ''))
        )
        preview_cover_src = ''
        if args.cover:
            cover_p = Path(args.cover).expanduser()
            if cover_p.exists():
                try:
                    preview_cover_src = os.path.relpath(cover_p.resolve(), md_path.resolve().parent)
                except ValueError:
                    preview_cover_src = cover_p.resolve().as_uri()
        if not preview_cover_src:
            preview_cover_src = extract_cover_src_for_preview(md_text)

        full_page = build_preview_html(
            title,
            article_html,
            primary_color=resolved_theme['accent'],
            digest=preview_digest,
            stats=stats,
            theme=resolved_theme['name'],
            audit=audit,
            cover_src=preview_cover_src,
            author=preview_author,
        )
        out_path = md_path.with_suffix('.html')
        out_path.write_text(full_page, encoding='utf-8')
        print(f"[OK] HTML 预览页已生成：{out_path}（主题：{resolved_theme['name']}，约 {stats['word_count']} 字）")
        print("[INFO] 用浏览器打开后，可切换手机/桌面视图并点击右侧「一键复制正文」。")
        return

    try:
        result = publish_article(
            md_file=args.markdown,
            cover_image=args.cover,
            thumb_media_id=args.thumb_media_id,
            config=config,
            author=args.author,
            digest=args.digest,
            theme=args.theme,
            external_link_footnotes=link_footnotes,
            upload_remote_images=args.upload_remote_images,
            dry_run=args.dry_run,
        )
        if args.dry_run:
            if args.json_output:
                print(json.dumps(result, ensure_ascii=False, indent=2))
                if result['validation']['errors'] or result['audit']['errors']:
                    sys.exit(1)
                return
            v = result['validation']
            audit = result['audit']
            stats = result['stats']
            print("\n" + "=" * 50)
            print("  Dry-Run 发布前预检报告（未调用微信 API）")
            print("=" * 50)
            print(f"  标题（{len(result['title'])}/64 字）：{result['title']}")
            print(f"  作者（{len(result['author'])}/8 字）：{result['author'] or '（未设置）'}")
            print(f"  摘要（{len(result['digest'])}/120 字）：{result['digest'] or '（空）'}")
            print(f"  主题：{result['theme']} | 正文字数：约 {stats['word_count']} 字（约 {stats['read_minutes']} 分钟）")
            print(f"  HTML 体积：{v['html_bytes']} bytes | 本地正文图：{len(v['local_images'])} 张")
            print(f"  封面：{'就绪' if result['has_cover'] else '未设置（将使用空白占位封面）'}")
            merged_warnings = list(dict.fromkeys(v['warnings'] + audit['warnings']))
            merged_errors = list(dict.fromkeys(v['errors'] + audit['errors']))
            if merged_warnings:
                print("\n  [WARN] 提醒项：")
                for w in merged_warnings:
                    print(f"    - {w}")
            if merged_errors:
                print("\n  [ERROR] 阻塞项：")
                for e in merged_errors:
                    print(f"    - {e}")
                print("=" * 50)
                sys.exit(1)
            print("\n  [OK] 所有硬校验通过，可执行正式发布。")
            print("=" * 50)
            return

        print("\n" + "=" * 50)
        print("  草稿已成功发布到微信公众号后台！")
        print("=" * 50)
        print(f"  标题：{result['title']}")
        print(f"  作者：{result['author'] or '（未设置）'}")
        print(f"  封面：{'已上传/复用' if result['has_cover'] else '空白占位封面（请在后台替换）'}")
        print(f"  media_id：{result['media_id']}")
        print()
        print("  查看草稿：https://mp.weixin.qq.com → 内容 → 草稿箱")
        print(f"  找到《{result['title']}》，点击发布。")
        print("=" * 50)
    except (RuntimeError, ValueError, FileNotFoundError) as e:
        print(f"\n[ERROR] {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[INFO] 已取消", file=sys.stderr)
        sys.exit(130)


if __name__ == '__main__':
    main()
