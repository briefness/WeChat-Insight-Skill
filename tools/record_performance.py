#!/usr/bin/env python3
"""
微信公众号发布表现录入与同口径复盘工具
将公众号后台实际可见的数据写入 performance.jsonl（支持同一篇多次幂等更新），
自动关联 history.jsonl 与 Markdown 成稿元信息，并按同账号同口径历史输出漏斗诊断或写前弱证据摘要。

用法:
    python3 tools/record_performance.py --title "文章标题" --reads 1200 --shares 45 --favorites 60
    python3 tools/record_performance.py --latest --reads 800 --shares 20 --notes "首屏完读不错"
    python3 tools/record_performance.py --list 5
    python3 tools/record_performance.py --summary [--pillar "AI 编程实战"]
"""

import argparse
import datetime
import json
import re
import statistics
import sys
from pathlib import Path


SKILL_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HISTORY_FILE = Path.home() / '.local' / 'share' / 'wechat-writer' / 'history.jsonl'
DEFAULT_PERFORMANCE_FILE = Path.home() / '.local' / 'share' / 'wechat-writer' / 'performance.jsonl'
KNOWN_ARTICLE_TYPES = ('技术科普', '教程干货', '项目复盘', '行业观察', '产品推广')


def load_config(
    config_path: str = None,
    cwd: Path = None,
    skill_root: Path = None,
    home: Path = None,
) -> dict:
    """按 Skill 优先级加载配置文件（兼容 .wechat-writer-config.json 与 config.local.json）。"""
    cwd = cwd or Path.cwd()
    skill_root = skill_root or SKILL_ROOT
    home = home or Path.home()

    candidates = []
    if config_path:
        candidates.append(Path(config_path).expanduser())
    candidates.extend([
        cwd / '.wechat-writer-config.json',
        cwd / 'config.local.json',
        skill_root / '.wechat-writer-config.json',
        skill_root / 'config.local.json',
        home / '.config' / 'wechat-writer' / 'config.json',
    ])

    seen = set()
    for path in candidates:
        if not path:
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding='utf-8'))
            except json.JSONDecodeError as e:
                print(f"[WARN] 配置文件格式错误：{path} ({e})", file=sys.stderr)
    return {}


def resolve_performance_file(config: dict, override: str = None) -> Path:
    """解析 performance.jsonl 路径，展开 ~。"""
    if override:
        return Path(override).expanduser()
    perf_cfg = config.get('performance', {}) if isinstance(config, dict) else {}
    configured = perf_cfg.get('history_file')
    if configured and isinstance(configured, str):
        return Path(configured).expanduser()
    return DEFAULT_PERFORMANCE_FILE


def resolve_lookback_count(config: dict, override: int = None) -> int:
    """解析回看同口径历史记录条数（默认 10）。"""
    if isinstance(override, int) and override > 0:
        return override
    perf_cfg = config.get('performance', {}) if isinstance(config, dict) else {}
    val = perf_cfg.get('lookback_count', 10)
    return val if isinstance(val, int) and val > 0 else 10


def read_jsonl(path: Path) -> list:
    """安全读取 JSONL 文件，跳过空行或损坏行。"""
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding='utf-8').splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(json.loads(stripped))
        except json.JSONDecodeError:
            continue
    return records


