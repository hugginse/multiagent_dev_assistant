"""失败任务分析：从 eval 报告 + run_events 分类未 resolve 的根因。

用法：uv run python tools/analyze_failures.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


def main() -> int:
    reports = sorted(Path("data/reports").glob("eval_*.json"))
    if not reports:
        print("无 eval 报告")
        return 1

    con = sqlite3.connect("data/app.db")
    con.row_factory = sqlite3.Row

    for rp in reports:
        d = json.loads(rp.read_text(encoding="utf-8"))
        failed = [i for i in d["items"] if not i.get("resolve")]
        print(f"\n{'='*70}")
        print(
            f"{d['eval_id']} | {d['provider']}/{d['model']} | {d['suite']} "
            f"| rate={d['resolve_rate']:.1%} | 失败 {len(failed)}/{len(d['items'])}"
        )
        if not failed:
            print("  全部 resolve ✓")
            continue
        for it in failed:
            rid = it.get("run_id")
            print(f"\n  --- {it['task_id']} status={it['status']} "
                  f"pass_ratio={it.get('pass_ratio')} iters={it.get('iterations')} ---")
            if it.get("error"):
                err = it["error"]
                # 分类错误
                if "XML syntax error" in err:
                    cat = "[XML/模型输出畸形]"
                elif "400" in err or "missing a function name" in err:
                    cat = "[网关 400/畸形 tool_calls]"
                elif "timed out" in err.lower() or "timeout" in err.lower():
                    cat = "[超时]"
                else:
                    cat = "[其他]"
                print(f"    {cat} {err[:200]}")
            if not rid:
                continue
            # 工具调用统计
            rows = con.execute(
                "SELECT payload_json FROM run_events WHERE run_id=? AND type='tool_call'",
                (rid,),
            ).fetchall()
            names = [json.loads(r[0]).get("name") for r in rows]
            from collections import Counter

            cnt = Counter(names)
            print(f"    tools: {dict(cnt)}")
            has_write = any(n in ("write_file", "edit_file") for n in names)
            print(f"    写入调用: {'有' if has_write else '无 ← coder 未落盘'}")
            # 隐藏测试结果
            hr = con.execute(
                "SELECT payload_json FROM run_events WHERE run_id=? AND type='test_result' "
                "AND payload_json LIKE '%hidden%'",
                (rid,),
            ).fetchall()
            for h in hr:
                hd = json.loads(h[0])
                print(f"    hidden: passed={hd.get('passed')} failed={hd.get('failed')}")
                # 失败的隐藏测试名（从 error 字段抓）
            if it.get("error") and "FAILED" in str(it.get("error")):
                for line in str(it["error"]).splitlines():
                    if "FAILED" in line:
                        print(f"      {line.strip()[:120]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
