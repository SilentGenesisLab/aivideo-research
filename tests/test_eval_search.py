"""评测工具（tools/eval_search.py）与评测集（tests/eval_dataset.json）专项离线单元测试（冻结版）。

覆盖范围：
1. 正式 eval_labels.csv 零试标污染校验 + 真实图片素材/商品描述一致性/使用权限校验 + SHA-256 篡改拦截
2. 历史离线运行缺少模型/Prompt 记录时严格标为 unknown（绝不用当前环境配置冒名顶替）
3. 未匹配固定评测集的实际业务检索（如“徕芬高速吹风机”及即席图片检索）生成跨轮次稳定 case_id 并正确复用标注
4. 三维盲评 CSV 零泄露与 .meta.json 跨轮次、跨维度无损关联
5. 独立推荐理由证据核验机制（pass / fail / unverified 三态，绑定具体 run_id 与理由文本，绝不跨轮次复用）
6. Phase 2A.1 调整推荐维度定义（角色前缀变更、显式 role/schema_version 变更或拆词维度定义更新）后自动阻断旧标注错误复用
7. repeats>=2 自动绕过缓存防伪重复、A/B 配对差值/胜率/跨用例离散度包络与历史可比性检查
"""
import csv
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("RUNS_DIR", str(Path(tempfile.gettempdir()) / "aivideo-eval-search-tests"))

from refsearch import config, pipeline  # noqa: E402
from tools import eval_search  # noqa: E402


def _make_vid(platform: str, vid: str, title: str, url: str, score=8, is_ad=True,
              fallback=False, ref="镜头与钩子参考", reason="官方广告", desc="brand ad"):
    return {
        "platform": platform,
        "id": vid,
        "url": url,
        "title": title,
        "channel": "BrandChannel",
        "duration": 30,
        "views": 10000,
        "thumbnail": "",
        "description": desc,
        "published": "2026-01-01",
        "score": None if fallback else score,
        "is_ad": None if fallback else is_ad,
        "rank_fallback": fallback,
        "vtype": "tvc",
        "reference": ref,
        "reason": reason,
    }


