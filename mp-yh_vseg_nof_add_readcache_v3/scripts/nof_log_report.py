#!/usr/bin/env python3
"""Create an offline HTML report from compact JSON, or directly from .log/.glog/.gz files."""
import argparse
from collections import Counter
from html import escape
import json
from pathlib import Path
import re


def table(labels, rows):
    return ('<div class="scroll"><table><thead><tr>' + ''.join('<th>'+escape(h)+'</th>' for h in labels) +
            '</tr></thead><tbody>' + ''.join('<tr>'+''.join('<td>'+escape(str(v))+'</td>' for v in row)+'</tr>'
                                             for row in rows) + '</tbody></table></div>')


def quantile(bins, percent):
    limit = percent * sum(bins.values())
    count = 0
    for bound, n in sorted(bins.items()):
        count += n
        if count * 100 >= limit:
            return '≤ ' + format(bound, ',')
    return '—'


def write_report(paths, output):
    if __package__:
        from .nof_log_summary import scan
    else:
        from nof_log_summary import scan
    metrics, target, examples = {}, [], {}
    events, diag = Counter(), Counter()
    histograms = {}
    files, notes, snapshots = [], [], []
    qos = []
    size = 0
    for path in sorted(map(Path, paths)):
        info = json.loads(path.read_text(encoding='utf-8')) if path.name.endswith('.diagnostics.json') else scan(path)
        source = info.get('pod', path.parent.name) + '/' + Path(info.get('source', path.name)).name
        scope = re.search(r'\.kvtest_([^./]+(?:\.\d+)?[A-Za-z]*)\.log', source)
        window = scope[1] if scope else '其他来源'
        size += info.get('bytes', 0)
        files.append((source, info.get('lines', 0), info.get('bytes', 0), info.get('error_lines', 0)))
        notes.extend((source, text) for text in info.get('warnings', []) + info.get('errors', []))
        snapshots.extend((source, text) for text in info.get('snapshots', {}).values())
        q = info.get('qos_delta', {})
        if q:
            completed = q.get('completion_latency_samples', 0)
            submitted = q.get('first_submit_count', 0)
            qos.append((source, q['intervals'], completed,
                        f"{q['completion_latency_us']/completed:.2f}" if completed and 'completion_latency_us' in q else '—',
                        f"{q['first_submit_wait_us']/submitted:.2f}" if submitted and 'first_submit_wait_us' in q else '—',
                        q.get('submit_eagain', '—'), q.get('submit_enomem', '—')))
        events.update(info.get('events', {}))
        diag.update(info.get('diagnostics', {}))
        for event, stages in info.get('metrics', {}).items():
            for field, (n, total, peak) in stages.items():
                stat = metrics.setdefault((window, event, field), [0, 0, peak])
                stat[0] += n
                stat[1] += total
                stat[2] = max(stat[2], peak)
        for event, stages in info.get('histograms', {}).items():
            for field, bins in stages.items():
                merged = histograms.setdefault((window, event, field), Counter())
                merged.update({int(bound): n for bound, n in bins.items()})
        for event, (value, sample) in info.get('examples', {}).items():
            key = window, event
            if key not in examples or value > examples[key][0]:
                examples[key] = (value, source, sample)
        for name, v in info.get('target_stages', {}).items():
            n = v['count']
            target.append((source, name, v['intervals'], n, f"{v['total_us']/n:.3f}" if n else '—'))
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    for name in ('get_breakdown', 'nof_slow_task', 'nof_qos_state', 'URMA_SLOW_IO', 'URMA_DIAG'):
        events.setdefault(name, 0)
    body = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>NoF 实验日志</title><style>body{max-width:1180px;margin:32px auto;padding:0 20px;font:16px/1.5 system-ui;color:#203440}'
            'h1{border-bottom:3px solid #287468}h2{margin-top:1.6em}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:5px 9px;'
            'border-bottom:1px solid #dee6e8}th{background:#edf3f4}.scroll{overflow:auto}td{overflow-wrap:anywhere}details{margin:.6em 0}'
            'summary{cursor:pointer;color:#165e58}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f1f5f6;padding:10px}</style><h1>NoF 实验日志</h1>',
            f'<p>{len(files)} 份来源，共扫描 {size:,} 字节（解压后）。</p>',
            '<h2>采样覆盖</h2>', table(['日志事件', '记录数'], sorted(events.items())),
            '<p>Mooncake GET、NoF task 和 SPDK child 各自按记录统计。慢请求阈值及采样率决定哪些请求可见。'
            'QoS 的 window_max 是每个上报周期的最大值。总耗时和最慢子请求的 P95/P99 显示直方图桶上界。</p>']
    windows = sorted(output.parent.glob("target_windows/*/compare.html"))
    if windows:
        body.append("<h2>各数据大小的 SSD 分布与缓存耗时</h2><ul>")
        for window in windows:
            relative = window.relative_to(output.parent).as_posix()
            body.append('<li><a href="' + escape(relative, quote=True) + '">' +
                        escape(window.parent.name) + '</a></li>')
        body.append("</ul>")
    groups = sorted({(window, event) for window, event, field in metrics})
    for window, event in groups:
        rows = []
        for (w, e, key), (n, total, peak) in sorted(metrics.items()):
            if (w, e) == (window, event) and n:
                bins = histograms.get((w, e, key), {})
                rows.append((key, n, f'{total/n:.2f}', quantile(bins, 95), quantile(bins, 99), f'{peak:.2f}'))
        body.append('<details'+(' open' if event in ('get_breakdown', 'nof_slow_task') or event.startswith('URMA_SLOW_IO') else '')+
                    '><summary>'+escape(window+' · '+event)+'</summary>'+table(['字段', '样本', '平均 µs', 'P95 桶 µs', 'P99 桶 µs', '最大 µs'], rows)+'</details>')
    if qos:
        body += ['<h2>NoF worker QoS</h2><p>同一 worker/lane 相邻上报的累计计数作差，按完成数或首次提交数加权。</p>',
                 table(['来源', '区间', '完成样本', '提交至完成 µs', '首次提交等待 µs', 'EAGAIN', 'ENOMEM'], qos)]
    body += ['<h2>Target 阶段</h2><p>W9 从 target 执行请求计到完成。相邻累计快照作差，重置处跳过；至少两个有效快照才能计算均值。</p>',
             table(['来源', '阶段', '可比区间', '完成次数', '平均 µs'], target),
             '<h2>URMA 诊断</h2>', table(['角色 / 阶段 / 状态', '条数'], diag.most_common()),
             '<details><summary>缓存与 Flush 累计快照、stage buffer 状态</summary>'+table(['来源', '最新记录'], snapshots)+'</details>',
             '<details><summary>各阶段代表记录（保留关联 ID）</summary>']
    for (window, event), (_, source, line) in sorted(examples.items()):
        body.append('<p>'+escape(window+' · '+event+' · '+source)+'</p><pre>'+escape(line)+'</pre>')
    body += ['</details><h2>采集状态与错误摘录</h2>',
             table(['来源','说明'], notes) if notes else '<p>已扫描来源中无错误摘录。</p>',
             '<details><summary>来源明细</summary>', table(['文件', '行数', '字节数', '错误或警告行'], files), '</details></html>']
    output.write_text('\n'.join(body), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sources', type=Path, nargs='+')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    paths = set()
    for source in args.sources:
        if source.is_dir():
            # A compact scenario already contains all collected summaries.
            # Archived scenarios contain the raw stdout/glog/target files.
            compact = list(source.rglob('*.diagnostics.json'))
            if compact:
                paths.update(compact)
            else:
                for pattern in ('*.log.glog', '*.kvtest_*.log', 'nvmf_tgt.log'):
                    for suffix in ('', '.gz'):
                        paths.update(source.rglob(pattern + suffix))
        else:
            paths.add(source)
    paths = {p for p in paths if p.suffix != '.gz' or p.with_suffix('') not in paths}
    if not paths or args.output.resolve() in {p.resolve() for p in paths}:
        parser.error('choose input logs and a separate HTML output file')
    write_report(paths, args.output)