def write_jsonl(records: list, path: Path) -> None:
    """原子覆写 JSONL 文件（用于同一篇文章多次更新指标）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + '.tmp')
    content = ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records)
    tmp_path.write_text(content, encoding='utf-8')
    tmp_path.replace(path)


def match_publish_history(
    history_records: list,
    title: str = None,
    use_latest: bool = False,
) -> dict:
    """从 history.jsonl 中按标题或最近一条匹配发布记录。"""
    if not history_records:
        return {}
    if title:
        for rec in reversed(history_records):
            if rec.get('title') == title:
                return rec
        for rec in reversed(history_records):
            if title in (rec.get('title') or ''):
                return rec
    if use_latest:
        return history_records[-1]
    return {}


def infer_metadata_from_markdown(md_file: str) -> dict:
    """从已发布的本地 Markdown 交付稿中自动提取文章类型与目标读者（若文件仍存在）。"""
    if not md_file:
        return {}
    path = Path(md_file)
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return {}

    inferred = {}
    for line in text.splitlines()[:25]:
        stripped = line.strip()
        if '使用假设' in stripped:
            for t in KNOWN_ARTICLE_TYPES:
                if t in stripped:
                    inferred['article_type'] = t
                    break
            m_aud = re.search(r'目标读者(?:为|是)?\s*([^；;。\n]+)', stripped)
            if m_aud:
                inferred['audience'] = m_aud.group(1).strip()
            break
    return inferred


def build_performance_record(
    title: str,
    metrics: dict,
    config: dict = None,
    history_match: dict = None,
    account: str = '',
    article_type: str = '',
    content_pillar: str = '',
    audience: str = '',
    title_angle: str = '',
    title_hook: str = '',
    published_at: str = '',
    distribution_context: str = '常规发布',
    recommendation_observation: str = 'unknown',
    trend_context: str = '',
    notes: str = '',
) -> dict:
    """构建符合 recommendation-loop.md 与 user-config.md 规范的表现记录。"""
    config = config or {}
    positioning = config.get('positioning', {}) if isinstance(config, dict) else {}
    author_cfg = config.get('author', {}) if isinstance(config, dict) else {}
    wechat_cfg = config.get('wechat', {}) if isinstance(config, dict) else {}
    history_match = history_match or {}
    md_inferred = infer_metadata_from_markdown(history_match.get('file', ''))

    if not published_at:
        raw_time = history_match.get('time', '')
        published_at = raw_time[:10] if len(raw_time) >= 10 else datetime.date.today().isoformat()

    if not article_type:
        article_type = md_inferred.get('article_type', '')

    if not audience:
        audience = md_inferred.get('audience') or positioning.get('primary_audience', '')

    if not account:
        account = wechat_cfg.get('default_author') or author_cfg.get('name', '')

    metric_keys = [
        'impressions',
        'clicks',
        'reads',
        'read_through_rate',
        'completion_rate',
        'average_read_time',
        'shares',
        'favorites',
        'likes',
        'comments',
        'new_followers',
        'negative_feedback',
    ]
    normalized_metrics = {k: metrics.get(k, None) for k in metric_keys}

    record = {
        'account': account,
        'article_type': article_type,
        'content_pillar': content_pillar,
        'audience': audience,
        'title': title,
        'title_angle': title_angle,
        'title_hook': title_hook,
        'published_at': published_at,
        'media_id': history_match.get('media_id') or None,
        'distribution_context': distribution_context,
        'recommendation_observation': recommendation_observation or 'unknown',
        'trend_context': trend_context,
        'metrics': normalized_metrics,
        'notes': notes,
        'recorded_at': datetime.datetime.now().isoformat(timespec='seconds'),
    }
    return record


def filter_comparable_records(
    records: list,
    account: str = '',
    distribution_context: str = '常规发布',
    content_pillar: str = '',
    article_type: str = '',
    exclude_title: str = '',
    lookback_count: int = 10,
) -> list:
    """按 recommendation-loop.md 严格筛选同账号、同分发条件、相近栏目/类型的历史记录。"""
    matched = []
    for rec in records:
        if exclude_title and rec.get('title') == exclude_title:
            continue
        if account and rec.get('account') and rec.get('account') != account:
            continue
        if distribution_context and (rec.get('distribution_context') or '常规发布') != distribution_context:
            continue
        if content_pillar and rec.get('content_pillar') and rec.get('content_pillar') != content_pillar:
            continue
        if article_type and not content_pillar and rec.get('article_type') and rec.get('article_type') != article_type:
            continue
        matched.append(rec)
    return matched[-lookback_count:] if lookback_count > 0 else matched


def summarize_comparable_records(records: list) -> dict:
    """汇总同口径可比样本的中位数基线与标题角度分布（不估算缺失值）。"""
    reads_vals = []
    ctr_vals = []
    completion_vals = []
    share_rate_vals = []
    fav_rate_vals = []
    angle_buckets = {}

    for r in records:
        m = r.get('metrics', {}) or {}
        reads = m.get('reads')
        imps = m.get('impressions')
        clicks = m.get('clicks')
        comp = m.get('completion_rate')
        shares = m.get('shares')
        favs = m.get('favorites')

        if isinstance(reads, (int, float)) and reads >= 0:
            reads_vals.append(reads)
        if isinstance(imps, (int, float)) and imps > 0:
            c_val = clicks if isinstance(clicks, (int, float)) else reads
            if isinstance(c_val, (int, float)):
                ctr_vals.append(c_val / imps)
        if isinstance(comp, (int, float)):
            completion_vals.append(comp / 100.0 if comp > 1 else comp)
        if isinstance(reads, (int, float)) and reads > 0:
            if isinstance(shares, (int, float)):
                share_rate_vals.append(shares / reads)
            if isinstance(favs, (int, float)):
                fav_rate_vals.append(favs / reads)
            angle = (r.get('title_angle') or '').strip()
            if angle:
                angle_buckets.setdefault(angle, []).append(reads)

    stable_angles = {
        ang: round(statistics.median(vals))
        for ang, vals in angle_buckets.items()
        if len(vals) >= 2
    }

    return {
        'sample_count': len(records),
        'is_stable_baseline': len(records) >= 3,
        'median_reads': round(statistics.median(reads_vals)) if reads_vals else None,
        'median_ctr': statistics.median(ctr_vals) if ctr_vals else None,
        'median_completion_rate': statistics.median(completion_vals) if completion_vals else None,
        'median_share_rate': statistics.median(share_rate_vals) if share_rate_vals else None,
        'median_favorite_rate': statistics.median(fav_rate_vals) if fav_rate_vals else None,
        'angle_median_reads': stable_angles,
    }


def diagnose_record(record: dict, comparable_records: list = None) -> list:
    """仅基于实际填写的指标与同口径历史基线生成可测试的漏斗复盘假设（绝不估算缺失指标）。"""
    m = record.get('metrics', {})
    hints = []
    baseline = summarize_comparable_records(comparable_records or [])
    stable = baseline['is_stable_baseline']

    if comparable_records is not None:
        if stable:
            hints.append(
                f"基线口径：已对齐最近 {baseline['sample_count']} 篇同账号/同分发条件可比记录（中位阅读 {baseline['median_reads'] or '未知'}）。"
            )
        else:
            hints.append(
                f"样本提示：当前同口径可比历史仅 {baseline['sample_count']} 篇（< 3 篇），以下仅为【单篇样本假设】，暂不写入稳定偏好。"
            )

    impressions = m.get('impressions')
    clicks = m.get('clicks')
    reads = m.get('reads')
    shares = m.get('shares')
    favorites = m.get('favorites')
    comments = m.get('comments')
    negative = m.get('negative_feedback')
    completion = m.get('completion_rate')

    if impressions and impressions > 0:
        click_val = clicks if clicks is not None else reads
        if click_val is not None:
            ctr = click_val / impressions
            cmp_note = ''
            if stable and baseline['median_ctr'] is not None:
                cmp_note = f"，同口径中位数 {baseline['median_ctr']:.1%}"
            hints.append(
                f"同口径打开/点击率约 {ctr:.1%}（点击/阅读 {click_val} / 展示 {impressions}{cmp_note}）；"
                f"若低于账号常态，优先复查标题、摘要与封面一致性。"
            )

    if completion is not None:
        pct = completion * 100 if completion <= 1 else completion
        cmp_note = ''
        if stable and baseline['median_completion_rate'] is not None:
            cmp_note = f"（同口径中位数 {baseline['median_completion_rate'] * 100:.1f}%）"
        hints.append(f"完读率 {pct:.1f}%{cmp_note}；若偏低，优先检查前 3 段兑现速度与中段信息密度。")

    if reads and reads > 0:
        parts = []
        if shares is not None:
            sr = shares / reads
            sr_cmp = f"（中位 {baseline['median_share_rate']:.1%}）" if stable and baseline['median_share_rate'] is not None else ""
            parts.append(f"转发率 {sr:.1%}{sr_cmp}")
        if favorites is not None:
            fr = favorites / reads
            fr_cmp = f"（中位 {baseline['median_favorite_rate']:.1%}）" if stable and baseline['median_favorite_rate'] is not None else ""
            parts.append(f"收藏率 {fr:.1%}{fr_cmp}")
        if comments is not None:
            parts.append(f"评论 {comments} 条")
        if parts:
            hints.append(
                "读后行为：" + "，".join(parts) + "；读得多但转发/收藏弱时，下篇强化可复用的清单或对比。"
            )

    if negative is not None and negative > 0:
        hints.append(f"出现负反馈（{negative}）：优先排查题文一致性、广告比例与诱导式文案。")

    if not any(
        x is not None for x in (impressions, completion, reads, negative)
    ):
        hints.append("已记录可见数据（缺失项保持 null）。同账号累计多篇同口径记录后再归纳稳定偏好。")

    return hints


def append_performance_record(record: dict, perf_file: Path) -> None:
    """追加一条表现记录到 performance.jsonl。"""
    perf_file.parent.mkdir(parents=True, exist_ok=True)
    with open(perf_file, 'a', encoding='utf-8') as f:
        f.write(json.dumps(record, ensure_ascii=False) + '\n')


def upsert_performance_record(record: dict, perf_file: Path) -> str:
    """幂等写入表现记录：若已存在同 media_id 或同 (account, title, published_at) 记录则合并更新，否则追加。

    返回 'updated' 或 'inserted'。
    """
    existing = read_jsonl(perf_file)
    target_idx = None
    rec_media_id = record.get('media_id')
    rec_key = (record.get('account', ''), record.get('title', ''), record.get('published_at', ''))

    for idx in range(len(existing) - 1, -1, -1):
        old = existing[idx]
        if rec_media_id and old.get('media_id') == rec_media_id:
            target_idx = idx
            break
        old_key = (old.get('account', ''), old.get('title', ''), old.get('published_at', ''))
        if rec_key[1] and old_key == rec_key:
            target_idx = idx
            break

    if target_idx is None:
        append_performance_record(record, perf_file)
        return 'inserted'

    merged = dict(existing[target_idx])
    for field in (
        'account', 'article_type', 'content_pillar', 'audience',
        'title_angle', 'title_hook', 'media_id', 'distribution_context',
        'recommendation_observation', 'trend_context', 'notes',
    ):
        new_val = record.get(field)
        if new_val not in (None, '', 'unknown'):
            merged[field] = new_val
    old_metrics = dict(merged.get('metrics') or {})
    for m_key, m_val in (record.get('metrics') or {}).items():
        if m_val is not None:
            old_metrics[m_key] = m_val
        else:
            old_metrics.setdefault(m_key, None)
    merged['metrics'] = old_metrics
    merged['recorded_at'] = record['recorded_at']
    existing[target_idx] = merged
    record.update(merged)
    write_jsonl(existing, perf_file)
    return 'updated'


def main():
    parser = argparse.ArgumentParser(
        description='微信公众号发布表现录入与同口径复盘工具（读写 performance.jsonl）'
    )
    parser.add_argument('--title', help='文章标题（不填时可用 --latest 匹配最近发布记录）')
    parser.add_argument('--latest', action='store_true', help='自动匹配 history.jsonl 中最近发布的一篇')
    parser.add_argument('--append-only', action='store_true', help='强制追加新快照，不合并同篇已有记录')
    parser.add_argument('--config', help='配置文件路径（可选）')
    parser.add_argument('--history-file', help='发布历史文件路径（默认 ~/.local/share/wechat-writer/history.jsonl）')
    parser.add_argument('--performance-file', help='表现记录输出路径（覆盖配置）')
    parser.add_argument('--list', nargs='?', const=5, type=int, metavar='N',
                        help='查看最近 N 条表现记录（默认 5 条）')
    parser.add_argument('--summary', action='store_true',
                        help='输出同账号同口径近期表现弱证据摘要（供写前参考）')

    # 元信息字段
    parser.add_argument('--account', default='', help='公众号名称（可选）')
    parser.add_argument('--article-type', default='', help='文章类型（如 项目复盘/教程干货/技术科普）')
    parser.add_argument('--pillar', default='', help='内容栏目（content_pillar）')
    parser.add_argument('--audience', default='', help='本篇目标读者')
    parser.add_argument('--title-angle', default='', help='标题传播假设（明确收益/认知冲突/身份共鸣）')
    parser.add_argument('--title-hook', default='', help='标题具体主钩子')
    parser.add_argument('--published-at', default='', help='发布日期 YYYY-MM-DD')
    parser.add_argument('--distribution', default='常规发布', help='分发条件（常规发布/社群分发/投放等）')
    parser.add_argument('--rec-obs', default='unknown', help='推荐入口观察（如 看一看/搜一搜/unknown）')
    parser.add_argument('--trend-context', default='', help='热点/版本背景（可选）')
    parser.add_argument('--notes', default='', help='复盘备注')

    # 后台实际可见指标（缺失即保留 null）
    parser.add_argument('--impressions', type=int, default=None, help='展示量')
    parser.add_argument('--clicks', type=int, default=None, help='点击量')
    parser.add_argument('--reads', type=int, default=None, help='阅读量')
    parser.add_argument('--read-through-rate', type=float, default=None, help='打开率/到达率（0-1 或百分比数值）')
    parser.add_argument('--completion-rate', type=float, default=None, help='完读率（0-1 或百分比数值）')
    parser.add_argument('--avg-read-time', type=float, default=None, help='平均阅读时长（秒）')
    parser.add_argument('--shares', type=int, default=None, help='分享/转发数')
    parser.add_argument('--favorites', type=int, default=None, help='收藏/在看数')
    parser.add_argument('--likes', type=int, default=None, help='点赞数')
    parser.add_argument('--comments', type=int, default=None, help='留言/评论数')
    parser.add_argument('--new-followers', type=int, default=None, help='新增关注数')
    parser.add_argument('--negative-feedback', type=int, default=None, help='负反馈数（投诉/取关等）')

    args = parser.parse_args()
    config = load_config(args.config)
    perf_file = resolve_performance_file(config, args.performance_file)
    lookback = resolve_lookback_count(config)

    if args.list is not None:
        records = read_jsonl(perf_file)
        if not records:
            print(f"[INFO] 暂无表现记录：{perf_file}")
            return
        for rec in records[-args.list:]:
            m = rec.get('metrics', {})
            print(
                f"- [{rec.get('published_at', '?')}] 《{rec.get('title', '未命名')}》 "
                f"阅读={m.get('reads')} 转发={m.get('shares')} 收藏={m.get('favorites')} "
                f"涨粉={m.get('new_followers')} ({rec.get('title_angle') or '未标注角度'})"
            )
        return

    if args.summary:
        records = read_jsonl(perf_file)
        comparable = filter_comparable_records(
            records,
            account=args.account,
            distribution_context=args.distribution,
            content_pillar=args.pillar,
            article_type=args.article_type,
            lookback_count=lookback,
        )
        if not comparable:
            print(f"[INFO] 暂无匹配的同口径历史记录：{perf_file}")
            return
        summary = summarize_comparable_records(comparable)
        status = "可参考弱证据（≥3 篇）" if summary['is_stable_baseline'] else "样本过小（<3 篇，仅作观察）"
        print(f"[OK] 同口径历史表现摘要（样本：{summary['sample_count']} 篇，状态：{status}）")
        print(
            f"  中位阅读：{summary['median_reads']} | "
            f"中位转发率：{summary['median_share_rate']:.1%} " if summary['median_share_rate'] is not None
            else f"  中位阅读：{summary['median_reads']}"
        )
        if summary['median_favorite_rate'] is not None:
            print(f"  中位收藏率：{summary['median_favorite_rate']:.1%}")
        if summary['median_ctr'] is not None:
            print(f"  同口径中位点击率：{summary['median_ctr']:.1%}")
        if summary['angle_median_reads']:
            angles_str = '，'.join(f"{k}={v}" for k, v in summary['angle_median_reads'].items())
            print(f"  各标题假设中位阅读（≥2 篇）：{angles_str}")
        return

    history_file = Path(args.history_file).expanduser() if args.history_file else DEFAULT_HISTORY_FILE
    history_records = read_jsonl(history_file)
    matched = match_publish_history(history_records, title=args.title, use_latest=args.latest)

    final_title = args.title or matched.get('title', '')
    if not final_title:
        print("[ERROR] 请提供 --title，或在存在发布历史时使用 --latest", file=sys.stderr)
        sys.exit(1)

    metrics = {
        'impressions': args.impressions,
        'clicks': args.clicks,
        'reads': args.reads,
        'read_through_rate': args.read_through_rate,
        'completion_rate': args.completion_rate,
        'average_read_time': args.avg_read_time,
        'shares': args.shares,
        'favorites': args.favorites,
        'likes': args.likes,
        'comments': args.comments,
        'new_followers': args.new_followers,
        'negative_feedback': args.negative_feedback,
    }

    existing_records = read_jsonl(perf_file)
    record = build_performance_record(
        title=final_title,
        metrics=metrics,
        config=config,
        history_match=matched,
        account=args.account,
        article_type=args.article_type,
        content_pillar=args.pillar,
        audience=args.audience,
        title_angle=args.title_angle,
        title_hook=args.title_hook,
        published_at=args.published_at,
        distribution_context=args.distribution,
        recommendation_observation=args.rec_obs,
        trend_context=args.trend_context,
        notes=args.notes,
    )

    if args.append_only:
        append_performance_record(record, perf_file)
        action_label = "新增快照"
    else:
        mode = upsert_performance_record(record, perf_file)
        action_label = "合并更新已有记录" if mode == 'updated' else "新增记录"

    comparable = filter_comparable_records(
        existing_records,
        account=record.get('account', ''),
        distribution_context=record.get('distribution_context', '常规发布'),
        content_pillar=record.get('content_pillar', ''),
        article_type=record.get('article_type', ''),
        exclude_title=record['title'],
        lookback_count=lookback,
    )

    print(f"[OK] 已{action_label}：{perf_file}")
    print(f"  标题：《{record['title']}》（发布日期：{record['published_at']}）")
    for hint in diagnose_record(record, comparable_records=comparable):
        print(f"  - {hint}")


if __name__ == '__main__':
    main()
