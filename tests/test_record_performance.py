import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "tools" / "record_performance.py"
SPEC = importlib.util.spec_from_file_location("record_performance", MODULE_PATH)
record_performance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(record_performance)


class RecordPerformanceTests(unittest.TestCase):
    def test_matches_latest_history_and_preserves_null_for_missing_metrics(self):
        history = [
            {"time": "2026-11-20T10:00:00", "title": "旧文章", "media_id": "m-old"},
            {"time": "2026-11-25T21:00:00", "title": "新文章", "media_id": "m-new"},
        ]

        matched = record_performance.match_publish_history(history, use_latest=True)
        record = record_performance.build_performance_record(
            title=matched["title"],
            metrics={"reads": 1200, "shares": 45, "favorites": 60},
            config={"positioning": {"primary_audience": "独立开发者"}},
            history_match=matched,
            title_angle="认知冲突",
        )

        self.assertEqual("新文章", record["title"])
        self.assertEqual("2026-11-25", record["published_at"])
        self.assertEqual("m-new", record["media_id"])
        self.assertEqual("独立开发者", record["audience"])
        self.assertEqual(1200, record["metrics"]["reads"])
        self.assertIsNone(record["metrics"]["impressions"])
        self.assertIsNone(record["metrics"]["negative_feedback"])

    def test_diagnose_record_uses_only_provided_metrics(self):
        record = record_performance.build_performance_record(
            title="测试",
            metrics={
                "impressions": 10000,
                "clicks": 800,
                "reads": 750,
                "shares": 30,
                "favorites": 45,
                "completion_rate": 0.42,
                "negative_feedback": 2,
            },
        )

        hints = record_performance.diagnose_record(record)
        joined = "\n".join(hints)

        self.assertIn("8.0%", joined)
        self.assertIn("42.0%", joined)
        self.assertIn("转发率 4.0%", joined)
        self.assertIn("负反馈（2）", joined)

    def test_append_and_read_jsonl_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            perf_file = Path(tmp_dir) / "performance.jsonl"
            rec = record_performance.build_performance_record(
                title="回环测试",
                metrics={"reads": 500},
            )
            record_performance.append_performance_record(rec, perf_file)
            loaded = record_performance.read_jsonl(perf_file)

            self.assertEqual(1, len(loaded))
            self.assertEqual("回环测试", loaded[0]["title"])
            self.assertEqual(500, loaded[0]["metrics"]["reads"])

    def test_upsert_merges_metrics_idempotently_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            perf_file = Path(tmp_dir) / "performance.jsonl"
            rec_24h = record_performance.build_performance_record(
                title="幂等测试文章",
                metrics={"reads": 600, "shares": 15},
                history_match={"media_id": "m-100", "time": "2026-11-28T20:00:00"},
                account="测试号",
            )
            mode1 = record_performance.upsert_performance_record(rec_24h, perf_file)

            rec_72h = record_performance.build_performance_record(
                title="幂等测试文章",
                metrics={"reads": 1500, "favorites": 80},
                history_match={"media_id": "m-100", "time": "2026-11-28T20:00:00"},
                account="测试号",
                notes="72h 复盘",
            )
            mode2 = record_performance.upsert_performance_record(rec_72h, perf_file)
            loaded = record_performance.read_jsonl(perf_file)

            self.assertEqual("inserted", mode1)
            self.assertEqual("updated", mode2)
            self.assertEqual(1, len(loaded))
            self.assertEqual(1500, loaded[0]["metrics"]["reads"])
            self.assertEqual(15, loaded[0]["metrics"]["shares"])
            self.assertEqual(80, loaded[0]["metrics"]["favorites"])
            self.assertEqual("72h 复盘", loaded[0]["notes"])

    def test_infers_article_type_and_audience_from_markdown_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            md_path = Path(tmp_dir) / "post.md"
            md_path.write_text(
                "# 复盘标题\n\n> **使用假设**：项目复盘；目标读者为独立开发者；核心目标为涨粉。\n",
                encoding="utf-8",
            )
            rec = record_performance.build_performance_record(
                title="复盘标题",
                metrics={"reads": 900},
                history_match={"file": str(md_path), "time": "2026-11-29T10:00:00"},
            )

            self.assertEqual("项目复盘", rec["article_type"])
            self.assertEqual("独立开发者", rec["audience"])

    def test_comparable_baseline_filters_distribution_and_checks_sample_size(self):
        history_pool = [
            record_performance.build_performance_record(
                title=f"常规文{idx}",
                metrics={"reads": reads, "shares": shares, "favorites": 20},
                account="同账号",
                distribution_context="常规发布",
                title_angle="认知冲突",
            )
            for idx, (reads, shares) in enumerate([(1000, 40), (1200, 60), (1400, 70)], 1)
        ]
        # 混入一条社群额外分发的异口径记录，应被过滤排除
        history_pool.append(
            record_performance.build_performance_record(
                title="投放大爆款",
                metrics={"reads": 50000, "shares": 3000},
                account="同账号",
                distribution_context="社群分发",
            )
        )

        comparable = record_performance.filter_comparable_records(
            history_pool, account="同账号", distribution_context="常规发布"
        )
        summary = record_performance.summarize_comparable_records(comparable)

        self.assertEqual(3, summary["sample_count"])
        self.assertTrue(summary["is_stable_baseline"])
        self.assertEqual(1200, summary["median_reads"])
        self.assertEqual(1200, summary["angle_median_reads"]["认知冲突"])

        # 样本不足 3 篇时明确标注“单篇样本假设”
        cur = record_performance.build_performance_record(
            title="当前新文",
            metrics={"reads": 800, "shares": 16},
            account="同账号",
        )
        small_hints = "\n".join(record_performance.diagnose_record(cur, comparable_records=comparable[:1]))
        stable_hints = "\n".join(record_performance.diagnose_record(cur, comparable_records=comparable))
        self.assertIn("单篇样本假设", small_hints)
        self.assertIn("中位阅读 1200", stable_hints)


if __name__ == "__main__":
    unittest.main()