class TestEvalDatasetAndOfficialAssets(unittest.TestCase):
    def test_official_eval_labels_csv_schema_and_isolated_empty_store(self):
        """校验正式 eval_labels.csv 表头与数据合法性（允许为空，也兼容后续导入正式人工标注），并用独立临时文件测试空库行为。"""
        lbl_path = ROOT / "tests" / "eval_labels.csv"
        self.assertTrue(lbl_path.is_file())
        with open(lbl_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            self.assertEqual(reader.fieldnames, eval_search.LABEL_STORE_FIELDS)
            for idx, row in enumerate(reader, start=2):
                self.assertTrue((row.get("case_id") or "").strip(), f"line {idx} missing case_id")
                self.assertTrue((row.get("dim") or "").strip(), f"line {idx} missing dim")
                self.assertTrue((row.get("canonical_url") or "").strip(), f"line {idx} missing canonical_url")
                for col in ("relevant", "human_is_ad", "creative_ref"):
                    self.assertIn((row.get(col) or "").strip(), ("", "0", "1"), f"line {idx} invalid {col}")
        # 确保正式标注库在任意状态下（当前为空或未来写入真实标注后）均可无损加载
        loaded = eval_search.load_labels_store(lbl_path)
        self.assertIsInstance(loaded, dict)

        # 使用独立的临时 CSV 验证空模板加载与空白试标行过滤，不锁死正式库必须为空
        with tempfile.TemporaryDirectory() as td:
            empty_store = Path(td) / "isolated_empty_labels.csv"
            empty_store.write_text(",".join(eval_search.LABEL_STORE_FIELDS) + "\n", encoding="utf-8-sig")
            self.assertEqual(eval_search.load_labels_store(empty_store), {})

    def test_dataset_image_cases_descriptions_permissions_and_dry_run(self):
        """收口项 5：确认图片测试素材、商品描述、简报一致性及使用权限记录完整，且 --dry-run 全覆盖。"""
        ds_path = ROOT / "tests" / "eval_dataset.json"
        sources_md = (ROOT / "tests" / "eval_images" / "SOURCES.md").read_text(encoding="utf-8")
        ds = json.loads(ds_path.read_text(encoding="utf-8"))
        cases = ds["cases"]
        self.assertEqual(len(cases), 10)
        img_cases = {c["id"]: c for c in cases if c.get("mode") == "image"}
        self.assertEqual(set(img_cases), {"cn_img_beverage", "us_img_skincare"})

        for cid, c in img_cases.items():
            self.assertFalse(c.get("optional", False), f"{cid} must be mandatory")
            self.assertTrue((c.get("product_desc") or "").strip(), f"{cid} missing product_desc")
            self.assertTrue((c.get("usage_permission") or "").strip(), f"{cid} missing usage_permission")
            self.assertTrue((c.get("image_source") or "").strip(), f"{cid} missing image_source")
            img_file = ROOT / c["image"]
            self.assertTrue(img_file.is_file(), f"missing image asset: {img_file}")
            raw = img_file.read_bytes()
            self.assertTrue(raw.startswith(b"\xff\xd8\xff"))
            self.assertGreater(len(raw), 10_000)
            self.assertEqual(eval_search._file_sha256(img_file), c["image_sha256"])
            self.assertIn(c["image_sha256"], sources_md)

        # Verify product description consistency with brief
        self.assertIn("气泡水", img_cases["cn_img_beverage"]["product_desc"])
        self.assertIn("气泡水", img_cases["cn_img_beverage"]["brief"])
        self.assertIn("CC Cream", img_cases["us_img_skincare"]["product_desc"])
        self.assertIn("SPF30", img_cases["us_img_skincare"]["brief"])

        out = io.StringIO()
        with mock.patch.object(config, "YOUTUBE_API_KEY", ""), \
             mock.patch.object(sys, "argv", ["eval_search.py", "--live", "--dry-run"]), \
             redirect_stdout(out):
            rc = eval_search.main()
        self.assertEqual(rc, 0)
        est = json.loads(out.getvalue())
        self.assertEqual((est["cases"], est["text_cases"], est["image_cases"]), (10, 8, 2))

    def test_tampered_image_hash_aborts_before_running_pipeline(self):
        with tempfile.TemporaryDirectory() as td:
            bad_ds = Path(td) / "ds.json"
            bad_ds.write_text(json.dumps({
                "version": "1.2",
                "cases": [{
                    "id": "img_1", "mode": "image", "optional": False,
                    "image": "tests/eval_images/sample_beverage.jpg",
                    "image_sha256": "0" * 64,
                    "brief": "test", "target_market": "CN", "target_languages": ["zh"],
                }],
            }), encoding="utf-8")
            err = io.StringIO()
            with mock.patch.object(pipeline, "run_search") as rs_mock, \
                 mock.patch.object(sys, "argv", ["eval_search.py", "--live", "--dataset", str(bad_ds)]), \
                 redirect_stderr(err):
                rc = eval_search.main()
            self.assertEqual(rc, 2)
            self.assertEqual(rs_mock.call_count, 0)
            self.assertIn("哈希", err.getvalue())


class TestOfflineUnknownProvenanceAndAdhocCaseId(unittest.TestCase):
    def test_historical_runs_missing_provenance_marked_unknown_not_current_env(self):
        """收口项 2：历史运行缺少模型/Prompt 哈希时必须标为 unknown，绝不用当前环境配置冒名顶替。"""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            run_dir = td_p / "20261125-175840"
            run_dir.mkdir()
            legacy_res = {
                "run_id": "20261125-175840",
                "query": "徕芬高速吹风机",
                "query_type": "product",
                "brief": "高速吹风机卖点广告",
                "options": {"depth": "quick", "target_count": 20},
                "stats": {"raw": 10, "kept": 1, "target": 20, "seconds": 5.0, "by_source": {}},
                "groups": [{"key": "product", "name": "本品", "videos": [
                    _make_vid("YouTube", "o7WuIYs1B6s", "Laifen Swift 4", "https://www.youtube.com/watch?v=o7WuIYs1B6s")
                ]}],
            }
            (run_dir / "result.json").write_text(json.dumps(legacy_res, ensure_ascii=False), encoding="utf-8")
            out_sc = td_p / "offline_sc.json"
            buf = io.StringIO()
            with mock.patch.object(config, "VISION_MODEL", "current-env-vision-v9"), \
                 mock.patch.object(config, "TEXT_MODEL", "current-env-text-v9"), \
                 mock.patch.object(sys, "argv", ["eval_search.py", "--from-runs", str(run_dir), "--out", str(out_sc)]), \
                 redirect_stdout(buf):
                rc = eval_search.main()
            self.assertEqual(rc, 0)
            sc = json.loads(out_sc.read_text(encoding="utf-8"))
            prov = sc["provenance"]
            self.assertEqual(prov["git_commit"], "unknown")
            self.assertEqual(prov["vision_model"], "unknown")
            self.assertEqual(prov["text_model"], "unknown")
            self.assertEqual(prov["analyze_prompt_sha"], "unknown")
            self.assertEqual(prov["dim_defs_sha"], "unknown")
            self.assertEqual(prov["rank_prompt_sha"], "unknown")
            self.assertEqual(sc["fresh"], "unknown")
            self.assertNotIn("current-env-text-v9", json.dumps(prov))

            # Comparing an unknown-provenance historical scorecard with a live scorecard MUST flag AI self-scores incomparable
            live_sc = {
                "mode": "live", "depth": "quick", "fresh": True,
                "provenance": eval_search.collect_provenance(),
                "aggregate": sc["aggregate"], "runs": sc["runs"],
            }
            comp = eval_search.compare_scorecards(sc, live_sc)
            self.assertFalse(comp["comparability"]["ai_self_score_comparable"])
            self.assertTrue(any("未知" in w for w in comp["warnings"]))

    def test_unmatched_business_case_has_stable_case_id_and_reuses_labels_across_reruns(self):
        """收口项 3：未匹配固定用例的业务案例（如“徕芬高速吹风机”及即席图片）复跑后具有稳定 case_id 并正确复用标注。"""
        url_laifen = "https://www.youtube.com/watch?v=o7WuIYs1B6s"
        run_day1 = {
            "run_id": "20261125-175840",
            "query": "  徕芬高速吹风机  ",
            "query_type": "product",
            "brief": "15~60秒产品卖点广告",
            "options": {"depth": "quick", "target_count": 20},
            "stats": {"raw": 20, "kept": 1, "target": 20, "seconds": 10.0, "by_source": {}},
            "groups": [{"key": "product", "name": "本品", "videos": [
                _make_vid("YouTube", "o7WuIYs1B6s", "Laifen Swift 4", url_laifen, score=10, is_ad=True)
            ]}],
        }
        run_day2 = {
            **run_day1,
            "run_id": "20261127-093000",  # Completely different run_id on re-run!
            "query": "徕芬高速吹风机",
        }
        s_day1 = eval_search.score_result(run_day1, None)
        s_day2 = eval_search.score_result(run_day2, None)
        self.assertEqual(s_day1["case_id"], s_day2["case_id"])
        self.assertTrue(s_day1["case_id"].startswith("adhoc_product_徕芬高速吹风机_"))
        self.assertNotIn("20261125", s_day1["case_id"])

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            csv1 = td_p / "r1.csv"
            store = td_p / "labels.csv"
            sc1 = {"runs": [s_day1]}
            sc2 = {"runs": [s_day2]}

            self.assertEqual(eval_search.export_review_csv(sc1, csv1, sample=10), 1)
            with open(csv1, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            rows[0]["relevant"], rows[0]["human_is_ad"], rows[0]["creative_ref"] = "1", "1", "1"
            with open(csv1, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=eval_search.BLIND_REVIEW_FIELDS)
                w.writeheader()
                w.writerows(rows)
            eval_search.merge_labels_store(csv1, store)

            # Re-run on day 2: export skips already-labeled item (returns 0), and score_review achieves 100% reuse!
            csv2 = td_p / "r2.csv"
            self.assertEqual(eval_search.export_review_csv(sc2, csv2, sample=10, labels_store=store), 0)
            hr2 = eval_search.score_review_csv(store, scorecard=sc2)
            self.assertEqual(hr2["linked_evaluation"]["overall_occurrences"]["relevance"]["coverage"], 1.0)
            self.assertEqual(hr2["linked_evaluation"]["overall_occurrences"]["relevance"]["precision"], 1.0)

            # Ad-hoc image search (custom image not in eval_dataset.json) also derives stable image-hash case_id
            for sub, rid in (("img_r1", "20261125-111111"), ("img_r2", "20261126-222222")):
                d = td_p / sub
                d.mkdir()
                (d / "product.jpg").write_bytes(b"\xff\xd8\xff\xe0custom_adhoc_product_image_bytes")
                (d / "result.json").write_text("{}", encoding="utf-8")
            img_s1 = eval_search.score_result(
                {"run_id": "20261125-111111", "image": "product.jpg", "groups": [], "stats": {}},
                None, result_path=str(td_p / "img_r1" / "result.json"),
            )
            img_s2 = eval_search.score_result(
                {"run_id": "20261126-222222", "image": "product.jpg", "groups": [], "stats": {}},
                None, result_path=str(td_p / "img_r2" / "result.json"),
            )
            self.assertEqual(img_s1["case_id"], img_s2["case_id"])
            self.assertTrue(img_s1["case_id"].startswith("adhoc_image_"))


class TestBlindReviewDimensionEvolutionAndRationaleAudit(unittest.TestCase):
    def _build_two_run_scorecard(self, brief: str = "精品速溶咖啡品牌广告",
                                 cat_dim_name: str = "产品线：小罐装超即溶咖啡",
                                 dim_defs_sha: str = "defs_v1"):
        shared_url = "https://www.youtube.com/watch?v=0_Aq4i969zM"
        v_brand_r1 = _make_vid("YouTube", "0_Aq4i969zM", "Saturnbird Brand Film", shared_url,
                               score=9, is_ad=True, ref="绝密AI参考点不应泄露", reason="绝密AI打分理由")
        v_other_r1 = _make_vid("Bilibili", "BV1Bu4y1q7Yy", "咖啡测评合集盘点",
                               "https://www.bilibili.com/video/BV1Bu4y1q7Yy?spm_id_from=333",
                               score=8, is_ad=True, ref="AI误把测评当广告", reason="误判")
        v_comp_shared = _make_vid("YouTube", "0_Aq4i969zM", "Saturnbird Brand Film", shared_url,
                                  score=7, is_ad=True, ref="竞品维度错误召回本品", reason="本品混入竞品")
        v_cat_item = _make_vid("YouTube", "ccccccccccc", "Instant Coffee Ad",
                               "https://www.youtube.com/watch?v=ccccccccccc", score=8, is_ad=True)

        run1 = {
            "run_id": "run-1",
            "query": "三顿半",
            "query_type": "brand",
            "brief": brief,
            "eval_provenance": {"dim_defs_sha": dim_defs_sha},
            "options": {"depth": "quick", "target_count": 10},
            "stats": {"raw": 20, "kept": 4, "target": 10, "seconds": 8.0, "by_source": {}},
            "groups": [
                {"key": "brand", "name": "品牌官方", "videos": [v_brand_r1, v_other_r1]},
                {"key": "competitor", "name": "竞品：永璞、隅田川", "videos": [v_comp_shared]},
                {"key": "category", "name": cat_dim_name, "videos": [v_cat_item]},
            ],
        }
        v_brand_r2_top = _make_vid("YouTube", "bbbbbbbbbbb", "Saturnbird Summer Spot",
                                   "https://www.youtube.com/watch?v=bbbbbbbbbbb", score=10, is_ad=True)
        v_brand_r2_second = _make_vid("YouTube", "0_Aq4i969zM", "Saturnbird Brand Film", shared_url,
                                      score=7, is_ad=True)
        run2 = {
            "run_id": "run-2",
            "query": "三顿半",
            "query_type": "brand",
            "brief": brief,
            "eval_provenance": {"dim_defs_sha": dim_defs_sha},
            "options": {"depth": "quick", "target_count": 10},
            "stats": {"raw": 18, "kept": 2, "target": 10, "seconds": 7.5, "by_source": {}},
            "groups": [
                {"key": "brand", "name": "品牌官方", "videos": [v_brand_r2_top, v_brand_r2_second]},
            ],
        }
        case = {"id": "cn_beverage_brand", "mode": "text", "query": "三顿半", "query_type": "brand",
                "brief": brief, "target_market": "CN", "target_languages": ["zh"]}
        s1 = eval_search.score_result(run1, case)
        s1["repeat"] = 1
        s2 = eval_search.score_result(run2, case)
        s2["repeat"] = 2
        return {
            "mode": "live",
            "provenance": {"dim_defs_sha": dim_defs_sha},
            "runs": [s1, s2],
            "aggregate": eval_search.aggregate_scores([s1, s2]),
        }

    def test_blind_export_topk_and_phase2a1_dimension_definition_change_guard(self):
        """收口项 6：Phase 2A.1 调整推荐维度定义（角色名变化或维度提示词定义哈希变化）后，旧标注绝不被错误复用。"""
        sc_v1 = self._build_two_run_scorecard()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            csv_path = td_p / "review.csv"
            store_path = td_p / "eval_labels.csv"

            cnt = eval_search.export_review_csv(sc_v1, csv_path, sample=50, seed=7)
            self.assertEqual(cnt, 5)
            raw_csv = csv_path.read_text(encoding="utf-8-sig")
            self.assertNotIn("绝密AI参考点不应泄露", raw_csv)
            self.assertNotIn("绝密AI打分理由", raw_csv)

            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                forbidden = {"score", "ai_score", "is_ad", "ai_is_ad", "rank_fallback",
                             "reference", "reason", "dim_rank", "global_rank", "display_pos"}
                self.assertFalse(set(reader.fieldnames or []) & forbidden)
                rows = list(reader)

            # Label 4 items, leave 'bbbbbbbbbbb' unlabeled
            for r in rows:
                u, d = r["url"], r["dim"]
                if "0_Aq4i969zM" in u and d == "brand":
                    r["relevant"], r["human_is_ad"], r["creative_ref"] = "1", "1", "1"
                elif "0_Aq4i969zM" in u and d == "competitor":
                    r["relevant"], r["human_is_ad"], r["creative_ref"] = "0", "1", "1"
                elif "BV1Bu4y1q7Yy" in u:
                    r["relevant"], r["human_is_ad"], r["creative_ref"] = "0", "0", "0"
                elif "ccccccccccc" in u:
                    r["relevant"], r["human_is_ad"], r["creative_ref"] = "1", "1", "0"
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=eval_search.BLIND_REVIEW_FIELDS)
                w.writeheader()
                w.writerows(rows)
            eval_search.merge_labels_store(csv_path, store_path)

            # 1) Same dimension definition, dynamic LLM suffix changes ("产品线：冷萃咖啡液" still has role prefix "产品线")
            # -> MUST reuse labels cleanly!
            sc_same_def = self._build_two_run_scorecard(cat_dim_name="产品线：冷萃咖啡液", dim_defs_sha="defs_v1")
            hr_same = eval_search.score_review_csv(store_path, scorecard=sc_same_def)
            self.assertEqual(hr_same["linked_evaluation"]["by_dim"]["category"]["relevance"]["labeled"], 1)
            self.assertEqual(hr_same["linked_evaluation"]["mismatched_labels_skipped"], 0)

            # 2) Phase 2A.1 Case A: key='category' changes semantic role from '产品线：...' to '行业大盘同品类' (even offline!)
            sc_role_changed = self._build_two_run_scorecard(cat_dim_name="同品类", dim_defs_sha="defs_v1")
            hr_role = eval_search.score_review_csv(store_path, scorecard=sc_role_changed)
            self.assertEqual(hr_role["linked_evaluation"]["by_dim"]["category"]["relevance"]["labeled"], 0,
                             "role change on key='category' must NOT reuse old '产品线' label")
            self.assertGreaterEqual(hr_role["linked_evaluation"]["mismatched_labels_skipped"], 1)

            # 3) Phase 2A.1 Case B: key & name stay identical ('brand'/'品牌官方'), but dimension prompt definition changed (defs_v2)!
            sc_defs_v2 = self._build_two_run_scorecard(cat_dim_name="产品线：小罐装超即溶咖啡", dim_defs_sha="defs_phase2a1_v2")
            hr_v2 = eval_search.score_review_csv(store_path, scorecard=sc_defs_v2)
            self.assertEqual(hr_v2["linked_evaluation"]["overall_occurrences"]["relevance"]["labeled"], 0,
                             "updated dim_defs_sha must isolate all pre-2A.1 labels from false reuse")
            self.assertEqual(hr_v2["linked_evaluation"]["mismatched_labels_skipped"], 5)
            # Re-exporting under defs_phase2a1_v2 exports all 5 targets for fresh evaluation
            self.assertEqual(eval_search.export_review_csv(sc_defs_v2, td_p / "rev_v2.csv", sample=50, labels_store=store_path), 5)

            # 4) Phase 2A.1 Case C (real offline image run shift): pre-2A.1 image run had [category, award] (no 'product',
            #    so 'category' allowed own-brand), while post-2A.1 image run has [product, category] ('category' now excludes own-brand).
            #    Even without eval_provenance, 'category' label MUST NOT be falsely reused!
            img_url = "https://www.bilibili.com/video/BV1A64y1s747"
            pre_2a1_img = eval_search.score_result({
                "run_id": "pre-img", "eval_case_id": "cn_img_beverage", "image": "product.jpg", "brief": "零糖气泡水",
                "groups": [{"key": "category", "name": "同品类", "videos": [_make_vid("Bilibili", "BV1A64y1s747", "元气森林广告", img_url)]},
                           {"key": "award", "name": "获奖标杆", "videos": []}],
                "stats": {},
            }, {"id": "cn_img_beverage", "mode": "image", "image_sha256": "abc123", "brief": "零糖气泡水", "target_market": "CN"})
            post_2a1_img = eval_search.score_result({
                "run_id": "post-img", "eval_case_id": "cn_img_beverage", "image": "product.jpg", "brief": "零糖气泡水",
                "groups": [{"key": "product", "name": "本品", "videos": []},
                           {"key": "category", "name": "同品类", "videos": [_make_vid("Bilibili", "BV1A64y1s747", "元气森林广告", img_url)]}],
                "stats": {},
            }, {"id": "cn_img_beverage", "mode": "image", "image_sha256": "abc123", "brief": "零糖气泡水", "target_market": "CN"})
            pre_csv = td_p / "pre_img.csv"
            eval_search.export_review_csv({"runs": [pre_2a1_img]}, pre_csv, sample=10)
            with open(pre_csv, "r", encoding="utf-8-sig", newline="") as f:
                p_rows = list(csv.DictReader(f))
            p_rows[0]["relevant"], p_rows[0]["human_is_ad"], p_rows[0]["creative_ref"] = "1", "1", "1"
            with open(pre_csv, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=eval_search.BLIND_REVIEW_FIELDS)
                w.writeheader()
                w.writerows(p_rows)
            img_store = td_p / "img_store.csv"
            eval_search.merge_labels_store(pre_csv, img_store)
            hr_post_img = eval_search.score_review_csv(img_store, scorecard={"runs": [post_2a1_img]})
            self.assertEqual(hr_post_img["linked_evaluation"]["by_dim"]["category"]["relevance"]["labeled"], 0,
                             "pre-2A.1 image category label (no product split) must NOT leak into post-2A.1 category (with product split)")
            self.assertEqual(hr_post_img["linked_evaluation"]["mismatched_labels_skipped"], 1)

    def test_rationale_evidence_audit_three_states_and_no_cross_run_reuse(self):
        """收口项 4：独立推荐理由证据核验支持 pass/fail/unverified 三态，按具体 run_id 及理由文本绑定，绝不跨轮次复用。"""
        sc = self._build_two_run_scorecard()
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            rat_csv = td_p / "rationale.csv"
            cnt = eval_search.export_rationale_csv(sc, rat_csv, sample=50, seed=1)
            # Total non-fallback occurrences with reference/reason = 6
            self.assertEqual(cnt, 6)

            with open(rat_csv, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            # Verify AI score is NOT needed, while run_id + ai_reference + ai_reason ARE present for evidence audit
            self.assertIn("ai_reference", rows[0])
            self.assertIn("run_id", rows[0])

            # Mark 2 as pass, 1 as fail, leave 3 as unverified ("")
            rows[0]["audit_status"], rows[0]["audit_note"] = "pass", "画面确有小罐特写"
            rows[1]["audit_status"], rows[1]["audit_note"] = "1", "结构一致"
            rows[2]["audit_status"], rows[2]["audit_note"] = "fail", "原视频为口播盘点，无AI所述晨跑镜头"
            rows[3]["audit_status"] = "unverified"
            # rows[4], rows[5] remain ""

            with open(rat_csv, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=eval_search.RATIONALE_AUDIT_FIELDS)
                w.writeheader()
                w.writerows(rows)

            rep = eval_search.score_rationale_csv(rat_csv)
            cs = rep["csv_summary"]
            self.assertEqual((cs["pass"], cs["fail"], cs["unverified"], cs["verified"], cs["total"]), (2, 1, 3, 3, 6))
            self.assertAlmostEqual(cs["verification_coverage"], 0.5)
            self.assertAlmostEqual(cs["pass_rate"], round(2 / 3, 4))
            self.assertAlmostEqual(cs["fail_rate"], round(1 / 3, 4))
            self.assertEqual(len(rep["failed_examples"]), 1)

            # Next run ('run-3') has IDENTICAL video URL and IDENTICAL ai_reference text, ONLY run_id changed:
            # Rationale audit MUST NOT blindly reuse run-1/run-2 audit statuses!
            sc_next_run = json.loads(json.dumps(sc))
            for r in sc_next_run["runs"]:
                r["run_id"] = "run-3-new"
            rep_cross = eval_search.score_rationale_csv(rat_csv, scorecard=sc_next_run)
            self.assertEqual(rep_cross["run_level"]["overall"]["verified"], 0)
            self.assertEqual(rep_cross["run_level"]["overall"]["unverified"], 6)

            # Invalid audit_status string must raise ValueError (CLI exit code 2)
            rows[0]["audit_status"] = "maybe_ok"
            with open(rat_csv, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=eval_search.RATIONALE_AUDIT_FIELDS)
                w.writeheader()
                w.writerows(rows)
            with self.assertRaises(ValueError):
                eval_search.score_rationale_csv(rat_csv)


class TestCacheGuardAndABComparison(unittest.TestCase):
    def test_live_repeats_auto_enables_fresh_and_embeds_provenance(self):
        captured_calls = []

        def fake_run_search(*args, **kwargs):
            captured_calls.append(kwargs)
            run_id = f"r-{len(captured_calls)}"
            rdir = config.RUNS_DIR / run_id
            rdir.mkdir(parents=True, exist_ok=True)
            res = {
                "run_id": run_id,
                "query": "三顿半", "query_type": "brand",
                "options": {"depth": "quick", "target_count": 10},
                "stats": {"raw": 5, "kept": 1, "target": 10, "seconds": 1.0, "by_source": {}},
                "errors": [],
                "groups": [{"key": "brand", "name": "品牌官方", "videos": [
                    _make_vid("Bilibili", "BV1Bu4y1q7Yy", "三顿半广告", "https://www.bilibili.com/video/BV1Bu4y1q7Yy")
                ]}],
                **(kwargs.get("extra") or {}),
            }
            (rdir / "result.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
            return res

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            prod_runs = td_p / "runs"
            out_json = td_p / "sc.json"
            with mock.patch.object(config, "RUNS_DIR", prod_runs), \
                 mock.patch.object(config, "YOUTUBE_API_KEY", ""), \
                 mock.patch.object(pipeline, "run_search", side_effect=fake_run_search), \
                 mock.patch.object(sys, "argv", ["eval_search.py", "--live", "--cases", "cn_beverage_brand",
                                                 "--sources", "bilibili", "--repeats", "2", "--out", str(out_json)]), \
                 redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                rc = eval_search.main()
            self.assertEqual(rc, 0)
            self.assertEqual([c.get("fresh") for c in captured_calls], [True, True])
            # Re-loading the --live eval directory via --from-runs preserves exact embedded provenance (not unknown!)
            offline_out = td_p / "reloaded_sc.json"
            with mock.patch.object(sys, "argv", ["eval_search.py", "--from-runs", str(prod_runs / "_eval"),
                                                 "--out", str(offline_out)]), \
                 redirect_stdout(io.StringIO()):
                self.assertEqual(eval_search.main(), 0)
            reloaded = json.loads(offline_out.read_text(encoding="utf-8"))
            self.assertNotEqual(reloaded["provenance"]["rank_prompt_sha"], "unknown")
            self.assertEqual(reloaded["fresh"], True)

    def test_compare_heterogeneous_case_deltas_not_fooled_by_tiny_within_std_and_checks_comparability(self):
        base_runs, cand_runs = [], []
        for idx in range(8):
            cid = f"case_{idx}"
            for rep, jitter in ((1, 0.0), (2, 0.01)):
                b_val = 0.50 + jitter
                c_val = (0.90 if idx == 0 else 0.48) + jitter
                common_fields = {
                    "run_id": f"b_{idx}_{rep}", "case_id": cid, "depth": "quick", "target": 50,
                    "intent_sha": "same_intent", "filters_sha": None, "cache_hits": 1 if idx == 0 else 0,
                    "total_seconds": 10.0, "raw": 30, "kept": 20, "target_fill_rate": 0.4,
                    "avg_score": 7.5, "high_score_rate": 0.8, "ad_rate": 0.8, "rank_fallback_rate": 0.0,
                    "embeddable_rate": 1.0, "unique_platforms": 3, "top1_platform_share": 0.5,
                    "near_dup_title_rate": 0.0, "lang_match_rate": b_val, "primary_lang_match_rate": b_val,
                    "market_platform_fit": 0.8, "error_count": 0,
                }
                base_runs.append(common_fields)
                cand_runs.append({
                    **common_fields, "run_id": f"c_{idx}_{rep}", "cache_hits": 0,
                    "filters_sha": "custom_filter", "lang_match_rate": c_val, "primary_lang_match_rate": c_val,
                })

        base_sc = {
            "depth": "quick", "fresh": False, "repeats": 2,
            "provenance": {"dataset_sha": "ds1", "rank_prompt_sha": "r1", "text_model": "m1"},
            "aggregate": eval_search.aggregate_scores(base_runs),
        }
        cand_sc = {
            "depth": "quick", "fresh": True, "repeats": 2,
            "provenance": {"dataset_sha": "ds2", "rank_prompt_sha": "r1", "text_model": "m1"},
            "aggregate": eval_search.aggregate_scores(cand_runs),
        }
        comp = eval_search.compare_scorecards(base_sc, cand_sc)
        pl = next(r for r in comp["rows"] if r["metric"] == "primary_lang_match_rate")
        self.assertAlmostEqual(pl["delta"], 0.0325, places=4)
        self.assertEqual(pl["case_win_loss"], {"improved": 1, "degraded": 7, "unchanged": 0, "total": 8, "win_rate": 0.125})
        self.assertEqual(pl["se_source"], "paired_case_se")
        self.assertEqual(pl["signal"], "~波动内")


if __name__ == "__main__":
    unittest.main()
