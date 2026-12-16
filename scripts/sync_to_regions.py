#!/usr/bin/env python3
"""跨区域镜像分发：把某个 tag 从源 SWR region 同步到目标 region。

实现方式：调用 SWR 的「手动同步镜像」API（服务端复制，数据不经过本机），
然后轮询目标 region 的 tag 列表确认完成。

为什么不用 skopeo：skopeo 是客户端工具，数据要流过本机，
从境外 runner 拉香港再推北京会两段跨境，重新引入慢速瓶颈。

用法（由 workflow 调用）：
    SOURCE_REGION=ap-southeast-1 TARGET_REGION=cn-north-4 \
    NAMESPACE=ascend-sync REPOSITORY=vllm-ascend TAG=v0.34.0rc1 \
    SWR_AK=... SWR_SK=... HK_SWR_PROJECT_ID=... BJ_SWR_PROJECT_ID=... \
    python3 scripts/sync_to_regions.py

退出码：
    0 成功（或未配置凭证时跳过）
    1 失败（触发失败 / 等待超时）
"""

import json
import os
import sys
import time

# region -> 存放该 region project_id 的环境变量名
REGION_PROJECT_ENV = {
    'ap-southeast-1': 'HK_SWR_PROJECT_ID',
    'cn-north-4': 'BJ_SWR_PROJECT_ID',
    'cn-east-4': 'SWR_PROJECT_ID',
}

# 区域中文名与 registry 域名，用于结果文件与 Job Summary
REGION_LABEL = {
    'ap-southeast-1': '中国-香港',
    'cn-north-4': '华北-北京四',
    'cn-east-4': '华东二（芜湖）',
}
REGION_REGISTRY = {
    'ap-southeast-1': 'swr.ap-southeast-1.myhuaweicloud.com',
    'cn-north-4': 'swr.cn-north-4.myhuaweicloud.com',
    'cn-east-4': 'swr.cn-east-4.myhuaweicloud.com',
}

# 轮询间隔与默认超时（秒）
POLL_INTERVAL = 20
DEFAULT_TIMEOUT = 1800


def log(msg):
    print(msg, flush=True)


