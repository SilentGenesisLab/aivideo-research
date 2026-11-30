"""广告情报离线测试：python tests/adlib_test.py（不联网，样例取自 2026-11-30 实抓的接口结构）"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RUNS_DIR", tempfile.mkdtemp(prefix="adlib-test-"))

from refsearch import adlib, adlib_vendors, config  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✅ " if cond else "  ❌ ") + name + (f"  —— {detail}" if detail and not cond else ""))


NOW = int(time.time())
TK = {"ad_title": "I saved the best one for last #ad", "brand_name": "", "cost": 1, "ctr": 0.35,
      "id": "7697032161577271302", "industry_key": "label_24112000000", "like": 182,
      "objective_key": "campaign_objective_lead_generation",
      "video_info": {"vid": "v15044", "duration": 21.2, "width": 720, "height": 1280,
                     "cover": "https://p16.tiktokcdn.com/x.image?x-expires=1796047382&x-signature=a",
                     "video_url": {"720p": "https://v16m.tiktokcdn.com/a.mp4", "360p": "https://v16m.tiktokcdn.com/b.mp4"}}}


def meta_rec(aid, coll, count, start_days_ago, page_likes, hd=True):
    return {"ad_archive_id": aid, "collation_id": coll, "collation_count": count, "is_active": True,
            "page_id": "200", "start_date": NOW - start_days_ago * 86400, "end_date": NOW,
            "publisher_platform": ["FACEBOOK", "INSTAGRAM"], "spend": None, "reach_estimate": None,
            "impressions_with_index": {"impressions_text": None, "impressions_index": -1},
            "targeted_or_reached_countries": [],
            "snapshot": {"page_name": "Brand", "page_like_count": page_likes, "title": "{{product.brand}}",
                         "body": {"text": "Real copy line\nsecond"}, "cta_text": "Shop now",
                         "link_url": "https://brand.example/p", "page_categories": ["Health/beauty"],
                         "videos": [{"video_hd_url": "https://video.xx.fbcdn.net/v.mp4?oe=6B13014D" if hd else None,
                                     "video_sd_url": "https://video.xx.fbcdn.net/sd.mp4",
                                     "video_preview_image_url": "https://scontent/x.jpg"}], "cards": []}}


def main():
    print("【TikTok Creative Center 归一化】")
    it = adlib._tk_norm(TK, "US", 30, 1, {"24112000000": "Marketing"})
    check("素材 id 推算首投日期", it["first_seen"] == "2026-10-16" or it["first_seen"] == "2026-10-15", it["first_seen"])
    check("投放天数为创建至今", it["active_days"] and it["active_days_basis"] == "since_first_seen")
    check("取最高清直链", it["video_url"].endswith("a.mp4") and it["video_quality"] == "720p")
    check("直链过期时间", it["video_expires"] == 1796047382)
    check("行业名映射 / 目标去前缀", it["industry"] == "Marketing" and it["objective"] == "lead_generation")
    check("消耗档位", it["metrics"]["cost_level_name"] == "中")
    check("非法 id 不推算", adlib._tk_created("abc") == 0 and adlib._tk_created("1") == 0)

    print("【Meta 页面 JSON 解析】")
    blob = "xx" + json.dumps(meta_rec("1", "c1", 3, 40, 1000)) + "yy" + json.dumps(meta_rec("2", "c1", None, 40, 1000)) \
        + json.dumps(meta_rec("3", "c3", 1, 3, 50, hd=False)) + "{\"ad_archive_id\":\"broken"
    recs = adlib._meta_records(blob)
    check("同组版本去重 + 坏 JSON 跳过", [r["ad_archive_id"] for r in recs] == ["1", "3"], [r["ad_archive_id"] for r in recs])
    m = adlib._meta_norm(recs[0], "US")
    check("模板标题回退到文案首行", m["title"] == "Real copy line", m["title"])
    check("投放天数 = 结束 - 开始", m["active_days"] == 40, m["active_days"])
    check("版本数 / 粉丝 / 落地页", m["metrics"]["versions"] == 3 and m["metrics"]["page_likes"] == 1000
          and m["landing_page"] == "https://brand.example/p")
    check("fbcdn oe 过期时间", m["video_expires"] == int("6B13014D", 16))
    m3 = adlib._meta_norm(recs[1], "US")
    check("没有 HD 用 SD", m3["video_quality"] == "sd")
    url = adlib._meta_url("pet food", "us", True, "", "video", "impressions")
    check("曝光排序参数", "sort_data[mode]=total_impressions" in url and "country=US" in url, url)

    d1, d2, d3 = (adlib._meta_norm(meta_rec(x, "c" + x, 1, 10, 5), "US") for x in "abc")
    d3["video_url"] = "https://video.xx.fbcdn.net/other.mp4?oe=1"
    dd = adlib._dedupe_video([d1, d2, d3])
    check("同视频多条广告去重并计数", len(dd) == 2 and dd[0]["metrics"]["same_video_ads"] == 2, [x["ad_id"] for x in dd])

    print("【热度 / 飙升】")
    items = [adlib._meta_norm(r, "US") for r in recs]
    for i, x in enumerate(items, 1):
        x["metrics"]["page_rank"] = i
    tk_items = [adlib._tk_norm({**TK, "id": str((NOW - d * 86400) << 32), "like": lk}, "US", 7, n, {})
                for n, (d, lk) in enumerate([(2, 500), (20, 100), (5, 50)], 1)]
    for t in tk_items:
        t["snap_key"] = "US_7_for_you_all_all_all"
    allx = items + tk_items
    adlib.score(allx)
    check("heat 在 0~100", all(0 <= x["heat"] <= 100 for x in allx))
    check("TikTok velocity = 点赞/天", tk_items[0]["velocity"] == round(500 / tk_items[0]["active_days"], 1))
    snapdir = adlib.SNAP / "tiktok_cc" / "US_7_for_you_all_all_all"
    snapdir.mkdir(parents=True, exist_ok=True)
    old_day = time.strftime("%Y-%m-%d", time.localtime(NOW - 15 * 86400))
    (snapdir / f"{old_day}.json").write_text(json.dumps({tk_items[1]["ad_id"]: [3, 40]}))
    info = adlib._mark_rising(allx, 14)
    check("找到 14 天前的快照", info["baseline_snapshots"].get("US_7_for_you_all_all_all") == old_day, info)
    check("新素材标记", tk_items[0]["rising"]["new_creative"] and not tk_items[1]["rising"]["new_creative"])
    check("新上榜 / 名次上升 / 点赞增长",
          tk_items[0]["rising"]["new_on_chart"] and tk_items[1]["rising"]["rank_change"] == 1
          and tk_items[1]["rising"]["likes_growth"] == 60, tk_items[1]["rising"])
    check("排序键都可用", all(sorted(allx, key=f, reverse=True) for f in adlib.SORTS.values()))

    print("【商业情报库】")
    st = {s["key"]: s for s in adlib_vendors.status()}
    check("未配 key 时不启用", not st["foreplay"]["enabled"] or os.environ.get("FOREPLAY_API_KEY"))
    fp = adlib_vendors._foreplay_norm({"ad_id": "9", "name": "Brand", "started_running": (NOW - 10 * 86400) * 1000,
                                       "running_duration": {"days": 10}, "live": True, "video": "https://cdn/v.mp4",
                                       "publisher_platform": ["facebook"], "niches": ["beauty"]})
    check("Foreplay 毫秒时间戳 / 投放天数", fp["active_days"] == 10 and fp["first_seen"]
          == time.strftime("%Y-%m-%d", time.localtime(NOW - 10 * 86400)), fp)
    check("_ts 秒/毫秒", adlib_vendors._ts(1700000000000) == 1700000000 and adlib_vendors._ts(1700000000) == 1700000000)
    check("归档路径不含特殊字符", adlib.media_rel({"source": "meta", "ad_id": "../12/x"}) == "_adlib/media/meta/12x.mp4")
    check("RUNS_DIR 指向临时目录", str(config.RUNS_DIR).startswith(tempfile.gettempdir()))

    print(f"\n通过 {len(PASS)}，失败 {len(FAIL)}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
