#!/usr/bin/env python3
"""Render an mp-yh compare.json as standalone HTML, including archived windows."""
import argparse
from html import escape
import json
from pathlib import Path


STAGES = {
    "read_hit": "命中读 · wrapper 到完成",
    "read_join": "合并读 · 含等待 leader",
    "read_outside_base": "下发读 · wrapper 内、base 之外",
    "write_outside_base": "严格写 · wrapper 内、base 之外",
    "early_ack": "W2 前台 · 提前确认",
    "base_read": "base 读 · 提交到回调",
    "base_write": "base 严格写 · 提交到回调",
    "background_write": "W2 后台写 · 提交到回调",
    "base_flush": "base Flush · 提交到回调",
    "lock_wait": "获取缓存锁", "lock_hold": "持有缓存锁", "lookup": "查找条目",
    "mutation_scan": "扫描在途修改", "invalidate": "失效处理", "allocate": "分配条目",
    "evict": "淘汰", "free": "释放", "fill_copy": "读回填拷贝", "hit_copy": "命中拷贝",
    "warm_copy": "写预热拷贝",
}


def us(value):
    return "—" if value is None else f"{value:,.3f}"


def count(value):
    return "—" if value is None else f"{value:,}"


def bucket_label(index):
    bound = (1024 << min(index, 14)) / 1000
    relation = '>' if index == 15 else '≤'
    return f"{relation} {bound:,.3f}"


def histogram_cells(stage):
    bins, n = stage.get("histogram", []), stage["samples"]
    if not n or len(bins) != 16 or sum(bins) != n:
        return '<td>—</td>' * 3 + '<td>无样本或桶与样本数不一致</td>'
    quantiles = []
    for pct in (50, 95, 99):
        cumulative = 0
        for i, value in enumerate(bins):
            cumulative += value
            if cumulative * 100 >= pct * n:
                quantiles.append(f'<td>{bucket_label(i)}</td>')
                break
    bars = []
    for i, value in enumerate(bins):
        if value:
            bars.append(f'<div class="bin"><span>{bucket_label(i)} µs</span>'
                        f'<meter min="0" max="{n}" value="{value}"></meter>'
                        f'<span>{value:,} · {value/n:.1%}</span></div>')
    return ''.join(quantiles) + '<td><details><summary>查看分布</summary>' + ''.join(bars) + '</details></td>'


def table(headings, rows):
    return ('<div class="scroll"><table><thead><tr>' +
            ''.join(f'<th>{h}</th>' for h in headings) +
            '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div>')


def row(*cells):
    return '<tr>' + ''.join(f'<td>{v}</td>' for v in cells) + '</tr>'


