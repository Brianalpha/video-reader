import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import read
import source


class Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for k in ["JOBS", "CACHE"]:
            pp = patch.object(read, k, self.root / k)
            pp.start()
            self.addCleanup(pp.stop)
        read.sweep(False)

    def cli(self, *params):
        log = io.StringIO()
        with patch.object(sys, "argv", ["read.py", *params]), redirect_stdout(log):
            read.main()
        return log.getvalue()

    def test_failure_cleanup(self):
        def fail(url, tmp, args):
            (tmp / "test.mp4").write_bytes(b"abcd")
            raise RuntimeError("test")

        with patch.object(read, "perform", fail), self.assertRaises(RuntimeError):
            self.cli("https://example.org/clip")
        self.assertEqual(list(read.JOBS.iterdir()), [])
        self.assertEqual(list(read.CACHE.iterdir()), [])

    def test_sidecar_cache(self):
        f = self.root / "原片.mp4"
        f.write_bytes(b"untouched")
        sub = f.with_suffix(".vtt")
        sub.write_text(
            "WEBVTT\n\n00:00:00.000 --> 00:00:05.000\n字幕优先\n", encoding="utf8"
        )
        with patch.object(read, "transcribe", side_effect=AssertionError()):
            self.assertIn("字幕优先", self.cli(str(f)))
            self.assertIn("文本缓存", self.cli(str(f), "--find", "字幕"))
            self.assertNotIn("文本缓存", self.cli(str(f), "--no-cache"))
            self.assertIn("没有匹配", self.cli(str(f), "--find", "不存在"))
        self.assertEqual(list(read.JOBS.iterdir()), [])
        self.cli("--purge")
        self.assertEqual(list(read.CACHE.iterdir()), [])
        self.assertEqual(f.read_bytes(), b"untouched")

    def test_cleanup_expired(self):
        job = read.JOBS / "job-old"
        job.mkdir()
        (job / "test").write_text("temp")
        other = read.JOBS / "user"
        other.mkdir()
        fresh = read.JOBS / "job-fresh"
        fresh.mkdir()
        f = read.key("https://example.org/a")
        read.remember(f, {"sampled": True})
        for obj in [job, f, other]:
            os.utime(obj, (1, 1))
        read.sweep(False)
        self.assertTrue(other.exists() and fresh.exists())
        self.assertFalse(job.exists() or f.exists())

    def test_captions(self):
        self.assertEqual(
            source.decode(
                '{"utterances":[{"start_time":0,"end_time":1000,"text":"test"}]}'
            ),
            [[0, 1, "test"]],
        )
        self.assertEqual(
            source.decode(
                '{"events":[{"tStartMs":0,"dDurationMs":2000,"segs":[{"utf8":"你好"}]}]}'
            )[0][2],
            "你好",
        )
        self.assertEqual(
            source.decode('{"body":[{"from":1,"to":3,"content":"你好"}]}')[0][1], 3
        )
        self.assertEqual(
            source.select_subs(
                [
                    {
                        "zh": [
                            {
                                "ext": "srt",
                                "data": "1\n00:00:00,000 --> 00:00:01,000\n短",
                            }
                        ]
                    }
                ],
                {},
                120,
            ),
            [],
        )

    def test_urls(self):
        self.assertEqual(
            source.canonical(r"复制 https\://v.douyin.com/Abc_1/ 。"),
            "https://v.douyin.com/Abc_1/",
        )
        self.assertEqual(
            source.canonical(
                r"https://www.douyin.com/user/self?x=1\&modal_id=1234567890123456789"
            ),
            "https://www.douyin.com/video/1234567890123456789",
        )

    def test_preview_not_full(self):
        url = "https://example.org/clip"
        read.remember(read.key(url), {"sampled": True})
        with (
            patch.object(read, "perform", side_effect=RuntimeError("no full cache")),
            self.assertRaisesRegex(RuntimeError, "no full"),
        ):
            self.cli(url)

    def test_long_default_and_page(self):
        url = "https://example.org/talk"
        rows = [[i * 10, i * 10 + 10, "完整正文" * 20 + str(i)] for i in range(180)]
        info = {"title": "lecture", "seconds": 1800, "author": "test", "chapters": []}
        read.remember(
            read.key(url), {"rows": rows, "info": info, "method": "本地语音转写"}
        )
        out = self.cli(url, "--stream")
        self.assertTrue(all(t in out for a, b, t in rows))
        self.assertNotIn("节选", out)
        self.assertIn("片段 5/5", self.cli(url, "--part", "5", "40"))
        self.assertIn(rows[-1][-1], self.cli(url, "--part", "5", "40"))

    def test_cache_ttl_and_no_refresh_on_access(self):
        import storage

        url = "https://example.org/watch"
        key = read.key(url)
        staged = self.root / "original.mp4"
        staged.write_bytes(b"video")
        with patch.object(storage, "tracks", return_value="video"):
            target, _ = storage.store_media(key, staged, {"title": "v"})
        timestamp = target.stat().st_mtime_ns
        self.assertEqual(storage.pick(key, True)[0], target)
        self.assertIsNone(storage.pick(key, False))
        self.assertEqual(timestamp, target.stat().st_mtime_ns)
        extra = key.with_suffix(".layout-26000.jpg")
        extra.write_bytes(b"test")
        foreign = read.CACHE / "keep.mp4"
        foreign.write_bytes(b"leave alone")
        for f in [target, extra]:
            os.utime(f, (1, 1))
        self.assertIsNone(storage.pick(key, True))
        read.sweep(False)
        self.assertFalse(target.exists() or extra.exists())
        self.assertTrue(foreign.exists())
        read.sweep(True)
        self.assertEqual(list(read.CACHE.iterdir()), [foreign])

    def test_auto_review_and_layout(self):
        import numpy as np

        import visual

        self.assertEqual(visual.cues([[0, 10, "大家看一下这张图表"]])[0][1], "layout")
        path = self.root / "local.mp4"
        path.write_bytes(b"example")
        with (
            patch.object(
                visual, "frame", return_value=np.zeros((128, 256, 3), dtype=np.uint8)
            ) as grab,
            patch("rapidocr_onnxruntime.RapidOCR") as engine,
        ):
            engine.return_value.return_value = ([(None, "正确命令", 0.99)], None)
            base = read.key(str(path))
            self.assertFalse(visual.review(path, [1], "auto", base)[1])
            self.assertTrue(visual.review(path, [1], "layout", base)[1])
            engine.return_value.return_value = ([(None, "不清晰的命令", 0.72)], None)
            self.assertTrue(visual.review(path, [2], "auto", base)[1])
            engine.return_value.return_value = ([], None)
            a = visual.review(path, [3], "text", base)
            self.assertTrue(a[1])
            self.assertEqual(a, visual.review(path, [3], "text", base))
            self.assertEqual(grab.call_count, 4)

    def test_media_reuse_from_alias(self):
        import storage

        url = "https://www.douyin.com/video/1234567890123456789"
        short = "https://v.douyin.com/Abc/"
        key = read.key(url)
        read.remember(read.key(short).with_suffix(".alias"), url)
        f = self.root / "stage.mp4"
        f.write_bytes(b"video")
        with patch.object(storage, "tracks", return_value="video"):
            storage.store_media(
                key, f, {"title": "test", "seconds": 10, "chapters": []}
            )
        with (
            patch.object(read, "douyin", side_effect=AssertionError()),
            patch.object(read, "resolve", side_effect=AssertionError()),
            patch.object(read, "review", return_value=([[1, 2, "图像"]], [])),
        ):
            for u in (short, url):
                self.assertIn(
                    "媒体缓存", self.cli(u, "--review", "layout", "--at", "1")
                )

    def test_token_alignment(self):
        from visual import locate

        doc = {
            "rows": [[1.0, 14.2, "这个命令是 Z code"], [14.2, 25, "然后运行"]],
            "timing": {"1.0": [[6, 7, 8.0], [8, 12, 8.4]]},
        }
        self.assertEqual(locate(doc, "Zcode"), [(8.2, "词元")])
        self.assertEqual(locate(doc, "code 然后")[0][1], "段内估算")
        with self.assertRaises(ValueError):
            locate(doc, "没有")

    def test_lru_order_does_not_extend_ttl(self):
        import time

        import storage

        a = read.key("a://1")
        b = read.key("b://2")
        old = read.key("c://3")
        for i, p in enumerate([a, b, old]):
            p.write_bytes(b"test")
            t = time.time() - 200 + i
            os.utime(p, (t, t))
        os.utime(old, (1, 1))
        timestamp = a.stat().st_mtime_ns
        with storage.lease(a):
            pass
        storage.cleanup(read.CACHE, False, limit=8)
        self.assertFalse(old.exists())
        self.assertTrue(b.exists())
        storage.cleanup(read.CACHE, False, limit=4)
        self.assertFalse(b.exists())
        self.assertEqual(a.stat().st_mtime_ns, timestamp)

    def test_oversize_preserves_small_transcript(self):
        import storage

        p = read.key("a://1")
        p.write_bytes(b"txt")
        v = p.with_suffix(".video")
        v.write_bytes(b"x" * 1000)
        v.with_suffix(".video.info").write_text("ok")
        storage.cleanup(read.CACHE, False, limit=100)
        self.assertTrue(p.exists())
        self.assertFalse(v.exists())
        self.assertLessEqual(storage.stats(read.CACHE)["bytes"], 100)

    def test_busy_entry(self):
        import storage

        p = read.key("a://1")
        p.write_bytes(b"important")
        with storage.lease(p):
            storage.cleanup(read.CACHE, True)
            self.assertTrue(p.exists())
        storage.cleanup(read.CACHE, True)
        self.assertFalse(p.exists())

    def test_motion_avoids_cuts_fades_and_duplicates(self):
        from unittest.mock import MagicMock

        import cv2
        import numpy as np

        import visual

        base = np.zeros((120, 192, 3), dtype=np.uint8)
        base[::4, :] = (20, 150, 50)
        second = base.copy()
        second[:, 70:90] = 200
        cut = base.copy()
        cut[:] = (20, 20, 220)
        cut[::8, :] = 180
        cap = MagicMock()
        cap.read.side_effect = [
            (True, i) for i in (np.zeros_like(base), base, second, second, cut)
        ]
        cap.get.side_effect = [1000, 2000, 3000, 4000, 5000]
        with patch.object(cv2, "VideoCapture", return_value=cap):
            samples = visual.shortlist(self.root / "video", 3, 10, "motion")
        self.assertEqual([s[1] for s in samples], [2, 3])

    def test_direct_vision_skips_ocr(self):
        import numpy as np

        import visual

        p = self.root / "scene.mp4"
        p.write_bytes(b"x")
        with (
            patch.object(
                visual, "frame", return_value=np.zeros((120, 160, 3), dtype=np.uint8)
            ),
            patch("rapidocr_onnxruntime.RapidOCR", side_effect=AssertionError()),
        ):
            _, files = visual.review(p, [1], "layout", read.key(str(p)))
            self.assertTrue(Path(files[0]).is_file())

    def test_sparse_captions_and_code(self):
        thin = "1\n00:00:00,000 --> 00:00:01,000\n片头\n\n2\n00:09:59,000 --> 00:10:00,000\n片尾"
        self.assertEqual(
            source.select_subs([{"zh": [{"data": thin, "ext": "srt"}]}], {}, 600), []
        )
        self.assertFalse(
            source.usable_subs([[0, 210, "开场" * 100], [400, 600, "后半" * 100]], 600)
        )
        self.assertFalse(source.usable_subs([[0, 4, "[Music]"]], 4))
        text = "if a < b > 1, <section> <i>内容</i>"
        rows = source.decode("1\n00:00:00,000 --> 00:00:04,000\n" + text, "srt")
        self.assertEqual(rows[0][2], "if a < b > 1, <section> 内容")
        self.assertTrue(source.usable_subs(rows, 4))

    def test_partial_subs_fall_back_to_audio(self):
        f = self.root / "talk.mp4"
        f.write_bytes(b"untouched")
        f.with_suffix(".srt").write_text(
            "1\n00:00:00,000 --> 00:00:03,000\n只有片头", encoding="utf8"
        )
        with (
            patch.object(read, "probe", return_value=("both", 600)),
            patch.object(read, "embedded", return_value=[[0, 3, "内嵌片头"]]),
            patch.object(read, "extract_audio", return_value=f),
            patch.object(
                read, "transcribe", return_value=(600, [[0, 600, "已转写全部"]])
            ) as rec,
        ):
            self.assertIn("已转写全部", self.cli(str(f)))
            self.assertIn("文本缓存", self.cli(str(f)))
            rec.assert_called_once()
        self.assertEqual(f.read_bytes(), b"untouched")

    def test_partial_download_does_not_replace_good_cache(self):
        import storage

        key = read.key("https://example.org/v")
        target = key.with_suffix(".audio")
        target.write_bytes(b"good")
        path = self.root / "stage.mp4"
        path.write_bytes(b"bad")
        with (
            patch.object(storage, "probe", return_value=("audio", 30)),
            self.assertRaisesRegex(RuntimeError, "短于"),
        ):
            storage.store_media(key, path, {"seconds": 600})
        self.assertEqual(target.read_bytes(), b"good")
        self.assertFalse(key.with_suffix(".audio.info").exists())

    def test_refresh_drops_old_tracks_and_frames(self):
        import storage

        url = "https://example.org/watch"
        base = read.key(url)
        other = read.key("https://example.org/other")
        old = [
            base,
            base.with_suffix(".video"),
            base.with_suffix(".direct-1000.jpg"),
            base.with_suffix(".direct-1000.ocr"),
        ]
        for file in [*old, other]:
            file.write_bytes(b"old")

        def download(url, tmp, visual):
            path = tmp / "new.mp4"
            path.write_bytes(b"current")
            return {"seconds": 10, "chapters": [], "title": "test"}, [], path

        with (
            patch.object(read, "generic", download),
            patch.object(storage, "probe", return_value=("audio", 10)),
            patch.object(read, "extract_audio", return_value=base),
            patch.object(read, "transcribe", return_value=(10, [[0, 10, "新片段"]])),
        ):
            self.assertIn("新片段", self.cli(url, "--refresh"))
            self.assertIn("文本缓存", self.cli(url))
        self.assertEqual(storage.pick(base, False)[0].read_bytes(), b"current")
        self.assertFalse(any(file.exists() for file in old[1:]))
        self.assertEqual(other.read_bytes(), b"old")

    def test_active_job_survives_sweep(self):
        with read.job() as folder:
            data = folder / "audio.wav"
            data.write_bytes(b"alive")
            os.utime(folder, (1, 1))
            read.sweep(True)
            self.assertEqual(data.read_bytes(), b"alive")
        self.assertFalse(folder.exists())

    def test_oversized_download_does_not_displace_other_transcripts(self):
        import storage

        a = read.key("https://example.org/a")
        b = read.key("https://example.org/b")
        a.write_bytes(b"first")
        b.write_bytes(b"second")
        b.with_suffix(".video").write_bytes(b"v" * 500)
        storage.cleanup(read.CACHE, False, limit=100)
        self.assertTrue(a.exists() and b.exists())
        self.assertFalse(b.with_suffix(".video").exists())

    def test_failed_atomic_write_cleans_up(self):
        import storage

        p = read.key("https://example.org/a")
        with (
            patch.object(Path, "replace", side_effect=PermissionError()),
            self.assertRaises(PermissionError),
        ):
            storage.atomic(p, b"test")
        self.assertEqual(list(read.CACHE.iterdir()), [])

    def test_runtime_on_data_drive(self):
        import settings

        for path in (
            settings.HOME,
            settings.TEMP,
            Path(sys.prefix),
            Path(tempfile.gettempdir()),
        ):
            self.assertEqual(path.resolve().drive.upper(), "D:")


if __name__ == "__main__":
    unittest.main()
