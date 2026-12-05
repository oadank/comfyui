# -*- coding: utf-8 -*-
"""归档闸门（2026-12-01 老大令）：段号↔产物映射不许靠时间戳猜。
必须满足：① 任务 id 与段号的对应来自提交回执（不是落盘顺序）
         ② 归档前 prompt 回读，确认词与段号一致
用法：python archive_gate.py --job <taskid> --seg <段号> --expect-prompt-key <词里独有的串>
"""
import argparse, json, sys, urllib.request


def fetch_prompt(job_id):
    """从 8090 任务记录里取该任务的 prompt（真源），取不到返回 None。"""
    for url in ('http://127.0.0.1:8090/v1/videos/%s' % job_id,):
        try:
            d = json.loads(urllib.request.urlopen(url, timeout=10).read())
            p = d.get('prompt') or (d.get('request') or {}).get('prompt')
            if p:
                return p, d
        except Exception:
            continue
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--job', required=True, help='出片任务 id（提交回执里的）')
    ap.add_argument('--seg', required=True, help='段号，如 G1/S03')
    ap.add_argument('--expect-prompt-key', required=True, help='该段词里独有的字符串')
    a = ap.parse_args()

    p, d = fetch_prompt(a.job)
    if p is None:
        print('DENY 取不到任务 %s 的 prompt —— 无法确认产物属于哪一段，不许归档。'
              '（禁止用落盘时间戳猜段号）' % a.job)
        return 1
    flat = ''.join(str(p).split())
    if ''.join(a.expect_prompt_key.split()) not in flat:
        print('DENY 任务 %s 的 prompt 里找不到「%s」，说明这个产物不是 %s 段的，不许按 %s 归档。'
              % (a.job, a.expect_prompt_key, a.seg, a.seg))
        return 1
    print('PASS %s ← 任务 %s（prompt 含「%s」，段号已对读确认）' % (a.seg, a.job, a.expect_prompt_key))
    return 0


if __name__ == '__main__':
    sys.exit(main())
