import importlib.util
import json
import re
import unittest
from pathlib import Path, PurePosixPath


REPO_ROOT = Path(__file__).resolve().parents[1]
PUBLISH_MODULE_PATH = REPO_ROOT / "tools" / "publish_to_wechat.py"
SPEC = importlib.util.spec_from_file_location("publish_to_wechat", PUBLISH_MODULE_PATH)
publish_to_wechat = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publish_to_wechat)

LINK_RE = re.compile(r"\[[^\]]*\]\((?!https?://|mailto:|#)([^)]+)\)")


class SkillRepositoryIntegrityTests(unittest.TestCase):
    def test_skill_frontmatter_is_valid_and_within_limits(self):
        skill_md = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        match = re.match(r"\A---\s*\n(.*?)\n---\s*\n", skill_md, re.DOTALL)
        self.assertIsNotNone(match, "SKILL.md 必须包含 YAML frontmatter")
        frontmatter = match.group(1)
        name_match = re.search(r"^name:\s*([a-z0-9-]+)\s*$", frontmatter, re.MULTILINE)
        self.assertIsNotNone(name_match, "SKILL.md name 必须为小写连字符格式")
        self.assertEqual("wechat-article-writer", name_match.group(1))
        self.assertIn("description:", frontmatter)
        self.assertLessEqual(len(frontmatter), 1200)

    def test_all_markdown_relative_links_and_indexed_files_exist(self):
        md_files = [
            p for p in REPO_ROOT.rglob("*.md")
            if ".git" not in p.parts
        ]
        self.assertGreaterEqual(len(md_files), 14)

        for md_file in md_files:
            # 移除 fenced code blocks 与行内代码，避免语法示例片段误判为真实链接
            raw_no_code = re.sub(r"```[\s\S]*?```", "", md_file.read_text(encoding="utf-8"))
            raw_no_code = re.sub(r"`[^`\n]+`", "", raw_no_code)
            for target in LINK_RE.findall(raw_no_code):
                cleaned = target.strip().strip("<>").split("#", 1)[0]
                if not cleaned:
                    continue
                self.assertNotIn("..", PurePosixPath(cleaned).parts, f"{md_file} 包含越界路径: {target}")
                resolved = (md_file.parent / cleaned).resolve()
                self.assertTrue(
                    resolved.exists(),
                    f"{md_file.relative_to(REPO_ROOT)} 引用了不存在的本地文件: {target}",
                )

        # 校验 SKILL.md 底部文件索引表列出的所有路径均真实存在
        skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        indexed_paths = re.findall(r"^\|\s*`([^`]+)`\s*\|", skill_text, re.MULTILINE)
        self.assertGreaterEqual(len(indexed_paths), 14)
        for rel in indexed_paths:
            self.assertTrue((REPO_ROOT / rel).exists(), f"SKILL.md 索引文件不存在: {rel}")

    def test_config_example_json_matches_documented_sections(self):
        cfg = json.loads((REPO_ROOT / "config.example.json").read_text(encoding="utf-8"))
        expected_sections = {"author", "positioning", "wechat", "brand", "output", "performance"}
        self.assertEqual(expected_sections, set(cfg.keys()))
        self.assertIn("default_thumb_media_id", cfg["wechat"])

    def test_demo_article_passes_deterministic_audit_without_errors_or_unexpected_warnings(self):
        demo_path = REPO_ROOT / "examples" / "demo-article.md"
        config = json.loads((REPO_ROOT / "config.example.json").read_text(encoding="utf-8"))
        report = publish_to_wechat.audit_article(
            demo_path.read_text(encoding="utf-8"),
            config=config,
            md_dir=demo_path.parent,
        )
        self.assertEqual([], report["errors"])
        self.assertEqual([], report["warnings"])


if __name__ == "__main__":
    unittest.main()
