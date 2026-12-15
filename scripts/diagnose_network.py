#!/usr/bin/env python3
"""网络链路诊断：分别测量「源站下载」与「SWR 上传」两段速度。

用于判断同步慢是卡在哪一段：
  ① source registry → GitHub runner  (下载)
  ② GitHub runner → 华为云 SWR        (跨境上传)

只做测速，不写入真实镜像；上传测试结束后会取消 upload session。

用法（由工作流调用）：
  SOURCE=quay.io/ascend/vllm-ascend:v0.34.0rc1 \
  SWR_REGISTRY=swr.cn-east-4.myhuaweicloud.com \
  SWR_ORG=ascend-sync \
  SWR_USERNAME=... SWR_PASSWORD=... \
  SOURCE_QUAY_USER=... SOURCE_QUAY_PASS=... \
  python3 scripts/diagnose_network.py
"""

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SAMPLE_BYTES = 200 * 1024 * 1024   # 每段采样 200MB
MAX_SECONDS = 45                   # 单段最长测 45 秒
ACCEPT = ', '.join([
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.v2+json',
])


def http(url, headers=None, data=None, method=None, timeout=90):
    req = urllib.request.Request(url, headers=headers or {}, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)
    except Exception as e:
        return 0, str(e).encode(), {}


def basic(user, pwd):
    return 'Basic ' + base64.b64encode(f'{user}:{pwd}'.encode()).decode()


def env(name, default=''):
    return (os.environ.get(name) or default).strip()


def parse_image(image):
    """host/repo:tag -> (host, repo, tag)"""
    s = image.split('@')[0]
    slash = s.rfind('/')
    colon = s.rfind(':')
    tag = 'latest'
    if colon > slash:
        tag = s[colon + 1:]
        s = s[:colon]
    parts = [p for p in s.split('/') if p]
    if len(parts) >= 2 and ('.' in parts[0] or ':' in parts[0]):
        return parts[0], '/'.join(parts[1:]), tag
    # 无 registry：按 Docker Hub 处理
    if len(parts) == 1:
        return 'docker.io', 'library/' + parts[0], tag
    return 'docker.io', '/'.join(parts), tag


def source_credentials(host):
    h = host.lower()
    if 'quay.io' in h:
        u, p = env('SOURCE_QUAY_USER'), env('SOURCE_QUAY_PASS')
    elif 'ghcr.io' in h:
        u, p = env('SOURCE_GHCR_USER'), env('SOURCE_GHCR_PASS')
    elif 'docker.io' in h or 'docker.com' in h:
        u, p = env('SOURCE_DOCKERHUB_USER'), env('SOURCE_DOCKERHUB_PASS')
    else:
        u, p = '', ''
    return (u, p) if u and p else ('', '')


def registry_token(host, repo, user='', pwd='', actions='pull'):
    """按 /v2/ 的鉴权挑战获取 token"""
    _, _, h = http(f'https://{host}/v2/')
    www = next((v for k, v in h.items() if k.lower() == 'www-authenticate'), '')
    realm = (re.search(r'realm="([^"]+)"', www) or [None, None])[1]
    service = (re.search(r'service="([^"]+)"', www) or [None, None])[1]
    if not realm:
        return ''
    url = f'{realm}?scope=repository:{repo}:{actions}'
    if service:
        url += f'&service={service}'
    hdrs = {'Authorization': basic(user, pwd)} if user else {}
    s, b, _ = http(url, headers=hdrs)
    if s != 200:
        return ''
    try:
        d = json.loads(b)
    except Exception:
        return ''
    return d.get('token') or d.get('access_token') or ''


def pick_largest_layer(host, repo, tag, token):
    hdrs = {'Accept': ACCEPT}
    if token:
        hdrs['Authorization'] = 'Bearer ' + token
    s, b, _ = http(f'https://{host}/v2/{repo}/manifests/{tag}', hdrs)
    if s != 200:
        return None, f'manifest HTTP {s}'
    try:
        m = json.loads(b)
    except Exception:
        return None, 'manifest 非 JSON'

    if 'manifests' in m:
        pick = None
        for x in m['manifests']:
            p = x.get('platform', {})
            if p.get('architecture') == 'arm64' and (p.get('os') or 'linux') == 'linux':
                pick = x
                break
        if not pick:
            pick = m['manifests'][0]
        s2, b2, _ = http(f'https://{host}/v2/{repo}/manifests/{pick["digest"]}', hdrs)
        if s2 != 200:
            return None, f'child manifest HTTP {s2}'
        m = json.loads(b2)

    layers = m.get('layers') or []
    if not layers:
        return None, '无 layers'
    return max(layers, key=lambda l: l.get('size', 0)), 'ok'


