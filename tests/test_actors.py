"""Unit tests for the actor abstraction (pure functions — no network/Mongo).

Run: python -m unittest discover -s tests   (or: python -m pytest tests)
"""

import unittest

from sourcing import actors


class ResolvePath(unittest.TestCase):
    def test_flat(self):
        self.assertEqual(actors.resolve_path({"a": 1}, "a"), 1)

    def test_nested(self):
        self.assertEqual(actors.resolve_path({"author": {"username": "x"}}, "author.username"), "x")

    def test_missing(self):
        self.assertIsNone(actors.resolve_path({"a": 1}, "b"))
        self.assertIsNone(actors.resolve_path({"a": {"b": 1}}, "a.c"))

    def test_non_dict_segment(self):
        self.assertIsNone(actors.resolve_path({"a": 5}, "a.b"))


class FirstPresent(unittest.TestCase):
    def test_single_path(self):
        self.assertEqual(actors.first_present({"v": 7}, "v"), 7)

    def test_candidate_list_first_wins(self):
        self.assertEqual(actors.first_present({"b": 2}, ["a", "b", "c"]), 2)

    def test_skips_empty_and_none(self):
        self.assertEqual(actors.first_present({"a": "", "b": None, "c": "x"}, ["a", "b", "c"]), "x")

    def test_zero_is_present(self):
        # 0 / False are real values, not "empty"
        self.assertEqual(actors.first_present({"views": 0}, ["views"]), 0)

    def test_none_paths(self):
        self.assertIsNone(actors.first_present({"a": 1}, None))


class Templating(unittest.TestCase):
    def test_per_query_is_not_batch(self):
        self.assertFalse(actors.template_is_batch({"hashtag": "{query}", "max_items": 200}))

    def test_batch_detected(self):
        self.assertTrue(actors.template_is_batch({"username": "{queries}"}))

    def test_batch_detected_nested(self):
        self.assertTrue(actors.template_is_batch({"opts": {"list": ["{queries}"]}}))

    def test_build_per_query(self):
        tmpl = {"hashtag": "{query}", "scrape_type": "recent", "max_items": 200}
        self.assertEqual(
            actors.build_run_input(tmpl, query="bollywood"),
            {"hashtag": "bollywood", "scrape_type": "recent", "max_items": 200},
        )

    def test_build_query_inside_string(self):
        tmpl = {"directUrls": ["https://instagram.com/{query}/"]}
        self.assertEqual(
            actors.build_run_input(tmpl, query="nasa"),
            {"directUrls": ["https://instagram.com/nasa/"]},
        )

    def test_build_batch_injects_list(self):
        tmpl = {"username": "{queries}", "resultsLimit": 30}
        self.assertEqual(
            actors.build_run_input(tmpl, queries=["a", "b"]),
            {"username": ["a", "b"], "resultsLimit": 30},
        )

    def test_static_values_untouched(self):
        tmpl = {"scrape_type": "recent", "max_items": 200}
        self.assertEqual(actors.build_run_input(tmpl, query="x"), tmpl)


class Timestamp(unittest.TestCase):
    def test_epoch_int(self):
        # 1716390000 = 2024-05-22T15:00:00Z
        self.assertTrue(actors.normalize_timestamp(1716390000).startswith("2024-05-22T15:00:00"))

    def test_epoch_numeric_string(self):
        self.assertTrue(actors.normalize_timestamp("1716390000").startswith("2024-05-22"))

    def test_iso_with_z(self):
        self.assertEqual(
            actors.normalize_timestamp("2024-05-22T15:00:00Z"),
            "2024-05-22T15:00:00+00:00",
        )

    def test_rfc2822(self):
        # Pinterest's created_at format
        self.assertEqual(
            actors.normalize_timestamp("Sun, 14 Jun 2026 23:39:05 +0000"),
            "2026-06-14T23:39:05+00:00",
        )

    def test_empty(self):
        self.assertEqual(actors.normalize_timestamp(None), "")
        self.assertEqual(actors.normalize_timestamp(""), "")


