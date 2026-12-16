#!/usr/bin/env python3
"""把本次同步各区域的真实结果回传给 Worker，写入 D1。

背景：Job Summary 的内容 GitHub API 读不到（check-run 的 output.summary 为空），
所以由 workflow 主动 POST，比 Worker 反查更可靠、也更省 API 调用。

读取（由前面的步骤产生）：
    PUSH_RESULT      主区域结果 JSON（默认 /tmp/push-result.json）
    DIST_DIR         分发结果 JSON 目录（默认 /tmp，匹配 dist-result-*.json）

发送：
    POST {WORKER_URL}/api/report
    Header: X-Report-Token: $REPORT_TOKEN
    Body: {"runId": 123, "regions": [{"id": "...", "ok": true, "secs": 303}]}

未配置 WORKER_URL / REPORT_TOKEN 时只打印提示并退出 0，不影响同步结果。
"""

import glob
import json
import os
import sys
import urllib.error
import urllib.request

# 主区域固定香港；结果文件里已带 id 时以文件为准
PRIMARY_REGION = 'ap-southeast-1'


def load_json(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return None


def main():
    run_id = (os.environ.get('GITHUB_RUN_ID') or '').strip()
    worker_url = (os.environ.get('WORKER_URL') or '').strip().rstrip('/')
    token = (os.environ.get('REPORT_TOKEN') or '').strip()
    push_path = os.environ.get('PUSH_RESULT') or '/tmp/push-result.json'
    dist_dir = os.environ.get('DIST_DIR') or '/tmp'

    if not run_id:
        print('缺少 GITHUB_RUN_ID，跳过回报')
        return 0
    if not worker_url:
        print('未配置 WORKER_URL，无法回报')
        return 2
    if not token:
        # 该接口要求必须配置令牌，缺了就是配置错误，明确报出来而不是静默跳过
        print('未配置 REPORT_TOKEN，无法回报（该接口要求必须携带令牌）')
        return 2

    regions = []

    # 主区域
    push = load_json(push_path)
    if push:
        regions.append({
            'id': PRIMARY_REGION,
            'ok': bool(push.get('ok')),
            'secs': push.get('secs'),
        })

    # 分发区域
    for path in sorted(glob.glob(os.path.join(dist_dir, 'dist-result-*.json'))):
        d = load_json(path)
        if not d or not d.get('target_region'):
            continue
        regions.append({
            'id': d['target_region'],
            'ok': bool(d.get('ok')) and not d.get('skipped'),
            'secs': d.get('secs'),
        })

    if not regions:
        print('没有可回报的区域结果，跳过')
        return 0

    payload = json.dumps({'runId': int(run_id), 'regions': regions},
                         ensure_ascii=False).encode('utf-8')
    # Cloudflare 会拦截 Python 默认 UA（返回 1010），必须带上常规 UA
    headers = {
        'Content-Type': 'application/json',
        'User-Agent': 'image-sync-workflow/1.0 (+github-actions)',
        'X-Report-Token': token,
    }
    req = urllib.request.Request(
        worker_url + '/api/report',
        data=payload,
        headers=headers,
        method='POST',
    )

    print('回报 %d 个区域结果到 %s' % (len(regions), worker_url))
    for r in regions:
        print('  %-16s %s  %ss' % (r['id'], 'OK  ' if r['ok'] else 'FAIL', r['secs']))

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode('utf-8', 'replace')
            print('回报成功: HTTP %s %s' % (resp.status, body[:200]))
        return 0
    except urllib.error.HTTPError as exc:
        print('回报失败: HTTP %s %s' % (exc.code, exc.read()[:200]))
        return 1
    except Exception as exc:  # noqa: BLE001
        print('回报异常: %s' % str(exc)[:200])
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