def measure_download(host, repo, layer, token):
    """① 源站下载测速"""
    digest = layer['digest']
    size = layer.get('size', 0)
    hdrs = {'Range': f'bytes=0-{SAMPLE_BYTES - 1}'}
    if token:
        hdrs['Authorization'] = 'Bearer ' + token

    t0 = time.time()
    got = 0
    try:
        req = urllib.request.Request(f'https://{host}/v2/{repo}/blobs/{digest}', headers=hdrs)
        with urllib.request.urlopen(req, timeout=90) as r:
            while True:
                buf = r.read(512 * 1024)
                if not buf:
                    break
                got += len(buf)
                if time.time() - t0 > MAX_SECONDS or got >= SAMPLE_BYTES:
                    break
    except Exception as e:
        return {'ok': False, 'error': str(e)[:120], 'tested': got, 'seconds': time.time() - t0}

    dt = time.time() - t0
    return {
        'ok': got > 0,
        'bytes': got,
        'seconds': round(dt, 2),
        'mbps': round(got / 1e6 / dt, 2) if dt else 0,
        'layer_size': size,
        'estimated_full': round(size / 1e6 / (got / 1e6 / dt), 1) if dt and got else None,
    }


def measure_upload(swr_host, org, user, pwd, token):
    """② 向 SWR 上传测速（用独立仓库，测完取消）"""
    diag_repo = f'{org}/network-diagnose'
    # 若仓库不存在，push 会自动创建；失败则尝试已有仓库
    upload_url = f'https://{swr_host}/v2/{diag_repo}/blobs/uploads/'
    hdrs = {'Authorization': 'Bearer ' + token, 'Content-Length': '0'}
    s, b, hdrs_resp = http(upload_url, headers=hdrs, data=b'', method='POST')
    if s not in (201, 202):
        return {'ok': False, 'error': f'开始上传失败 HTTP {s}'}

    location = ''
    for k, v in hdrs_resp.items():
        if k.lower() == 'location':
            location = v
            break
    if not location:
        return {'ok': False, 'error': '没有返回 Location'}
    if location.startswith('/'):
        location = f'https://{swr_host}{location}'

    chunk = os.urandom(1024 * 1024)
    t0 = time.time()
    sent = 0
    cur = location
    try:
        while time.time() - t0 < MAX_SECONDS and sent < SAMPLE_BYTES:
            s2, b2, h2 = http(
                cur,
                headers={'Authorization': 'Bearer ' + token,
                         'Content-Type': 'application/octet-stream'},
                data=chunk, method='PATCH', timeout=90)
            if s2 not in (202, 204):
                break
            sent += len(chunk)
            for k, v in h2.items():
                if k.lower() == 'location':
                    nxt = v
                    cur = f'https://{swr_host}{nxt}' if nxt.startswith('/') else nxt
                    break
    except Exception as e:
        return {'ok': False, 'error': str(e)[:120], 'bytes': sent}

    dt = time.time() - t0

    # 取消上传，避免残留
    try:
        http(cur, headers={'Authorization': 'Bearer ' + token}, method='DELETE', timeout=30)
    except Exception:
        pass

    return {
        'ok': sent > 0,
        'bytes': sent,
        'seconds': round(dt, 2),
        'mbps': round(sent / 1e6 / dt, 3) if dt else 0,
    }