class NormalizeItem(unittest.TestCase):
    def test_hashtag_actor_shape(self):
        item = {
            "shortcode": "ABC123",
            "video_url": "https://cdn/v.mp4",
            "play_count": "12345",
            "author": {"username": "creator"},
            "taken_at_timestamp": 1716390000,
            "media_type": 2,
        }
        fm = actors.merge_field_map({})  # defaults cover this actor
        r = actors.normalize_item(item, fm)
        self.assertEqual(r["shortcode"], "ABC123")
        self.assertEqual(r["video_url"], "https://cdn/v.mp4")
        self.assertEqual(r["views"], 12345)          # coerced to int
        self.assertEqual(r["author"], "creator")     # nested path
        self.assertTrue(r["post_timestamp"].startswith("2024-05-22"))
        self.assertEqual(r["url"], "https://www.instagram.com/reel/ABC123/")  # derived

    def test_profile_actor_shape_via_override(self):
        item = {
            "shortCode": "XYZ",
            "videoUrl": "https://cdn/r.mp4",
            "videoViewCount": 999,
            "ownerUsername": "someprofile",
            "timestamp": "2024-01-02T03:04:05Z",
            "videoDuration": "12.5",
        }
        actor = {
            "field_map": {
                "shortcode": "shortCode", "video_url": "videoUrl", "views": "videoViewCount",
                "author": "ownerUsername", "post_timestamp": "timestamp", "duration_secs": "videoDuration",
            }
        }
        r = actors.normalize_item(item, actors.merge_field_map(actor))
        self.assertEqual(r["shortcode"], "XYZ")
        self.assertEqual(r["video_url"], "https://cdn/r.mp4")
        self.assertEqual(r["views"], 999)
        self.assertEqual(r["author"], "someprofile")
        self.assertEqual(r["duration_secs"], 12.5)   # coerced to float

    def test_missing_shortcode_is_none(self):
        r = actors.normalize_item({"video_url": "u"}, actors.merge_field_map({}))
        self.assertIsNone(r["shortcode"])
        self.assertIsNone(r["url"])  # no shortcode -> url not derived, stays None


class IsAfter(unittest.TestCase):
    def test_newer(self):
        self.assertTrue(actors.is_after("2026-06-15T00:00:00+00:00", "2026-06-14T00:00:00+00:00"))

    def test_older(self):
        self.assertFalse(actors.is_after("2026-06-13T00:00:00+00:00", "2026-06-14T00:00:00+00:00"))

    def test_equal_is_not_after(self):
        self.assertFalse(actors.is_after("2026-06-14T00:00:00+00:00", "2026-06-14T00:00:00+00:00"))

    def test_no_checkpoint_is_after(self):
        # first run: no watermark yet -> everything counts as new
        self.assertTrue(actors.is_after("2026-06-14T00:00:00+00:00", None))
        self.assertTrue(actors.is_after("2026-06-14T00:00:00+00:00", ""))

    def test_bad_ts_is_after(self):
        # never skip a post on unparseable timestamp data
        self.assertTrue(actors.is_after("", "2026-06-14T00:00:00+00:00"))
        self.assertTrue(actors.is_after("garbage", "2026-06-14T00:00:00+00:00"))

    def test_naive_aware_mismatch(self):
        self.assertTrue(actors.is_after("2026-06-15T00:00:00", "2026-06-14T00:00:00+00:00"))


class Filters(unittest.TestCase):
    def test_require_field_present(self):
        ok, reason = actors.passes_filters({"video_url": "u"}, {"require_fields": ["video_url"]})
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_require_field_missing(self):
        ok, reason = actors.passes_filters({"video_url": ""}, {"require_fields": ["video_url"]})
        self.assertFalse(ok)
        self.assertEqual(reason, "missing:video_url")

    def test_min_views(self):
        self.assertFalse(actors.passes_filters({"views": 50}, {"min_views": 100})[0])
        self.assertTrue(actors.passes_filters({"views": 200}, {"min_views": 100})[0])

    def test_min_views_none_fails_when_threshold_set(self):
        self.assertFalse(actors.passes_filters({"views": None}, {"min_views": 1})[0])

    def test_no_filters_passes(self):
        self.assertTrue(actors.passes_filters({}, {})[0])

    def test_min_width(self):
        self.assertTrue(actors.passes_filters({"width": 720, "height": 1280}, {"min_width": 640})[0])
        ok, reason = actors.passes_filters({"width": 480, "height": 640}, {"min_width": 640})
        self.assertFalse(ok); self.assertEqual(reason, "low_res")

    def test_min_aspect_vertical(self):
        # 720x1280 = 1.78 (9:16) passes; 1280x720 landscape and 720x900 (4:5) fail
        self.assertTrue(actors.passes_filters({"width": 720, "height": 1280}, {"min_aspect": 1.6})[0])
        self.assertFalse(actors.passes_filters({"width": 1280, "height": 720}, {"min_aspect": 1.6})[0])
        self.assertFalse(actors.passes_filters({"width": 720, "height": 900}, {"min_aspect": 1.6})[0])

    def test_missing_dims_fail_res_filters(self):
        self.assertFalse(actors.passes_filters({}, {"min_width": 640})[0])
        self.assertFalse(actors.passes_filters({}, {"min_aspect": 1.6})[0])


if __name__ == "__main__":
    unittest.main()
