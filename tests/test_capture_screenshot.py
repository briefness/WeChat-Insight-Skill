import importlib.util
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "tools" / "capture_screenshot.py"
SPEC = importlib.util.spec_from_file_location("capture_screenshot", MODULE_PATH)
capture_screenshot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture_screenshot)


class CaptureScreenshotUnitTests(unittest.TestCase):
    def test_strips_ansi_and_carriage_return_progress(self):
        raw = "\x1b[32m[OK]\x1b[0m Step 1\nDownloading 10%\rDownloading 100%\nDone"
        cleaned = capture_screenshot.strip_ansi(raw)
        self.assertEqual("[OK] Step 1\nDownloading 100%\nDone", cleaned)

    def test_redacts_home_path_and_common_secrets(self):
        raw = (
            "Loaded /Users/alice/project/.env\n"
            "OPENAI=sk-abcdefghijklmnopqrstuvwxyz1234\n"
            "WECHAT_APP_SECRET=mySuperSecretValue999\n"
            "AppID: wx1234567890abcdef\n"
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        )
        redacted = capture_screenshot.redact_sensitive_text(raw, home_dir="/Users/alice")

        self.assertIn("~/project/.env", redacted)
        self.assertNotIn("/Users/alice", redacted)
        self.assertNotIn("sk-abcdef", redacted)
        self.assertIn("sk-****", redacted)
        self.assertNotIn("mySuperSecretValue999", redacted)
        self.assertIn("wx12****cdef", redacted)
        self.assertIn("Bearer ****", redacted)

    def test_clamps_long_terminal_lines_and_row_count(self):
        many_lines = "\n".join(f"line-{i:02d}: " + ("x" * 100) for i in range(40))
        clamped = capture_screenshot.clamp_terminal_lines(many_lines, max_lines=10, max_cols=30)
        lines = clamped.splitlines()

        self.assertEqual(10, len(lines))
        self.assertTrue(any("中间省略" in line for line in lines))
        self.assertTrue(all(len(line) <= 30 for line in lines))

    def test_failed_command_raises_and_leaves_no_partial_png(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            out_png = Path(tmp_dir) / "should_not_exist.png"
            with self.assertRaises(RuntimeError):
                capture_screenshot.capture_command_screenshot(
                    "python3 -c 'import sys; sys.stderr.write(\"boom\"); sys.exit(2)'",
                    output_path=str(out_png),
                )
            self.assertFalse(out_png.exists())

    def test_inspect_png_rejects_tiny_or_corrupted_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad = Path(tmp_dir) / "tiny.png"
            bad.write_bytes(b"\x89PNG\r\n\x1a\n0000")
            with self.assertRaises(ValueError):
                capture_screenshot.inspect_png_dimensions(bad)

    def test_local_file_whitelist_rejects_non_web_sensitive_files(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            secret_file = Path(tmp_dir) / ".env"
            secret_file.write_text("SECRET=123", encoding="utf-8")
            json_file = Path(tmp_dir) / "config.json"
            json_file.write_text("{}", encoding="utf-8")
            ok_html = Path(tmp_dir) / "index.html"
            ok_html.write_text("<html></html>", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "仅允许网页文件"):
                capture_screenshot.normalize_url_or_file(str(secret_file))
            with self.assertRaisesRegex(ValueError, "仅允许网页文件"):
                capture_screenshot.normalize_url_or_file(json_file.as_uri())
            self.assertTrue(capture_screenshot.normalize_url_or_file(str(ok_html)).startswith("file://"))


@unittest.skipUnless(
    bool(capture_screenshot.find_chromium_binary()),
    "本机未安装 Chromium 内核浏览器，跳过端到端渲染测试",
)
class CaptureScreenshotIntegrationTests(unittest.TestCase):
    def test_captures_local_html_and_real_cli_output_to_retina_png(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            html_file = Path(tmp_dir) / "card.html"
            html_file.write_text(
                "<!DOCTYPE html><html><body style='padding:40px;background:#fff;'>"
                "<div id='box' style='width:480px;padding:32px;border-radius:12px;"
                "background:#F4845F;color:#fff;font-size:24px;'>项目界面自动化截图测试</div>"
                "</body></html>",
                encoding="utf-8",
            )
            ui_png = Path(tmp_dir) / "ui.png"
            ui_info = capture_screenshot.capture_url_screenshot(
                str(html_file),
                output_path=str(ui_png),
                selector="#box",
                wait_ms=100,
            )
            self.assertTrue(ui_png.is_file())
            self.assertGreater(ui_info["width"], 400)
            self.assertGreater(ui_info["bytes"], 2048)

            cmd_png = Path(tmp_dir) / "term.png"
            cmd_info = capture_screenshot.capture_command_screenshot(
                "python3 tools/publish_to_wechat.py examples/demo-article.md --config config.example.json --check",
                output_path=str(cmd_png),
                cwd=str(REPO_ROOT),
                title="publish_to_wechat.py --check",
            )
            self.assertTrue(cmd_png.is_file())
            self.assertGreater(cmd_info["width"], 800)
            self.assertGreater(cmd_info["bytes"], 8192)


if __name__ == "__main__":
    unittest.main()