def write_result(payload):
    """把结果写成 JSON，供 workflow 最后汇总成 Job Summary"""
    path = os.environ.get('RESULT_FILE')
    if not path:
        return
    try:
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump(payload, fh, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        log('（写结果文件失败：%s）' % str(exc)[:120])


def project_id_for(region):
    env_name = REGION_PROJECT_ENV.get(region)
    if not env_name:
        return '', ''
    return (os.environ.get(env_name) or '').strip(), env_name


def build_client(ak, sk, project_id, region):
    """构造某 region 的 SWR 客户端"""
    from huaweicloudsdkcore.auth.credentials import BasicCredentials
    from huaweicloudsdkswr.v2 import SwrClient
    from huaweicloudsdkswr.v2.region.swr_region import SwrRegion

    credentials = BasicCredentials(ak, sk, project_id)
    return (
        SwrClient.new_builder()
        .with_credentials(credentials)
        .with_region(SwrRegion.value_of(region))
        .build()
    )


def trigger_sync(client, namespace, repository, tag, target_region, remote_ns):
    """触发从当前 client 所在 region 到 target_region 的同步"""
    from huaweicloudsdkswr.v2 import (
        CreateManualImageSyncRepoRequest,
        CreateManualImageSyncRepoRequestBody,
    )

    request = CreateManualImageSyncRepoRequest(
        namespace=namespace,
        repository=repository,
        body=CreateManualImageSyncRepoRequestBody(
            image_tag=[tag],
            remote_region_id=target_region,
            remote_namespace=remote_ns,
            override=True,
        ),
    )
    return client.create_manual_image_sync_repo(request)


def target_has_tag(client, namespace, repository, tag):
    """检查目标 region 是否已有该 tag"""
    from huaweicloudsdkswr.v2 import ListRepositoryTagsRequest

    try:
        resp = client.list_repository_tags(
            ListRepositoryTagsRequest(namespace=namespace, repository=repository)
        )
    except Exception as exc:  # noqa: BLE001
        # 仓库尚不存在时会报错，视为「还没有」
        log('    查询 tag 失败（可能仓库尚未创建）：%s' % str(exc)[:120])
        return False

    tags = getattr(resp, 'body', None) or []
    for item in tags:
        name = getattr(item, 'name', None) or getattr(item, 'tag', None)
        if name == tag:
            return True
    return False


def main():
    ak = (os.environ.get('SWR_AK') or '').strip()
    sk = (os.environ.get('SWR_SK') or '').strip()
    source_region = (os.environ.get('SOURCE_REGION') or 'ap-southeast-1').strip()
    target_region = (os.environ.get('TARGET_REGION') or '').strip()
    namespace = (os.environ.get('NAMESPACE') or '').strip()
    repository = (os.environ.get('REPOSITORY') or '').strip()
    tag = (os.environ.get('TAG') or '').strip()
    remote_ns = (os.environ.get('REMOTE_NAMESPACE') or namespace).strip()
    timeout = int(os.environ.get('WAIT_TIMEOUT') or DEFAULT_TIMEOUT)

    missing = [k for k, v in [
        ('SWR_AK', ak), ('SWR_SK', sk), ('TARGET_REGION', target_region),
        ('NAMESPACE', namespace), ('REPOSITORY', repository), ('TAG', tag),
    ] if not v]
    if missing:
        log('缺少参数：%s' % ', '.join(missing))
        return 2

    if source_region == target_region:
        log('源与目标 region 相同，跳过')
        return 0

    # 结果文件的基础信息（在可能提前返回的分支之前准备好）
    address = '%s/%s/%s:%s' % (
        REGION_REGISTRY.get(target_region, target_region), remote_ns, repository, tag)
    base_result = {
        'source_region': source_region,
        'source_label': REGION_LABEL.get(source_region, source_region),
        'target_region': target_region,
        'target_label': REGION_LABEL.get(target_region, target_region),
        'address': address,
        'repository': repository,
        'tag': tag,
    }

    src_pid, src_env = project_id_for(source_region)
    dst_pid, dst_env = project_id_for(target_region)
    if not src_pid:
        log('缺少 %s（源 region %s 的 project_id），跳过' % (src_env, source_region))
        write_result({**base_result, 'ok': False, 'secs': 0,
                      'skipped': True, 'error': '缺少 %s' % src_env})
        return 0
    if not dst_pid:
        log('缺少 %s（目标 region %s 的 project_id），跳过' % (dst_env, target_region))
        write_result({**base_result, 'ok': False, 'secs': 0,
                      'skipped': True, 'error': '缺少 %s' % dst_env})
        return 0

    log('源 region   : %s' % source_region)
    log('目标 region : %s' % target_region)
    log('镜像        : %s/%s:%s' % (namespace, repository, tag))
    log('')

    try:
        from huaweicloudsdkcore.auth.credentials import BasicCredentials  # noqa: F401
    except ImportError as exc:
        log('华为云 SDK 未安装：%s' % exc)
        write_result({**base_result, 'ok': False, 'secs': 0,
                      'error': 'SDK 未安装: %s' % exc})
        return 2

    # 1) 触发同步
    t0 = time.time()
    try:
        src_client = build_client(ak, sk, src_pid, source_region)
        trigger_sync(src_client, namespace, repository, tag, target_region, remote_ns)
        log('✅ 已提交同步任务：%s → %s' % (source_region, target_region))
    except Exception as exc:  # noqa: BLE001
        log('❌ 触发同步失败：%s' % str(exc)[:300])
        write_result({**base_result, 'ok': False, 'secs': round(time.time() - t0, 1),
                      'error': '触发失败: %s' % str(exc)[:200]})
        return 1

    # 2) 等待目标 region 出现该 tag
    dst_client = build_client(ak, sk, dst_pid, target_region)
    started = t0
    attempt = 0
    while True:
        attempt += 1
        elapsed = time.time() - started
        if target_has_tag(dst_client, remote_ns, repository, tag):
            log('✅ 同步完成：%s 已出现 %s:%s（用时 %ds）'
                % (target_region, repository, tag, int(elapsed)))
            write_result({**base_result, 'ok': True, 'secs': round(elapsed, 1), 'error': ''})
            return 0

        if elapsed > timeout:
            log('❌ 等待超时：%ds 内 %s 未出现 %s:%s'
                % (timeout, target_region, repository, tag))
            write_result({**base_result, 'ok': False, 'secs': round(elapsed, 1),
                          'error': '等待超时 %ds' % timeout})
            return 1

        log('    [%d] 等待中… %.0fs / %ds' % (attempt, elapsed, timeout))
        time.sleep(POLL_INTERVAL)


if __name__ == '__main__':
    sys.exit(main())