def _upload_worker(swr_host, org, token, idx, per_mb, out):
    """单个并发通道：独立仓库 + 独立 upload session，测完取消"""
    import threading  # noqa: F401  (仅为可读性)
    repo = f'{org}/network-diagnose-{idx}'
    url = f'https://{swr_host}/v2/{repo}/blobs/uploads/'
    s, b, h = http(url, headers={'Authorization': 'Bearer ' + token,
                                 'Content-Length': '0'}, data=b'', method='POST')
    if s not in (201, 202):
        out.append({'ok': False, 'error': f'HTTP {s}', 'bytes': 0, 'seconds': 0})
        return

    loc = ''
    for k, v in h.items():
        if k.lower() == 'location':
            loc = v
            break
    if not loc:
        out.append({'ok': False, 'error': 'no location', 'bytes': 0, 'seconds': 0})
        return
    if loc.startswith('/'):
        loc = f'https://{swr_host}{loc}'

    chunk = os.urandom(1024 * 1024)
    target = per_mb * 1024 * 1024
    t0 = time.time()
    sent = 0
    cur = loc
    try:
        while sent < target and time.time() - t0 < 75:
            s2, b2, h2 = http(cur, headers={'Authorization': 'Bearer ' + token,
                                            'Content-Type': 'application/octet-stream'},
                              data=chunk, method='PATCH', timeout=90)
            if s2 not in (202, 204):
                break
            sent += len(chunk)
            for k, v in h2.items():
                if k.lower() == 'location':
                    nxt = v
                    cur = f'https://{swr_host}{nxt}' if nxt.startswith('/') else nxt
                    break
    except Exception as e:
        out.append({'ok': False, 'error': str(e)[:80], 'bytes': sent,
                    'seconds': time.time() - t0})
        return

    dt = time.time() - t0
    try:
        http(cur, headers={'Authorization': 'Bearer ' + token}, method='DELETE', timeout=30)
    except Exception:
        pass
    out.append({'ok': sent > 0, 'bytes': sent, 'seconds': dt})


