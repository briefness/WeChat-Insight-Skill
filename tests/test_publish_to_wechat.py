import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


MODULE_PATH = Path(__file__).parents[1] / "tools" / "publish_to_wechat.py"
SPEC = importlib.util.spec_from_file_location("publish_to_wechat", MODULE_PATH)
publish_to_wechat = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publish_to_wechat)


class MarkdownToWechatHtmlTests(unittest.TestCase):
    def test_excludes_usage_assumptions_and_summary(self):
        markdown = """# 示例标题

> **使用假设**：项目复盘；目标读者为开发者。
>
> 这段也是使用假设的补充说明。

## 备选标题（3 个）

1. 不应出现在 HTML 中的备选标题

## 摘要

这段摘要不应出现在 HTML 中。

## 正文

这是需要保留的正文。

## 正文里的使用假设讨论

这里正常讨论使用假设，也应该保留。

## 转发文案

这段也不应出现。
"""

        html = publish_to_wechat.md_to_wechat_html(markdown)

        self.assertNotIn("项目复盘", html)
        self.assertNotIn("使用假设的补充说明", html)
        self.assertNotIn("不应出现在 HTML 中的备选标题", html)
        self.assertNotIn("备选标题（3 个）", html)
        self.assertNotIn("这段摘要不应出现在", html)
        self.assertNotIn(">摘要<", html)
        self.assertNotIn(">正文</h2>", html)
        self.assertIn("这是需要保留的正文", html)
        self.assertIn("正文里的使用假设讨论", html)
        self.assertIn("这里正常讨论使用假设", html)
        self.assertNotIn("这段也不应出现", html)

    def test_excludes_usage_assumptions_heading_section(self):
        markdown = """# 示例标题

## 使用假设

这段假设不应出现在 HTML 中。

## 正文

正文需要保留。
"""

        html = publish_to_wechat.md_to_wechat_html(markdown)

        self.assertNotIn("这段假设不应出现", html)
        self.assertIn("正文需要保留", html)

    def test_escapes_html_and_protects_inline_code_from_emphasis(self):
        markdown = """# 测试标题

正文含泛型 Array<string> 和条件 a < b && c > d，行内代码 `**kwargs` 和 `a * b * c`，链接 [`**cmd**`](https://example.com?a=1&b=2)。
"""

        html = publish_to_wechat.md_to_wechat_html(
            markdown, primary_color="#123456", external_link_footnotes=False
        )

        self.assertIn("Array&lt;string&gt;", html)
        self.assertIn("a &lt; b &amp;&amp; c &gt; d", html)
        self.assertIn(">**kwargs</code>", html)
        self.assertIn(">a * b * c</code>", html)
        self.assertNotIn("<em> b </em>", html)
        self.assertIn('href="https://example.com?a=1&amp;b=2"', html)
        self.assertIn(">**cmd**</code></a>", html)

    def test_external_links_convert_to_deduped_footnotes_while_wechat_links_stay_inline(self):
        markdown = """# 测试标题

参考 [官方文档](https://example.com/docs) 与 [重复引用](https://example.com/docs)，以及 [公众号历史文章](https://mp.weixin.qq.com/s/abc)。
"""

        html = publish_to_wechat.md_to_wechat_html(markdown)

        self.assertIn("参考链接", html)
        self.assertEqual(2, html.count(">[1]</sup>"))
        self.assertIn("官方文档：https://example.com/docs", html)
        self.assertNotIn('href="https://example.com/docs"', html)
        self.assertIn('href="https://mp.weixin.qq.com/s/abc"', html)

    def test_builtin_themes_apply_distinct_accents_and_quote_backgrounds(self):
        markdown = "# 主题测试\n\n> 一段引用\n"

        tech_html = publish_to_wechat.md_to_wechat_html(markdown, theme="tech")
        minimal_html = publish_to_wechat.md_to_wechat_html(markdown, theme="minimal")

        self.assertIn("#2563EB", tech_html)
        self.assertIn("#EFF6FF", tech_html)
        self.assertIn("#1a1a1a", minimal_html)
        self.assertIn("#f7f7f7", minimal_html)

    def test_strips_revision_notes_and_preserves_code_block_headings(self):
        markdown = """# 测试标题

```markdown
## 转发文案
代码块里的示例不应截断正文
```

正文继续保留。

---

## 本次修改说明

- 修改了标题
"""

        html = publish_to_wechat.md_to_wechat_html(markdown)

        self.assertIn("代码块里的示例不应截断正文", html)
        self.assertIn("正文继续保留", html)
        self.assertNotIn("本次修改说明", html)
        self.assertNotIn("修改了标题", html)

    def test_blockquote_handles_blank_quote_line_and_h3_uses_primary_color(self):
        markdown = """# 测试标题

### 小节标题

> 第一段引用
>
> 第二段引用

![](demo.png)
"""

        html = publish_to_wechat.md_to_wechat_html(markdown, primary_color="#2266AA")

        self.assertIn("border-left: 3px solid #2266AA;", html)
        self.assertEqual(1, html.count("<blockquote"))
        self.assertIn("第一段引用<br/><br/>第二段引用", html)
        self.assertNotIn("font-size: 12px;", html)

    def test_renders_h4_strikethrough_task_list_and_markdown_table(self):
        markdown = """# 语法兜底测试

#### 四级子标题

这里有 ~~旧方案~~ 和新方案。

- [x] 已完成步骤
- [ ] 待完成步骤

| 方案 | 成本 |
|------|------|
| A | 低 |
| B | 高 |
"""

        html = publish_to_wechat.md_to_wechat_html(markdown)

        self.assertIn("<h4 ", html)
        self.assertIn("四级子标题</h4>", html)
        self.assertIn("<del ", html)
        self.assertIn("旧方案</del>", html)
        self.assertIn(">☑</span>已完成步骤", html)
        self.assertIn(">☐</span>待完成步骤", html)
        self.assertIn("<table ", html)
        self.assertIn(">方案</th>", html)
        self.assertIn(">低</td>", html)

    def test_dry_run_warns_on_markdown_table_and_oversized_inline_image(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            big_img = Path(tmp_dir) / "huge.png"
            big_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * (1024 * 1024 + 512))
            article_path = Path(tmp_dir) / "article.md"
            article_path.write_text(
                "# 预检测试\n\n![大图](huge.png)\n\n| 列1 | 列2 |\n|---|---|\n| 1 | 2 |\n",
                encoding="utf-8",
            )

            report = publish_to_wechat.publish_article(str(article_path), dry_run=True)
            warnings = report["validation"]["warnings"]

            self.assertTrue(any("1MB" in w for w in warnings))
            self.assertTrue(any("Markdown 表格" in w for w in warnings))

    def test_small_inline_image_skips_compression(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            small_img = Path(tmp_dir) / "small.png"
            small_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 1024)

            path, cleanup = publish_to_wechat.compress_inline_image_if_needed(str(small_img))

            self.assertEqual(str(small_img), path)
            self.assertIsNone(cleanup)

    def test_preview_html_escapes_title_and_script_closing_tag(self):
        article_html = publish_to_wechat.md_to_wechat_html(
            "# A <B> 标题\n\n```html\n<script>alert(1)</script>\n```\n"
        )
        page = publish_to_wechat.build_preview_html(
            "A <B> 标题",
            article_html,
            primary_color="#2266AA",
            digest="测试摘要内容",
            stats={"word_count": 420, "read_minutes": 1},
            theme="tech",
        )

        self.assertIn("<title>A &lt;B&gt; 标题 — 微信公众号预览</title>", page)
        self.assertIn("--primary: #2266AA;", page)
        self.assertNotIn('</script>"', page)
        self.assertIn("fallbackCopyHtml(ARTICLE_HTML);", page)
        self.assertIn("setView('mobile')", page)
        self.assertIn("约 420 字", page)
        self.assertIn("复制标题", page)
        self.assertIn("复制摘要", page)

    def test_upload_local_images_skips_code_blocks_and_trailing_metadata(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            img = Path(tmp_dir) / "real.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            api = MagicMock()
            api.upload_inline_image.return_value = "https://mmbiz.qpic.cn/real"

            md = """# 标题

![真实图](real.png)

```markdown
![示例图](missing-in-code.png)
```

## 发布前检查

![元信息图](missing-in-meta.png)
"""
            updated = publish_to_wechat.upload_local_images(md, api, Path(tmp_dir))

            api.upload_inline_image.assert_called_once_with(str(img))
            self.assertIn("![真实图](https://mmbiz.qpic.cn/real)", updated)
            self.assertIn("![示例图](missing-in-code.png)", updated)
            self.assertIn("![元信息图](missing-in-meta.png)", updated)

    def test_upload_multipart_retries_once_on_40001(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            img = Path(tmp_dir) / "cover.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            api = publish_to_wechat.WechatAPI("app-id", "secret")
            api._access_token = "expired-token"

            resp_expired = MagicMock()
            resp_expired.__enter__.return_value.read.return_value = b'{"errcode": 40001, "errmsg": "invalid credential"}'
            resp_ok = MagicMock()
            resp_ok.__enter__.return_value.read.return_value = b'{"media_id": "new-media-id"}'

            with patch.object(publish_to_wechat.urllib.request, "urlopen", side_effect=[resp_expired, resp_ok]), \
                 patch.object(api, "_fetch_access_token", side_effect=lambda: setattr(api, "_access_token", "fresh-token") or "fresh-token"):
                media_id = api.upload_cover_image(str(img))

            self.assertEqual("new-media-id", media_id)
            self.assertEqual("fresh-token", api._access_token)


class DigestExtractionTests(unittest.TestCase):
    def test_prefers_explicit_summary_over_delivery_metadata(self):
        markdown = """# 示例标题

> **使用假设**：项目复盘。
>
> 使用假设的补充文字。

## 备选标题（3 个）

1. 第一个备选标题

## 摘要

这是应该进入公众号后台的摘要。

## 正文

这是正文第一段。
"""

        digest = publish_to_wechat.extract_digest(markdown)

        self.assertEqual("这是应该进入公众号后台的摘要。", digest)

    def test_falls_back_to_first_body_paragraph(self):
        markdown = """# 示例标题

> **使用假设**：项目复盘。

## 正文

这是正文第一段。

这是正文第二段。
"""

        digest = publish_to_wechat.extract_digest(markdown)

        self.assertEqual("这是正文第一段。", digest)

    def test_can_explicitly_use_first_body_paragraph(self):
        markdown = """# 示例标题

## 摘要

这是摘要区块。

## 正文

这是正文第一段。
"""

        digest = publish_to_wechat.extract_digest(
            markdown,
            source="first_paragraph"
        )

        self.assertEqual("这是正文第一段。", digest)


class PublishDefaultsTests(unittest.TestCase):
    def publish_and_get_article(self, config):
        with tempfile.TemporaryDirectory() as tmp_dir:
            article_path = Path(tmp_dir) / "article.md"
            article_path.write_text("# 示例标题\n\n## 正文\n\n正文内容。\n", encoding="utf-8")
            api = MagicMock()
            api.create_draft.return_value = "media-id"

            with patch.object(publish_to_wechat, "WechatAPI", return_value=api), \
                 patch.object(publish_to_wechat, "append_history"), \
                 patch.dict(os.environ, {"WECHAT_APP_ID": "app-id", "WECHAT_APP_SECRET": "secret"}):
                publish_to_wechat.publish_article(str(article_path), config=config)

            return api.create_draft.call_args.args[0][0]

    def test_comments_are_open_by_default(self):
        article = self.publish_and_get_article({})

        self.assertEqual(1, article["need_open_comment"])

    def test_explicit_comment_setting_is_respected(self):
        article = self.publish_and_get_article({"wechat": {"need_open_comment": False}})

        self.assertEqual(0, article["need_open_comment"])

    def test_manual_digest_source_requires_digest_argument(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            article_path = Path(tmp_dir) / "article.md"
            article_path.write_text("# 示例标题\n\n## 正文\n\n正文内容。\n", encoding="utf-8")
            api = MagicMock()

            with patch.object(publish_to_wechat, "WechatAPI", return_value=api), \
                 patch.dict(os.environ, {"WECHAT_APP_ID": "app-id", "WECHAT_APP_SECRET": "secret"}):
                with self.assertRaisesRegex(ValueError, "必须通过 --digest 提供摘要"):
                    publish_to_wechat.publish_article(
                        str(article_path),
                        config={"wechat": {"default_digest_source": "manual"}},
                    )

            api.create_draft.assert_not_called()

    def test_dry_run_validates_without_credentials_or_api_calls(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            article_path = Path(tmp_dir) / "article.md"
            article_path.write_text(
                "# 正常标题\n\n## 摘要\n\n这是一段正常摘要。\n\n## 正文\n\n正文内容包含一些中文测试。\n\n![缺失图](missing.png)\n",
                encoding="utf-8",
            )

            with patch.object(publish_to_wechat, "WechatAPI") as api_cls, \
                 patch.dict(os.environ, {}, clear=True):
                result = publish_to_wechat.publish_article(
                    str(article_path),
                    author="独立开发者",
                    theme="tech",
                    dry_run=True,
                )

            api_cls.assert_not_called()
            self.assertTrue(result["dry_run"])
            self.assertEqual("tech", result["theme"])
            self.assertEqual([], result["validation"]["errors"])
            self.assertIn("missing.png", result["validation"]["missing_images"])
            self.assertGreater(result["stats"]["word_count"], 0)

    def test_publish_rejects_oversized_wechat_fields_before_api_call(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            article_path = Path(tmp_dir) / "article.md"
            long_title = "标" * 65
            article_path.write_text(f"# {long_title}\n\n## 正文\n\n正文内容。\n", encoding="utf-8")

            with patch.object(publish_to_wechat, "WechatAPI") as api_cls, \
                 patch.dict(os.environ, {"WECHAT_APP_ID": "app-id", "WECHAT_APP_SECRET": "secret"}):
                with self.assertRaisesRegex(ValueError, "标题超出微信上限"):
                    publish_to_wechat.publish_article(str(article_path), author="超过八个字的作者名称")

            api_cls.assert_not_called()


    def test_auto_uploads_blank_placeholder_cover_when_no_cover_given(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            article_path = Path(tmp_dir) / "article.md"
            article_path.write_text("# 无封面测试\n\n## 正文\n\n正文内容。\n", encoding="utf-8")
            captured_png = []

            def _fake_upload_cover(img_path):
                captured_png.append(Path(img_path).read_bytes())
                return "auto-blank-thumb-id"

            api = MagicMock()
            api.upload_cover_image.side_effect = _fake_upload_cover
            api.create_draft.return_value = "draft-123"

            with patch.object(publish_to_wechat, "WechatAPI", return_value=api), \
                 patch.object(publish_to_wechat, "append_history"), \
                 patch.dict(os.environ, {"WECHAT_APP_ID": "app-id", "WECHAT_APP_SECRET": "secret"}):
                result = publish_to_wechat.publish_article(
                    str(article_path),
                    config={"author": {"name": "Fallback", "signature": "作者签名档"}},
                )

            draft_payload = api.create_draft.call_args.args[0][0]
            self.assertEqual("auto-blank-thumb-id", draft_payload["thumb_media_id"])
            self.assertEqual("Fallback", draft_payload["author"])
            self.assertIn("作者签名档", draft_payload["content"])
            self.assertFalse(result["has_cover"])
            self.assertEqual(1, len(captured_png))
            self.assertTrue(captured_png[0].startswith(b"\x89PNG\r\n\x1a\n"))

    def test_reuses_configured_default_thumb_media_id_without_uploading(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            article_path = Path(tmp_dir) / "article.md"
            article_path.write_text("# 复用封面测试\n\n## 正文\n\n正文内容。\n", encoding="utf-8")
            api = MagicMock()
            api.create_draft.return_value = "draft-456"

            with patch.object(publish_to_wechat, "WechatAPI", return_value=api), \
                 patch.object(publish_to_wechat, "append_history"), \
                 patch.dict(os.environ, {"WECHAT_APP_ID": "app-id", "WECHAT_APP_SECRET": "secret"}):
                result = publish_to_wechat.publish_article(
                    str(article_path),
                    config={"wechat": {"default_thumb_media_id": "preset-thumb-id"}},
                )

            api.upload_cover_image.assert_not_called()
            draft_payload = api.create_draft.call_args.args[0][0]
            self.assertEqual("preset-thumb-id", draft_payload["thumb_media_id"])
            self.assertTrue(result["has_cover"])


class HardeningAndAuditTests(unittest.TestCase):
    def test_strips_image_suggestions_from_html_while_warning_in_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            article_path = Path(tmp_dir) / "article.md"
            article_path.write_text(
                "# 配图降级测试\n\n## 正文\n\n第一段正文。\n\n"
                "> 【配图建议：流程图；橘猫代表执行器；4:3】\n\n第二段正文。\n",
                encoding="utf-8",
            )
            html = publish_to_wechat.md_to_wechat_html(article_path.read_text(encoding="utf-8"))
            report = publish_to_wechat.publish_article(str(article_path), dry_run=True)

            self.assertNotIn("配图建议", html)
            self.assertNotIn("橘猫代表执行器", html)
            self.assertIn("第一段正文", html)
            self.assertIn("第二段正文", html)
            self.assertTrue(any("配图建议" in w for w in report["validation"]["warnings"]))

    def test_renders_sublists_parentheses_urls_code_whitespace_and_sanitizes_inputs(self):
        markdown = """# 解析加固测试

- 顶层条目
  - 二级子条目

1. 第一步
  1. 子步骤

计算 **2 * 3 = 6**，参考 [RAG (检索增强)](https://en.wikipedia.org/wiki/RAG_(AI)) 与 [危险链接](data:text/html,<script>1</script>)。

```python
def hello():
    return 42
```
"""
        html = publish_to_wechat.md_to_wechat_html(
            markdown,
            primary_color="#999999; background:red",
            external_link_footnotes=True,
        )

        self.assertIn(">◦</span>二级子条目", html)
        self.assertIn("padding-left: 2.4em;", html)
        self.assertIn("<strong style=\"font-weight: bold; color: #F4845F;\">2 * 3 = 6</strong>", html)
        self.assertIn("https://en.wikipedia.org/wiki/RAG_(AI)", html)
        self.assertIn('href="#"', html)
        self.assertNotIn("background:red", html)
        self.assertIn("white-space: pre;", html)

    def test_digest_strips_markdown_syntax_and_truncates_cleanly(self):
        markdown = """# 标题

## 正文

把 **`publish_to_wechat.py`** 接入 [官方接口](https://mp.weixin.qq.com) 后，发布耗时明显缩短。接下来再验证长摘要在标点处优雅截断而不会劈成半截词。
"""
        digest = publish_to_wechat.extract_digest(markdown, max_len=46, source="first_paragraph")

        self.assertNotIn("**", digest)
        self.assertNotIn("`", digest)
        self.assertNotIn("https://", digest)
        self.assertLessEqual(len(digest), 46)
        self.assertTrue(digest.endswith("…"))

    def test_ssrf_guard_rejects_loopback_and_private_addresses(self):
        with patch.object(
            publish_to_wechat.socket,
            "getaddrinfo",
            return_value=[(2, 1, 6, "", ("127.0.0.1", 0))],
        ):
            self.assertFalse(publish_to_wechat._is_safe_public_url("http://localhost/a.png"))

        with patch.object(
            publish_to_wechat.socket,
            "getaddrinfo",
            return_value=[(2, 1, 6, "", ("10.0.0.8", 0))],
        ):
            self.assertFalse(publish_to_wechat._is_safe_public_url("https://internal.example/a.png"))

        self.assertFalse(publish_to_wechat._is_safe_public_url("file:///etc/passwd"))

    def test_audit_rejects_contract_and_safety_violations(self):
        bad_md = """# 标题 A

## 备选标题（3 个）

1. **推荐：标题 B**
2. 备选二
3. 备选三

## 摘要

太短摘要。

## 正文

[GLOBAL STYLE — WeChat-Insight-Skill]

这里有脚注[^1]，并且要求读者转发后解锁全文。

## 资料来源

- https://example.com
"""
        report = publish_to_wechat.audit_article(bad_md)
        joined_errors = "\n".join(report["errors"])

        self.assertIn("首行一级标题与备选“推荐”标题不一致", joined_errors)
        self.assertIn("[GLOBAL STYLE", joined_errors)
        self.assertIn("脚注语法", joined_errors)
        self.assertIn("转发后解锁", joined_errors)
        self.assertIn("资料来源", joined_errors)

    def test_audit_flags_ai_cliches_em_dashes_antithesis_and_text_wall_while_masking_quotes(self):
        noisy_md = """# 正常标题

## 正文

我们删掉了“值得注意的是”这类旧词。

但正文还是写了综上所述——第一处——第二处——第三处——第四处。

这不是甲，而是乙。这不仅是丙，更是丁。与其说是戊，不如说是己。

---

纯文字第一段。

纯文字第二段。

纯文字第三段。

纯文字第四段。

纯文字第五段。

![配图](ok.png)
"""
        report = publish_to_wechat.audit_article(noisy_md)
        joined_warnings = "\n".join(report["warnings"])

        # 引号内的“值得注意的是”不应误报，未加引号的“综上所述”应命中
        self.assertNotIn("值得注意的是", joined_warnings)
        self.assertIn("综上所述", joined_warnings)
        self.assertIn("破折号", joined_warnings)
        self.assertIn("对立/递进", joined_warnings)
        self.assertIn("连续纯文字达 5 段", joined_warnings)

    def test_cover_section_auto_resolves_for_publish_and_strips_from_body_html(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            cover_path = Path(tmp_dir) / "cover.png"
            publish_to_wechat.generate_blank_cover_png(cover_path, width=200, height=100)
            article_path = Path(tmp_dir) / "article.md"
            md_content = (
                "# 带封面区块测试\n\n## 摘要\n\n这是一段长度刚好的文章摘要内容，说明为什么做这个项目以及最终带来了什么变化。\n\n"
                "## 封面图\n\n![封面：示意图](cover.png)\n\n"
                "## 正文\n\n这是真正要进公众号正文的内容。\n"
            )
            article_path.write_text(md_content, encoding="utf-8")

            html = publish_to_wechat.md_to_wechat_html(md_content)
            self.assertNotIn("cover.png", html)
            self.assertIn("真正要进公众号正文的内容", html)

            api = MagicMock()
            api.upload_cover_image.return_value = "real-cover-media-id"
            api.create_draft.return_value = "draft-789"

            with patch.object(publish_to_wechat, "WechatAPI", return_value=api), \
                 patch.object(publish_to_wechat, "append_history"), \
                 patch.dict(os.environ, {"WECHAT_APP_ID": "app-id", "WECHAT_APP_SECRET": "secret"}):
                result = publish_to_wechat.publish_article(str(article_path))

            api.upload_cover_image.assert_called_once_with(str(cover_path.resolve()))
            self.assertTrue(result["has_cover"])

    def test_audit_flags_missing_cover_tech_doc_form_labels_and_manual_screenshot_nag(self):
        doc_like_md = """# 技术文档风反例

## 摘要

这是一段用来测试遗漏封面图以及工单表单标签与手动补图话术的完整交付摘要内容。

## 正文

**触发场景：** 用户点击按钮。

**根本原因：** 状态未重置。

请手动补充截图放到这里。

![配图](ok.png)
"""
        report = publish_to_wechat.audit_article(doc_like_md)
        joined_errors = "\n".join(report["errors"])
        joined_warnings = "\n".join(report["warnings"])

        self.assertIn("请手动补充截图", joined_errors)
        self.assertIn("未检测到封面图", joined_warnings)
        self.assertIn("工单/技术文档式表单标签", joined_warnings)

    def test_renders_gfm_callouts_highlight_mac_code_header_and_editorial_theme(self):
        markdown = """# 开源借鉴特性测试

正文包含 ==核心记忆点== 的轻高亮。

> [!TIP]
> 手机长文最多放 1–2 处提示卡即可。

> [!WARNING]
> 别忘了先在本地跑 `--check`。

```python
print("ok")
```
"""
        html = publish_to_wechat.md_to_wechat_html(markdown, theme="editorial")
        digest = publish_to_wechat.extract_digest(markdown, source="first_paragraph")

        self.assertIn("<mark ", html)
        self.assertIn("#CCFBF1", html)
        self.assertIn("核心记忆点</mark>", html)
        self.assertNotIn("==", digest)
        self.assertIn("实用建议</p>", html)
        self.assertIn("避坑提醒</p>", html)
        self.assertIn("border-left: 4px solid #0F766E;", html)
        self.assertIn(">python</span>", html)
        self.assertIn("#f38ba8", html)

    def test_callout_marker_stripped_from_digest_and_excess_callouts_warned(self):
        md = """# 提示卡边界测试

## 正文

> [!TIP]
> 第一条核心建议文字不应在摘要里带出方括号标签。

> [!NOTE]
> 第二条提示。

> [!WARNING]
> 第三条提示，触发过多提醒。

![配图](ok.png)
"""
        digest = publish_to_wechat.extract_digest(md, source="first_paragraph")
        report = publish_to_wechat.audit_article(md)

        self.assertNotIn("[!TIP]", digest)
        self.assertTrue(digest.startswith("第一条核心建议文字"))
        self.assertTrue(any("语义提示卡" in w for w in report["warnings"]))

    def test_preview_html_shows_cover_and_title_visually_while_keeping_copied_body_pure(self):
        md = "# 视觉预览标题\n\n## 封面图\n\n![封面](assets/cover.png)\n\n## 正文\n\n纯正文第一段。\n"
        article_html = publish_to_wechat.md_to_wechat_html(md)
        cover_src = publish_to_wechat.extract_cover_src_for_preview(md)
        page = publish_to_wechat.build_preview_html(
            "视觉预览标题",
            article_html,
            cover_src=cover_src,
            author="Lucas",
        )

        # 预览页可见区域包含封面、标题与作者
        self.assertIn('<img class="wx-cover-img" src="assets/cover.png"', page)
        self.assertIn('<h1 class="wx-title">视觉预览标题</h1>', page)
        self.assertIn('<span class="wx-author">Lucas</span>', page)
        # 剪贴板复制用的 ARTICLE_HTML 与纯文本提取均只针对纯正文区
        self.assertNotIn("assets/cover.png", article_html)
        self.assertNotIn("视觉预览标题", article_html)
        self.assertIn("document.getElementById('article-body')", page)

    def test_audit_flags_fence_sitting_public_pool_throttling_monotonous_sentences_and_overlength(self):
        long_even_sentences = "。".join(
            f"第{i}句是一段长度几乎完全相同且没有任何短句停顿的机械技术说明文字用来模拟机器生成语感"
            for i in range(1, 16)
        ) + "。"
        md = (
            "# 公域与真人感门控测试\n\n## 正文\n\n"
            f"{long_even_sentences}\n\n"
            "总体来说这两种方案各有优劣，建议大家按需选择，需要源码请扫码进群或者加我微信领取。\n\n"
            "![配图](ok.png)\n"
        )
        report = publish_to_wechat.audit_article(
            md,
            config={"output": {"max_recommended_words": 200}},
        )
        joined = "\n".join(report["warnings"])

        self.assertIn("端水套话", joined)
        self.assertIn("疑似导流高危词", joined)
        self.assertIn("句式过于匀称绵长", joined)
        self.assertIn("正文字数偏长", joined)

    def test_audit_warns_on_bland_report_style_and_overlong_titles(self):
        bland_md = (
            "# 关于公众号写作自动化系统的实践与总结\n\n"
            "## 封面图\n\n![封面](ok.png)\n\n"
            "## 正文\n\n短句收束。这里是一段正常推进的实战叙述内容，专门验证平淡汇报腔标题门控。\n\n"
            "![配图](body.png)\n"
        )
        bland_report = publish_to_wechat.audit_article(bland_md)
        self.assertTrue(any("标题偏平淡汇报腔" in w for w in bland_report["warnings"]))

        long_md = (
            "# 我在过去三个月里是如何一步一步把公众号自动排版与多图生成工作流搭建起来的\n\n"
            "## 封面图\n\n![封面](ok.png)\n\n"
            "## 正文\n\n短句收束。这里是一段正常推进的实战叙述内容，专门验证手机信息流超长标题门控。\n\n"
            "![配图](body.png)\n"
        )
        long_report = publish_to_wechat.audit_article(long_md)
        self.assertTrue(any("标题偏长" in w for w in long_report["warnings"]))


if __name__ == "__main__":
    unittest.main()
