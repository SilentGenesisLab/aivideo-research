"""每天给 TikTok Creative Center Top Ads 榜单拍快照，供 /ads/searches 的 window_days 做「新上榜 / 名次上升」对比。

用法（crontab，每天北京时间 09:10）：
  10 9 * * * cd ~/aivideo-research && .venv/bin/python tools/adlib_snapshot.py >> runs/_adlib/snapshot.log 2>&1

参数：
  --countries US,GB,...   默认 ADLIB_SNAP_COUNTRIES 或下面 DEFAULT_COUNTRIES
  --periods 7,30          默认 7,30
  --orders for_you,like   默认 for_you（和 /ads/searches 的默认排序对得上）
  --industries top        额外按 21 个一级行业各拍一份（请求数 ×22，默认不拍）
  --archive-new N         把今天新上榜的前 N 条原片归档入库（默认 0，不归档）
"""
import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from refsearch import adlib  # noqa: E402

DEFAULT_COUNTRIES = "US,GB,DE,FR,JP,KR,BR,MX,ID,TH,VN,SA,AE"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--countries", default=os.environ.get("ADLIB_SNAP_COUNTRIES", DEFAULT_COUNTRIES))
    ap.add_argument("--periods", default="7,30")
    ap.add_argument("--orders", default="for_you")
    ap.add_argument("--industries", default="")
    ap.add_argument("--archive-new", type=int, default=0)
    ap.add_argument("--limit", type=int, default=100)
    a = ap.parse_args()

    inds = [None]
    if a.industries == "top":
        inds += [i["id"] for i in adlib.tk_filters()["industries"] if not i["parent_id"]]
    elif a.industries:
        inds += a.industries.split(",")

    t0, n_lists, n_items, new = time.time(), 0, 0, []
    for c in a.countries.split(","):
        for p in (int(x) for x in a.periods.split(",")):
            for o in a.orders.split(","):
                for ind in inds:
                    key = adlib._snap_key({"country_code": c, "period": p, "order_by": o,
                                           "industry": adlib._industry_id(ind)})
                    prev = adlib._tk_snapshot_before(key, 1)
                    try:
                        got = adlib.tk_top_ads(c, p, o, ind, limit=a.limit)
                    except Exception as e:
                        print(f"[{time.strftime('%F %T')}] {key} 失败：{e}", flush=True)
                        continue
                    n_lists += 1
                    n_items += len(got)
                    if prev and p == 7 and ind is None:
                        new += [g for g in got if g["ad_id"] not in prev[1]]
                    time.sleep(1)
    print(f"[{time.strftime('%F %T')}] 快照 {n_lists} 个榜单 / {n_items} 条，新上榜 {len(new)} 条，"
          f"用时 {time.time() - t0:.0f}s", flush=True)
    if a.archive_new and new:
        seen, todo = set(), []
        for g in new:
            if g["ad_id"] not in seen:
                seen.add(g["ad_id"])
                todo.append(g)
        res = adlib.archive(todo[:a.archive_new])
        print(f"  归档 {sum(r['ok'] for r in res)}/{len(res)} 条", flush=True)


if __name__ == "__main__":
    main()
