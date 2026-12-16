#!/usr/bin/env python3
"""用 skopeo 同步镜像（替代 image-syncer）。

为什么换：image-syncer v1.5.5 遇到含 attestation（unknown/unknown）的 OCI index
会在类型断言处 panic，且 panic 被协程池吞掉 → 显示成功但镜像没同步。
skopeo 能正确处理这类镜像，并可按平台列表精确裁剪。

读取 images.yaml（`源: 目标`）与 auth.yaml（host → 凭证），
逐条通过容器镜像执行 skopeo copy（容器镜像保证版本含 --strip-removed-platforms）。

用法：
    ARCH=arm64 PROC=6 python3 scripts/sync_with_skopeo.py

环境变量：
    ARCH          amd64 / arm64 / all（all = amd64+arm64，剔除其它平台）
    PROC          并发任务数，默认 6
    SKOPEO_IMAGE  skopeo 容器镜像，默认 quay.io/skopeo/stable:v1.25
    IMAGES_FILE   默认 images.yaml
    AUTH_FILE     默认 auth.yaml
    TASK_TIMEOUT  单任务超时秒数，默认 3600
"""

import concurrent.futures
import os
import re
import subprocess
import sys
import time
import json

try:
    import yaml
except ImportError:
    print('缺少 PyYAML，请先 pip install pyyaml', file=sys.stderr)
    sys.exit(2)

DEFAULT_SKOPEO_IMAGE = 'quay.io/skopeo/stable:v1.25'
ENV_PATTERN = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)')

# 把 skopeo 的原始报错翻译成能直接看懂的原因
ERROR_HINTS = [
    (('manifest unknown', 'not found', 'no such manifest'),
     '源镜像或 tag 不存在（请确认地址与 tag）'),
    (('unauthorized', 'authentication required', 'denied'),
     '认证失败（检查源或目标仓库凭证）'),
    (('connection refused', 'no such host', 'timeout', 'timed out'),
     '网络连接失败或超时'),
    (('no space left',),
     '运行器磁盘空间不足'),
    (('toomanyrequests', 'rate limit'),
     '源仓库限流（请稍后重试或配置凭证）'),
]


def friendly_error(text):
    """把底层报错归类成一句人话"""
    low = (text or '').lower()
    for keys, msg in ERROR_HINTS:
        if any(k in low for k in keys):
            return msg
    return (text or '').strip()[:160] or '未知错误'


def log(msg):
    print(msg, flush=True)


def expand_env(value):
    """把 ${VAR} / $VAR 替换成环境变量值"""
    def repl(m):
        return os.environ.get(m.group(1) or m.group(2), '')

    return ENV_PATTERN.sub(repl, value)


def load_auth(path):
    """返回 {host: (user, pass)}；值为空的不计入"""
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as fh:
        data = yaml.safe_load(fh) or {}

    result = {}
    for host, cred in data.items():
        if not isinstance(cred, dict):
            continue
        user = expand_env(str(cred.get('username') or '')).strip()
        pwd = expand_env(str(cred.get('password') or '')).strip()
        if user and pwd:
            result[str(host).strip().lower()] = (user, pwd)
    return result


def load_images(path):
    """解析 images.yaml，返回 [(源, 目标)]"""
    pairs = []
    if not os.path.exists(path):
        return pairs

    with open(path, encoding='utf-8') as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if ': ' not in line:
                continue
            src, dst = line.split(': ', 1)
            src, dst = src.strip(), dst.strip()
            if src and dst:
                pairs.append((src, dst))
    return pairs


def host_of(image):
    """从镜像地址取 registry host"""
    s = image.split('@')[0]
    slash = s.rfind('/')
    colon = s.rfind(':')
    if colon > slash:
        s = s[:colon]
    parts = [p for p in s.split('/') if p]
    if len(parts) >= 2 and ('.' in parts[0] or ':' in parts[0] or parts[0] == 'localhost'):
        return parts[0].lower()
    return 'docker.io'


def build_command(src, dst, arch, auth, skopeo_image):
    """构造 docker run skopeo copy 命令

    注意：--override-os / --override-arch 是 skopeo 的**全局**选项，
    必须放在子命令 copy 之前。
    """
    cmd = ['docker', 'run', '--rm', skopeo_image]

    if arch != 'all':
        # --override-arch 是全局选项，必须在子命令之前
        cmd += ['--override-os', 'linux', '--override-arch', arch]

    cmd.append('copy')

    if arch == 'all':
        # 平台列表 + 裁剪：只保留 amd64 与 arm64，剔除 attestation 与其它平台
        cmd += [
            '--multi-arch', 'linux/amd64,linux/arm64',
            '--strip-removed-platforms',
            '--remove-list-signatures',
        ]
    else:
        cmd += ['--remove-signatures']

    src_cred = auth.get(host_of(src))
    if src_cred:
        cmd += ['--src-creds', f'{src_cred[0]}:{src_cred[1]}']
    dst_cred = auth.get(host_of(dst))
    if dst_cred:
        cmd += ['--dest-creds', f'{dst_cred[0]}:{dst_cred[1]}']

    cmd += ['--retry-times', '2', f'docker://{src}', f'docker://{dst}']
    return cmd


def mask(cmd):
    """日志里隐藏密码"""
    out = []
    skip = False
    for item in cmd:
        if skip:
            out.append('***')
            skip = False
            continue
        out.append(item)
        if item in ('--src-creds', '--dest-creds'):
            skip = True
    return ' '.join(out)