def measure_upload_concurrent(swr_host, org, token, concurrency=4, per_mb=6):
    """③ 并发上传测速：判断限速是按单连接还是按总带宽"""
    import threading

    out = []
    threads = [threading.Thread(target=_upload_worker,
                                args=(swr_host, org, token, i, per_mb, out))
               for i in range(concurrency)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.time() - t0

    ok = [r for r in out if r.get('ok')]
    if not ok:
        err = out[0].get('error') if out else '全部失败'
        return {'ok': False, 'error': str(err)[:100]}

    total_bytes = sum(r['bytes'] for r in ok)
    # 用整体墙钟时间算总吞吐（最能反映并发是否叠加）
    return {
        'ok': True,
        'channels': len(ok),
        'bytes': total_bytes,
        'seconds': round(wall, 2),
        'mbps': round(total_bytes / 1e6 / wall, 3) if wall else 0,
    }


def main():
    source = env('SOURCE')
    swr_host = env('SWR_REGISTRY', 'swr.cn-east-4.myhuaweicloud.com').replace('https://', '').rstrip('/')
    org = env('SWR_ORG', 'ascend-sync')
    swr_user = env('SWR_USERNAME')
    swr_pwd = env('SWR_PASSWORD')

    if not source:
        print('未提供 SOURCE，跳过诊断')
        return 0

    host, repo, tag = parse_image(source)
    print('源镜像 : %s' % source)
    print('解析为 : host=%s repo=%s tag=%s' % (host, repo, tag))
    print('目标   : %s/%s' % (swr_host, org))
    print()

    su, sp = source_credentials(host)
    print('① 源站凭证: %s' % ('已配置' if su else '未配置（匿名）'))
    tok = registry_token(host, repo, su, sp)
    layer, note = pick_largest_layer(host, repo, tag, tok)
    if not layer:
        print('  无法获取 manifest: %s' % note)
        dl = {'ok': False, 'error': note}
    else:
        print('  最大层: %.2f GB (%s)' % (layer['size'] / 1e9, layer['digest'][:20]))
        dl = measure_download(host, repo, layer, tok)

    print()
    print('② SWR 上传凭证: %s' % ('已配置' if swr_user and swr_pwd else '未配置'))
    ul = {'ok': False, 'error': '未配置 SWR 凭证'}
    uc = {'ok': False, 'error': '未配置 SWR 凭证'}
    if swr_user and swr_pwd:
        stok = registry_token(swr_host, f'{org}/network-diagnose', swr_user, swr_pwd, 'pull,push')
        if not stok:
            ul = {'ok': False, 'error': '无法获取 SWR token（检查 SWR_USERNAME/PASSWORD）'}
            uc = ul
        else:
            ul = measure_upload(swr_host, org, swr_user, swr_pwd, stok)
            print('  单连接测速完成，继续测 4 并发…')
            stok2 = registry_token(swr_host, f'{org}/network-diagnose-1', swr_user, swr_pwd, 'pull,push') or stok
            uc = measure_upload_concurrent(swr_host, org, stok2, concurrency=4, per_mb=6)

    # 汇总
    print()
    print('=' * 62)
    print('诊断结果')
    print('=' * 62)

    if dl.get('ok'):
        print('① 源站下载 : %.2f MB/s  (%d MB / %.1fs)'
              % (dl['mbps'], dl['bytes'] // 10**6, dl['seconds']))
        if dl.get('estimated_full'):
            print('   按此速度，%.2f GB 的层需要约 %.1f 分钟'
                  % (dl['layer_size'] / 1e9, dl['estimated_full'] / 60))
    else:
        print('① 源站下载 : 失败 %s' % dl.get('error', ''))

    if ul.get('ok'):
        print('② SWR 上传（单连接）: %.2f MB/s  (%d MB / %.1fs)'
              % (ul['mbps'], ul['bytes'] // 10**6, ul['seconds']))
    else:
        print('② SWR 上传（单连接）: 失败 %s' % ul.get('error', ''))

    if uc.get('ok'):
        print('③ SWR 上传（%d 并发）: %.2f MB/s  (%d MB / %.1fs)'
              % (uc['channels'], uc['mbps'], uc['bytes'] // 10**6, uc['seconds']))
        if ul.get('ok') and ul['mbps'] > 0:
            print('   并发收益：%.1fx（单连接 %.2f → %d 并发 %.2f MB/s）'
                  % (uc['mbps'] / ul['mbps'], ul['mbps'], uc['channels'], uc['mbps']))
    else:
        print('③ SWR 上传（并发）: 失败 %s' % uc.get('error', ''))

    print()
    if dl.get('ok') and ul.get('ok'):
        d, u = dl['mbps'], ul['mbps']
        print('两段对比：下载 %.2f MB/s  vs  上传 %.2f MB/s' % (d, u))
        if u < d * 0.5:
            print('结论：瓶颈在 ② GitHub runner → SWR 的跨境上传')
        elif d < u * 0.5:
            print('结论：瓶颈在 ① 源站 → runner 的下载')
        else:
            print('结论：两段速度接近，链路整体正常')

    if ul.get('ok') and uc.get('ok') and ul['mbps'] > 0:
        gain = uc['mbps'] / ul['mbps']
        print()
        if gain >= 2:
            print('并发判断：✅ 限速按单连接计，调大 --proc 可显著提速（并发收益 %.1fx）' % gain)
        elif gain >= 1.3:
            print('并发判断：🟡 并发有一定帮助（%.1fx），但提升有限' % gain)
        else:
            print('并发判断：❌ 并发几乎无收益（%.1fx），瓶颈是链路总带宽，加并发无用' % gain)

    print('=' * 62)

    # 写 job summary
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        try:
            with open(summary, 'a', encoding='utf-8') as fh:
                fh.write('\n### 网络链路诊断\n\n')
                fh.write('| 链路 | 结果 |\n|---|---|\n')
                fh.write('| ① 源站 → runner | %s |\n'
                         % (('**%.2f MB/s**' % dl['mbps']) if dl.get('ok') else dl.get('error', '失败')))
                fh.write('| ② runner → SWR（单连接） | %s |\n'
                         % (('**%.2f MB/s**' % ul['mbps']) if ul.get('ok') else ul.get('error', '失败')))
                fh.write('| ③ runner → SWR（4 并发） | %s |\n'
                         % (('**%.2f MB/s**' % uc['mbps']) if uc.get('ok') else uc.get('error', '失败')))
                if ul.get('ok') and uc.get('ok') and ul['mbps'] > 0:
                    fh.write('\n> 并发收益 **%.1fx**：%s\n'
                             % (uc['mbps'] / ul['mbps'],
                                '调大 `--proc` 有效' if uc['mbps'] / ul['mbps'] >= 2
                                else '说明瓶颈是链路总带宽，加并发无用'))
        except Exception:
            pass

    return 0


if __name__ == '__main__':
    sys.exit(main())