def render_report(report):
    ok = report.get("valid", False)
    targets, caches = report.get("targets", {}), report.get("caches", {})
    parts = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
             '<meta name="viewport" content="width=device-width,initial-scale=1">'
             '<title>ReadCache · Target 窗口</title><style>'
             'body{font:16px/1.55 system-ui,sans-serif;color:#183041;background:#f3f6f7;'
             'max-width:1180px;margin:auto;padding:24px} h1,h2,h3{line-height:1.2}'
             'h1{margin-bottom:.25em} h2{overflow-wrap:anywhere} h3{margin-top:1.6em}'
             'section,header{background:white;border:1px solid #d8e1e5;padding:20px;margin:14px 0;'
             'border-radius:8px} header{border-top:4px solid #19786d} p{color:#425969}'
             '.bad{color:#8d2922;font-weight:bold}.ok{color:#146654}.scroll{overflow:auto}'
             'table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}'
             'th,td{padding:.5em .65em;text-align:right;border-bottom:1px solid #dce4e7;white-space:nowrap}'
             'th{font-size:.85em;background:#eff4f4}th:first-child,td:first-child{text-align:left}'
             'summary{cursor:pointer;color:#126c65}.bin{display:flex;gap:8px;align-items:center;justify-content:end}'
             'meter{width:80px}small{color:#526878} code{font-size:.85em}</style>'
             '<header><h1>ReadCache · Target 窗口</h1>',
             '<strong class="ok">窗口校验通过</strong>' if ok else
             '<strong class="bad">窗口校验失败 · 以下为部分数据</strong>']
    if report.get("window"):
        parts.append('<p>' + ' → '.join(escape(t or '未知') for t in report["window"]) + '</p>')
    parts.extend('<p class="bad">' + escape(str(e)) + '</p>' for e in report.get("errors", []))
    parts.append('</header>')
    disks = report.get("ssd_distribution")
    if disks is None:
        if __package__:
            from .readcache_experiment import physical_disks
        else:
            from readcache_experiment import physical_disks
        disks = physical_disks(report)
    if disks:
        measured = [d for d in disks if d.get("write_bytes") is not None]
        active = sum(d["write_bytes"] > 0 for d in measured)
        total = sum(d["write_bytes"] for d in measured)
        parts.extend(["<section><h2>SSD 写入分布</h2>",
                      f"<p>窗口有写入 {active}/{len(measured)} 块，合计 {total / 2**30:,.2f} GiB。"
                      "成员数和首条带数分别取自窗口起止时的 ACTIVE 卷布局。</p>"])
        for phase, warnings in report.get("layout_warnings", {}).items():
            parts.extend("<p>" + escape(phase + " · " + w) + "</p>" for w in warnings)
        rows = []
        for d in sorted(disks, key=lambda r: -(r.get("write_bytes") or 0)):
            w = d.get("write_bytes")
            share = ("—" if w is None or not total else
                     f'<meter min="0" max="{total}" value="{w}"></meter> {w / total:.1%}')
            rows.append(row(escape(d["target"]), escape(d["bdev"]),
                            ", ".join(map(str, d["nsids"])) or "—",
                            count(d.get("before_members")) + " → " + count(d.get("after_members")),
                            count(d.get("before_first")) + " → " + count(d.get("after_first")),
                            count(d["read_bytes"]), count(w), share, count(d["hits"]), count(d["coalesced"])))
        parts.extend([table(["Target", "底层 SSD", "NSID", "入选卷数", "首条带数",
                             "读字节", "写字节", "写占比", "缓存命中", "合并读"], rows), "</section>"])
    if caches:
        rows = []
        for name, c in caches.items():
            d = c['delta']
            avoid = c.get('accounted_read_avoidance')
            rows.append(row(escape(name), count(d.get('read_requests')), count(d.get('hits')),
                            count(d.get('coalesced')), count(d.get('miss_leaders')), count(d.get('bypasses')),
                            '—' if avoid is None else f'{avoid:.4%}'))
        parts.extend(['<section><h2>缓存读结果</h2>',
                      table(['Target / Cache', '读请求', '命中', '合并', '首个未命中', '旁路', '避免下发的读字节占比'], rows),
                      '</section>'])
    for label, target in targets.items():
        parts.extend(['<section><h2>', escape(label), '</h2><h3>设备延迟</h3>',
                      '<p>每行独立计算窗口均值，单位 µs。成员盘的读写包含主机提交、排队和完成轮询。'
                      'NVMe Flush 只统计实际发出且成功完成的命令，计至主机收到完成。'
                      'SSD 内部 NAND 编程耗时无法从这些计数取得。</p>'])
        rows = []
        devices = target.get('bdev_iostat_delta', {})
        flushes = target.get('nvme_flush', {})
        for name in sorted(set(devices) | set(flushes)):
            d = devices.get(name, {})
            means = target.get('bdev_latency_us', {}).get(name, {})
            f = flushes.get(name, {})
            product = target.get('bdev_products', {}).get(name)
            if not product:
                product = ('缓存直接下层' if name in target.get('cache_bases', {}).values() else '类型未采集')
            policy = ('开启' if f.get('enable_flush') else '关闭') if f else '—'
            wc = ('有' if f.get('write_cache') else '无') if f else '—'
            rows.append(row(escape(name), escape(product), count(d.get('num_read_ops')), us(means.get('read')),
                            count(d.get('num_write_ops')), us(means.get('write')), count(f.get('completions')),
                            us(f.get('average_us')), f'{policy} / {wc}'))
        parts.append(table(['bdev', '设备层', '读次数', '平均读 µs', '写次数', '平均写 µs',
                            'NVMe Flush 次数', '平均 Flush µs', 'Flush 开关 / 写缓存'], rows))
        if target.get('bdev_iostat_tick_rate') is None:
            parts.append('<p>iostat 时钟频率未采集。可使用原始 before.json 和 after.json 重新比较。</p>')
        for name, profile in target.get('profiling', {}).items():
            parts.append('<h3>' + escape(name) + ' · 缓存与后端阶段</h3>')
            stages = profile.get('stages', {})
            if not stages:
                parts.append('<p>此窗口没有缓存阶段采样。</p>')
                continue
            parts.append(f'<p>采样概率约 1/{profile["sample_interval"]}。单位 µs。P50、P95、P99 显示'
                         '所在直方图桶的上界，末桶显示下界。缓存内部步骤可能嵌套。'
                         '下发读和严格写从同一请求总时间中扣除 base 提交到回调的时间；余下部分包含门控、缓冲区和重试等待。</p>')
            if "base_read" not in stages:
                parts.append('<p>旧版 target 仅记录缓存内部步骤，本窗口缺少命中整段与 base 回调计时。</p>')
            rows = []
            ordered = [key for key in STAGES if key in stages] + sorted(stages.keys() - STAGES.keys())
            for key in ordered:
                v = stages[key]
                avg_ns = v.get('average_ns')
                rows.append('<tr><td>' + escape(STAGES.get(key, key)) + '<br><small>' + escape(key) +
                            '</small></td><td>' + count(v['samples']) + '</td><td>' + us(avg_ns / 1000 if avg_ns is not None else None) + '</td>' + histogram_cells(v) + '</tr>')
            parts.append(table(['阶段', '窗口样本', '平均 µs', 'P50 桶 µs', 'P95 桶 µs', 'P99 桶 µs', '直方图'], rows))
        parts.append('</section>')
    return '\n'.join(parts) + '</html>\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('compare_json', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    output = args.output or args.compare_json.with_suffix('.html')
    if output.resolve() == args.compare_json.resolve():
        parser.error('HTML output must differ from input')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_report(json.loads(args.compare_json.read_text())), encoding='utf-8')
    print(output)