def run_one(idx, total, src, dst, arch, auth, skopeo_image, timeout):
    tag = '[%d/%d]' % (idx + 1, total)
    cmd = build_command(src, dst, arch, auth, skopeo_image)
    log('%s 开始 %s -> %s' % (tag, src, dst))
    log('%s   %s' % (tag, mask(cmd)))

    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        elapsed = time.time() - t0
        out = (proc.stdout or '') + (proc.stderr or '')
        tail = [l for l in out.splitlines() if l.strip()][-12:]
        if proc.returncode == 0:
            log('%s ✅ 完成，耗时 %.0fs' % (tag, elapsed))
            return {'src': src, 'dst': dst, 'ok': True, 'secs': elapsed, 'detail': ''}
        log('%s ❌ 失败（退出码 %d），耗时 %.0fs' % (tag, proc.returncode, elapsed))
        for line in tail:
            log('%s   | %s' % (tag, line[:200]))
        raw_detail = tail[-1] if tail else ('exit %d' % proc.returncode)
        hint = friendly_error(raw_detail)
        if hint:
            log('%s   ↳ 原因：%s' % (tag, hint))
        return {'src': src, 'dst': dst, 'ok': False, 'secs': elapsed,
                'detail': hint, 'raw': raw_detail}
    except subprocess.TimeoutExpired:
        elapsed = time.time() - t0
        log('%s ❌ 超时（%.0fs > %ds）' % (tag, elapsed, timeout))
        return {'src': src, 'dst': dst, 'ok': False, 'secs': elapsed,
                'detail': '任务超时（%d 秒）' % timeout, 'raw': 'timeout'}
    except Exception as exc:  # noqa: BLE001
        log('%s ❌ 异常：%s' % (tag, str(exc)[:200]))
        return {'src': src, 'dst': dst, 'ok': False, 'secs': 0,
                'detail': friendly_error(str(exc)), 'raw': str(exc)[:200]}


def write_summary(results):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not path:
        return
    ok = [r for r in results if r['ok']]
    bad = [r for r in results if not r['ok']]
    try:
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write('\n### skopeo 同步结果\n\n')
            fh.write('| 结果 | 数量 |\n|---|---|\n')
            fh.write('| 成功 | %d |\n' % len(ok))
            fh.write('| 失败 | %d |\n\n' % len(bad))
            if bad:
                fh.write('失败明细：\n\n')
                fh.write('| 源 | 目标 | 原因 |\n|---|---|---|\n')
                for r in bad[:20]:
                    fh.write('| `%s` | `%s` | %s |\n' % (r['src'], r['dst'], r['detail'][:120]))
    except Exception:
        pass


def write_push_result(results, arch, total_secs):
    """写主区域的结构化结果，供 write_job_summary.py 汇总。

    含失败原因（已翻译成人话），避免 Job Summary 里只显示「退出码非 0」。
    """
    path = os.environ.get('PUSH_RESULT')
    if not path:
        return

    ok = [r for r in results if r['ok']]
    bad = [r for r in results if not r['ok']]
    address = (ok[0]['dst'] if ok else (bad[0]['dst'] if bad else ''))

    if bad:
        reasons = '；'.join(sorted({r.get('detail') or '未知错误' for r in bad}))
        error = '%d 个镜像失败：%s' % (len(bad), reasons)
    else:
        error = ''

    try:
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump({
                'ok': not bad,
                'secs': round(total_secs, 1),
                'label': '中国-香港',
                'address': address,
                'arch': arch,
                'error': error,
                'total': len(results),
                'failed': len(bad),
            }, fh, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        log('（写主区域结果失败：%s）' % str(exc)[:120])


def main():
    arch = (os.environ.get('ARCH') or 'amd64').strip().lower()
    if arch not in ('amd64', 'arm64', 'all'):
        log('不支持的 ARCH: %s' % arch)
        return 2

    proc_count = int(os.environ.get('PROC') or 6)
    skopeo_image = (os.environ.get('SKOPEO_IMAGE') or DEFAULT_SKOPEO_IMAGE).strip()
    images_file = os.environ.get('IMAGES_FILE') or 'images.yaml'
    auth_file = os.environ.get('AUTH_FILE') or 'auth.yaml'
    timeout = int(os.environ.get('TASK_TIMEOUT') or 3600)

    auth = load_auth(auth_file)
    pairs = load_images(images_file)

    log('skopeo 镜像 : %s' % skopeo_image)
    log('架构过滤    : %s' % ('amd64 + arm64（剔除其它平台）' if arch == 'all' else arch))
    log('并发数      : %d' % proc_count)
    log('任务数      : %d' % len(pairs))
    log('已加载凭证  : %s' % (', '.join(sorted(auth)) or '(无)'))
    log('')

    if not pairs:
        log('images.yaml 没有可用规则')
        return 0

    t0 = time.time()
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, proc_count)) as pool:
        futures = [
            pool.submit(run_one, i, len(pairs), src, dst, arch, auth, skopeo_image, timeout)
            for i, (src, dst) in enumerate(pairs)
        ]
        for fut in concurrent.futures.as_completed(futures):
            results.append(fut.result())

    total_secs = time.time() - t0
    ok = [r for r in results if r['ok']]
    bad = [r for r in results if not r['ok']]

    log('')
    log('=' * 60)
    log('同步结束：成功 %d / 失败 %d / 共 %d，总耗时 %.0fs'
        % (len(ok), len(bad), len(results), total_secs))
    if bad:
        log('失败列表：')
        for r in bad:
            log('  - %s -> %s  (%s)' % (r['src'], r['dst'], r['detail'][:120]))
    log('=' * 60)

    write_summary(results)
    write_push_result(results, arch, total_secs)
    return 0 if not bad else 1


if __name__ == '__main__':
    sys.exit(main())
