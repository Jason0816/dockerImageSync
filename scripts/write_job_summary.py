#!/usr/bin/env python3
"""把主区域推送与各分发区域的结果汇总成 Job Summary。

输入（环境变量）：
    ARCH            目标架构
    DIST_DIR        分发结果 JSON 所在目录（默认 /tmp）
    PUSH_RESULT     主区域结果 JSON 路径（默认 /tmp/push-result.json）
    IMAGES_FILE     默认 images.yaml
    SOURCE_IMAGE    源镜像地址（可选，仅用于展示）
    TOTAL_SECS      整个 job 的同步总耗时（秒，可选）
    WRITE_SUMMARY   为 false 时不写 summary（默认写）

结果 JSON 结构（主区域）：
    {ok, secs, label, address, arch}
结果 JSON 结构（分发）：
    {ok, secs, target_label, address, error, skipped}
"""

import glob
import json
import os
import sys


# 分发区域的展示顺序（与链路方向一致：先北京四，再华东二）
DIST_ORDER = ['cn-north-4', 'cn-east-4']


def fmt_secs(value):
    try:
        s = float(value)
    except (TypeError, ValueError):
        return '-'
    if s < 1:
        return '<1s'
    if s < 60:
        return '%ds' % round(s)
    m, sec = divmod(int(round(s)), 60)
    if m < 60:
        return '%dm%02ds' % (m, sec)
    h, m = divmod(m, 60)
    return '%dh%02dm' % (h, m)


def load_json(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return None


def read_images(path):
    rows = []
    try:
        with open(path, encoding='utf-8') as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith('#'):
                    continue
                if ': ' in line:
                    src, dst = line.split(': ', 1)
                    rows.append((src.strip(), dst.strip()))
    except Exception:
        pass
    return rows


def main():
    arch = (os.environ.get('ARCH') or '').strip()
    dist_dir = (os.environ.get('DIST_DIR') or '/tmp').strip()
    push_path = (os.environ.get('PUSH_RESULT') or '/tmp/push-result.json').strip()
    images_file = os.environ.get('IMAGES_FILE') or 'images.yaml'
    source_image = (os.environ.get('SOURCE_IMAGE') or '').strip()
    total_secs = (os.environ.get('TOTAL_SECS') or '').strip()

    push = load_json(push_path) or {}
    dist_files = sorted(glob.glob(os.path.join(dist_dir, 'dist-result-*.json')))
    dists = [d for d in (load_json(p) for p in dist_files) if d]

    # glob 是字典序，这里按链路顺序重排（北京四在前，华东二在后）
    def order_key(item):
        region = item.get('target_region') or ''
        return DIST_ORDER.index(region) if region in DIST_ORDER else 99

    dists.sort(key=order_key)

    rows = []

    # 主区域
    if push:
        rows.append({
            'label': push.get('label') or '主区域',
            'kind': '主区域',
            'ok': bool(push.get('ok')),
            'secs': push.get('secs'),
            'address': push.get('address') or '',
            'error': push.get('error') or '',
        })
    elif source_image:
        rows.append({'label': '主区域', 'kind': '主区域', 'ok': False,
                     'secs': None, 'address': '', 'error': '未记录结果'})

    # 分发区域
    for d in dists:
        if d.get('skipped'):
            status_note = d.get('error') or '已跳过'
            ok = None
        else:
            status_note = d.get('error') or ''
            ok = bool(d.get('ok'))
        rows.append({
            'label': d.get('target_label') or d.get('target_region') or '未知区域',
            'kind': '分发',
            'ok': ok,
            'secs': d.get('secs'),
            'address': d.get('address') or '',
            'error': status_note,
        })

    lines = []
    lines.append('## 镜像同步结果')
    lines.append('')

    if source_image:
        lines.append('**源镜像**：`%s`' % source_image)
    if arch:
        lines.append('')
        lines.append('**目标架构**：%s' % ('amd64 + arm64' if arch == 'all' else arch))
    if total_secs:
        lines.append('')
        lines.append('**同步总耗时**：%s' % fmt_secs(total_secs))
    lines.append('')

    if rows:
        lines.append('| 区域 | 类型 | 状态 | 耗时 | 镜像地址 |')
        lines.append('|---|---|---|---|---|')
        for r in rows:
            if r['ok'] is None:
                status = '⏭️ %s' % (r['error'] or '跳过')
            elif r['ok']:
                status = '✅ 成功'
            else:
                status = '❌ 失败'
            addr = ('`%s`' % r['address']) if r['address'] else '-'
            err = ''
            if r['ok'] is False and r['error']:
                err = '<br><sub>%s</sub>' % r['error'][:120].replace('|', '\\|')
            lines.append('| %s | %s | %s | %s | %s%s |' % (
                r['label'], r['kind'], status, fmt_secs(r['secs']), addr, err))
        lines.append('')

    added = [r for r in rows if r['ok']]
    failed = [r for r in rows if r['ok'] is False]
    if failed:
        lines.append('> ⚠️ 有 %d 个区域未成功：%s'
                     % (len(failed), '、'.join(r['label'] for r in failed)))
    elif added:
        lines.append('> 全部 %d 个区域同步完成。' % len(added))
    lines.append('')

    pairs = read_images(images_file)
    if pairs:
        lines.append('### 同步规则')
        lines.append('')
        lines.append('```yaml')
        for src, dst in pairs:
            lines.append('%s: %s' % (src, dst))
        lines.append('```')
        lines.append('')

    # 结构化结果：便于人工核对，也方便以后用工具解析（GitHub API 读不到 summary，
    # 真正的机器可读链路是 scripts/report_results.py 直接回传 Worker）
    if rows:
        lines.append('### 结构化结果')
        lines.append('')
        lines.append('<details><summary>展开 JSON</summary>')
        lines.append('')
        lines.append('```json')
        payload = {
            'arch': arch or None,
            'source': source_image or None,
            'total_secs': int(total_secs) if str(total_secs).isdigit() else None,
            'regions': [
                {
                    'label': r['label'],
                    'kind': r['kind'],
                    'ok': r['ok'],
                    'secs': r['secs'],
                    'address': r['address'],
                }
                for r in rows
            ],
        }
        lines.append(json.dumps(payload, ensure_ascii=False, indent=2))
        lines.append('```')
        lines.append('')
        lines.append('</details>')
        lines.append('')

    text = '\n'.join(lines)
    print(text)

    if os.environ.get('WRITE_SUMMARY', 'true') != 'false':
        path = os.environ.get('GITHUB_STEP_SUMMARY')
        if path:
            try:
                with open(path, 'a', encoding='utf-8') as fh:
                    fh.write(text + '\n')
            except Exception as exc:  # noqa: BLE001
                print('写 summary 失败：%s' % exc, file=sys.stderr)

    return 0


if __name__ == '__main__':
    sys.exit(main())
