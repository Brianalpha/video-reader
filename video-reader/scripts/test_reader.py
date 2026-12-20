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
        job = read.JOBS / "job-old12345"
        job.mkdir()
        (job / ".owner").write_bytes(read.job_signature(job))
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
            base.with_suffix(".direct-1000.vision"),
            base.with_suffix(".scenes"),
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

    def test_job_cleanup_requires_ownership(self):
        for name in ("job-personal", "job-12345678", "job-abcdefgh"):
            folder = read.JOBS / name
            folder.mkdir()
            (folder / "notes").write_text("mine")
            if name.endswith("h"):
                (folder / ".owner").write_bytes(b"video-reader/job/v1/job-12345678")
            os.utime(folder, (1, 1))
            read.sweep(True)
            self.assertEqual((folder / "notes").read_text(), "mine")

    def test_export_protection(self):
        from contextlib import redirect_stderr

        with redirect_stderr(io.StringIO()):
            for flag, dest in [("--export", read.CACHE), ("--frames", read.JOBS)]:
                with self.assertRaises(SystemExit):
                    self.cli("https://example.org/demo", flag, str(dest / "output"))

    def test_refresh_after_decode_failure_keeps_prior_generation(self):
        import storage

        url = "https://example.org/demo"
        key = read.key(url)
        key.write_bytes(b"old")
        key.with_suffix(".video").write_bytes(b"old video")

        def get(url, tmp, visual):
            path = tmp / "new.mp4"
            path.write_bytes(b"new")
            return {"seconds": 12, "chapters": []}, [], path

        with (
            patch.object(read, "generic", get),
            patch.object(storage, "probe", return_value=("video", 12)),
            patch.object(read, "review", side_effect=RuntimeError("decode")),
            self.assertRaisesRegex(RuntimeError, "decode"),
        ):
            self.cli(url, "--refresh", "--review", "layout", "--at", "2")
        self.assertEqual(key.read_bytes(), b"old")
        self.assertEqual(key.with_suffix(".video").read_bytes(), b"old video")
        self.assertEqual(list(read.JOBS.iterdir()), [])

    def test_window_ignores_neighboring_tokens(self):
        from timeline import gaps, window_rows

        doc = {
            "method": "本地语音转写",
            "info": {"seconds": 138},
            "rows": [[110, 124.05, "成片。"], [124.05, 138, "我实际演示"]],
            "timing": {
                "110": [[0, 2, 123.1], [2, 3, 124.05]],
                "124.05": [[0, 1, 131.93], [1, 3, 132.16], [3, 5, 133.37]],
            },
        }
        self.assertEqual(window_rows(doc, 124, 126), [])
        self.assertEqual(window_rows(doc, 132, 133)[0][2], "实际")
        self.assertIn([123.55, 131.93], gaps(doc))

    def test_wav_seeks_and_delayed_track(self):
        import subprocess
        import wave

        import numpy as np

        import media

        target = self.root / "late.mkv"
        subprocess.run(
            [
                media.ffmpeg_path(),
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=s=128x96:r=4:d=5",
                "-itsoffset",
                "3",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=500:duration=2",
                "-c:v",
                "ffv1",
                "-c:a",
                "pcm_s16le",
                str(target),
            ],
            check=True,
            timeout=15,
        )
        for period, expected in [((0, 2), None), ((2, 4), 1)]:
            path = media.extract_audio(target, self.root / "window.wav", period)
            with wave.open(str(path)) as wav:
                data = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
            self.assertEqual(len(data), 32000)
            hits = np.flatnonzero(np.abs(data) > 200)
            if expected is None:
                self.assertEqual(len(hits), 0)
            else:
                self.assertAlmostEqual(hits[0] / 16000, expected, delta=0.03)

    def test_long_chunks_and_preview(self):
        from timeline import intervals

        self.assertEqual(
            intervals(1926, None, False), [(0, 900), (900, 1800), (1800, 1926)]
        )
        self.assertEqual(intervals(1926, (1300, 1303), False), [(1300, 1303)])
        self.assertEqual(len(intervals(1926, None, True)), 12)

    def test_mixed_content_keeps_screen_text_separate(self):
        f = self.root / "mixed.mp4"
        f.write_bytes(b"test")
        with (
            patch.object(read, "probe", return_value=("both", 70)),
            patch.object(read, "embedded", return_value=[]),
            patch.object(read, "extract_audio", return_value=f),
            patch.object(read, "transcribe", return_value=(70, [[0, 6, "先演示"]])),
            patch.object(
                read, "gap_scan", return_value=([[26, 26.5, "timeline.xml"]], [26])
            ) as scanner,
        ):
            for _ in range(2):
                output = self.cli(str(f))
                self.assertIn("画面 OCR 26", output)
                self.assertIn("timeline.xml", output)
            scanner.assert_called_once()
            self.assertEqual(
                read.load_transcript(read.key(str(f)))["rows"], [[0, 6, "先演示"]]
            )
            self.assertIn("timeline.xml", self.cli(str(f), "--find", "xml"))

    def test_silent_scan_is_cached_separately_from_speech(self):
        f = self.root / "silent.mp4"
        f.write_bytes(b"test")
        with (
            patch.object(read, "probe", return_value=("video", 12)),
            patch.object(read, "embedded", return_value=[]),
            patch.object(read, "scan", return_value=([[3, 4, "演示"]], [])) as scanner,
        ):
            self.assertIn("抽样 OCR", self.cli(str(f)))
            self.assertIn("文本缓存", self.cli(str(f)))
            with self.assertRaisesRegex(ValueError, "没有口播"):
                self.cli(str(f), "--phrase", "演示")
            scanner.assert_called_once()
            self.cli(str(f), "--no-cache")
            self.assertEqual(scanner.call_count, 2)

    def test_ocr_preserves_numeric_change_and_cache(self):
        import numpy as np

        import visual

        path = self.root / "stats.mp4"
        path.write_bytes(b"demo")
        base = read.key(str(path))
        with (
            patch.object(
                visual,
                "frame",
                side_effect=[np.full((64, 80, 3), c, dtype=np.uint8) for c in (0, 255)],
            ),
            patch("rapidocr_onnxruntime.RapidOCR") as ocr,
        ):
            ocr.return_value.side_effect = [
                ([(None, "营业收入同比增长率 " + c, 0.99)], None)
                for c in ("10%", "19%")
            ]
            for _ in range(2):
                rows, _ = visual.scan(path, [1, 2], "full", base=base)
                self.assertEqual(len(rows), 2)
                self.assertIn("19%", rows[-1][-1])
            self.assertEqual(ocr.return_value.call_count, 2)
        read.sweep(True)
        self.assertEqual(list(read.CACHE.iterdir()), [])

    def test_ocr_confidence_is_not_relevance(self):
        import numpy as np

        import visual

        p = self.root / "test.mp4"
        p.write_bytes(b"test")
        with (
            patch.object(
                visual, "frame", return_value=np.zeros((64, 64, 3), dtype=np.uint8)
            ),
            patch("rapidocr_onnxruntime.RapidOCR") as engine,
        ):
            engine.return_value.return_value = ([(None, "关注我学习更多", 0.99)], None)
            rows, files = visual.review(
                p, [1], "auto", read.key(str(p)), phrase="输入命令"
            )
            self.assertIn("关联弱", rows[0][2])
            self.assertTrue(files)

    def test_technical_search(self):
        import visual

        doc = {
            "rows": [
                [0, 3, "C 语言，C#， C++"],
                [3, 6, "VS Code -v"],
                [6, 9, "35 和 3.5"],
                [9, 12, "help --help"],
            ]
        }
        hits = [
            visual.locate(doc, p)
            for p in ("C", "C#", "C++", "-v", "35", "3.5", "--help")
        ]
        self.assertTrue(all(len(h) == 1 for h in hits))
        self.assertEqual(len({h[0][0] for h in hits}), 7)

    def test_short_flash(self):
        import subprocess

        import media
        import visual

        path = self.root / "flash.mkv"
        subprocess.run(
            [
                media.ffmpeg_path(),
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x120:d=6:r=25",
                "-vf",
                "drawbox=x=20:y=15:w=100:h=60:color=white:t=fill:enable='between(t,3.28,3.72)'",
                "-c:v",
                "ffv1",
                str(path),
            ],
            check=True,
            timeout=15,
        )
        found = visual.shortlist(path, 3, 6, "layout")
        self.assertTrue(3.28 <= found[0][1] <= 3.72)

    def test_url_ambiguity(self):
        for urls in (
            "https://v.douyin.com/A/ https://v.douyin.com/B/",
            "https://www.douyin.com/video/11111111111111?modal_id=22222222222222",
        ):
            with self.assertRaises(ValueError):
                source.canonical(urls)

    def test_languages_and_unknown_duration(self):
        def sub(text):
            return [
                {"data": f"1\n00:00:00,000 --> 00:00:06,000\n{text}\n", "ext": "srt"}
            ]

        groups = [{"en": sub("English content")}, {"zh": sub("中文字幕")}]
        info = {"original_language": "en"}
        self.assertEqual(source.select_subs(groups, {}, 0), [])
        self.assertEqual(source.select_subs(groups, {}, 6, info=info)[0][2], "中文字幕")
        self.assertIn("自动字幕", info["caption"])
        self.assertIn(
            "English", source.select_subs(groups, {}, 6, "original", info)[0][2]
        )

    def test_visual_first_does_not_skip_platform_subtitles(self):
        import storage

        url = "https://example.org/course"
        base = read.key(url)
        info = {"title": "字幕", "seconds": 8, "chapters": []}
        staged = self.root / "video.mp4"
        staged.write_bytes(b"media")
        with patch.object(storage, "tracks", return_value="both"):
            storage.store_media(base, staged, info)
        with patch.object(
            read, "generic", return_value=(info, [[0, 8, "平台课程字幕"]], None)
        ) as fetch:
            self.assertIn("平台课程字幕", self.cli(url))
            self.assertTrue(fetch.call_args.kwargs["captions_only"])
            self.assertIn("文本缓存", self.cli(url))
            fetch.assert_called_once()

    def test_language_caches_are_independent(self):
        p = self.root / "sample.mp4"
        p.write_bytes(b"test")
        for lang, text in [("zh", "这是中文"), ("en", "hello world")]:
            p.with_suffix(f".{lang}.srt").write_text(
                "1\n00:00:00,000 --> 00:00:06,000\n" + text, encoding="utf8"
            )
        with patch.object(read, "probe", return_value=("both", 6)):
            self.assertIn("这是中文", self.cli(str(p)))
            self.assertIn("hello world", self.cli(str(p), "--language", "en"))
            self.assertIn("文本缓存", self.cli(str(p)))
            self.assertIn("文本缓存", self.cli(str(p), "--language", "en"))
        read.sweep(True)
        self.assertEqual(list(read.CACHE.iterdir()), [])

    def test_supplement_failure_does_not_lose_transcript(self):
        f = self.root / "mixed.mp4"
        f.write_bytes(b"test")
        with (
            patch.object(read, "probe", return_value=("both", 40)),
            patch.object(read, "embedded", return_value=[]),
            patch.object(read, "extract_audio", return_value=f),
            patch.object(
                read, "transcribe", return_value=(40, [[0, 5, "这是一段讲解"]])
            ),
            patch.object(read, "gap_scan", side_effect=RuntimeError("failed")),
        ):
            out = self.cli(str(f))
            self.assertIn("这是一段讲解", out)
            self.assertIn("空档画面未能核对", out)
            self.assertIn("文本缓存", self.cli(str(f)))

    def test_refresh_publish_rollback(self):
        import storage

        base = read.key("https://example.org/watch")
        base.write_bytes(b"previous")
        new = self.root / base.name
        new.write_bytes(b"fresh")
        original = Path.replace

        def fail(path, target):
            if path == new:
                raise PermissionError("busy")
            return original(path, target)

        with patch.object(Path, "replace", fail), self.assertRaises(PermissionError):
            storage.publish(new, base)
        self.assertEqual(base.read_bytes(), b"previous")

    def test_full_scan_detects_changes_during_speech(self):
        import subprocess

        import numpy as np

        from media import ffmpeg_path

        f = self.root / "slides.mkv"
        frames = np.zeros((10, 96, 160, 3), dtype=np.uint8)
        frames[3:6, 12:26, 10:25, 0] = 255
        frames[6:, :, :, 1] = 255
        subprocess.run(
            [
                ffmpeg_path(),
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                "160x96",
                "-r",
                "2",
                "-i",
                "-",
                "-c:v",
                "ffv1",
                str(f),
            ],
            input=frames.tobytes(),
            check=True,
        )
        f.with_suffix(".vtt").write_text(
            "WEBVTT\n\n00:00:00.000 --> 00:00:05.000\n连续讲述\n", encoding="utf8"
        )
        with patch("storyboard.detect", side_effect=AssertionError()):
            self.assertIn("连续讲述", self.cli(str(f), "--stream"))
        output = self.cli(str(f), "--timeline")
        self.assertIn("1.500s] [画面变化] 局部变化", output)
        self.assertIn("3.000s] [画面变化] 大范围变化", output)
        self.assertEqual(output.count("[画面变化]"), 3)
        with patch.object(read, "acquire", side_effect=AssertionError()):
            result = self.cli(str(f), "--timeline", "--window", "1", "2")
            self.assertIn("扫描缓存", result)
            self.assertIn("连续讲述", result)
            self.assertNotIn("大范围变化", result)
            self.assertIn(
                "第 2/2 页", self.cli(str(f), "--timeline", "--part", "2", "2")
            )

    def test_frame_notes_and_ocr_are_scoped_and_invalidated(self):
        import storyboard

        f = self.root / "demo.mp4"
        f.write_bytes(b"source")
        base = read.key(str(f))
        frame = base.with_suffix(".direct-1200.jpg")
        frame.write_bytes(b"first")
        read.save(frame.with_suffix(".ocr"), {"text": ""})
        read.save(
            base.with_suffix(".scan-full-1000.ocr"),
            {"source": f.stat().st_mtime_ns, "lines": ["ABC"]},
        )
        read.save(
            base,
            {
                "method": "本地语音转写",
                "info": {"seconds": 3, "chapters": [], "title": "demo"},
                "rows": [[0, 3, "完整口播"]],
            },
        )
        note = [
            "--remember-frame",
            str(frame),
            "--agent",
            "Codex",
            "--note",
            "右侧绿色三角形",
        ]
        self.cli(str(f), *note)
        other = self.root / "other.mp4"
        other.write_bytes(b"other")
        with self.assertRaises(ValueError):
            self.cli(str(other), *note)
        with patch.object(
            storyboard, "detect", return_value={"samples": 6, "events": [[0, "开始"]]}
        ):
            output = self.cli(str(f), "--timeline")
        self.assertIn("[画面 OCR] ABC", output)
        self.assertIn("视觉描述·Codex", output)
        self.assertIn("三角形", self.cli(str(f), "--timeline", "--find", "三角"))
        self.assertNotIn("三角形", self.cli(str(f), "--stream"))
        frame.write_bytes(b"changed")
        self.assertNotIn("三角形", self.cli(str(f), "--timeline"))
        self.cli("--purge")
        self.assertEqual(list(read.CACHE.iterdir()), [])

    def test_timeline_failed_refresh_keeps_index_and_transcript(self):
        f = self.root / "bad.mp4"
        f.write_bytes(b"invalid")
        f.with_suffix(".vtt").write_text(
            "WEBVTT\n\n00:00:00.000 --> 00:00:05.000\n新字幕\n", encoding="utf8"
        )
        base = read.key(str(f))
        index = base.with_suffix(".scenes")
        index.write_bytes(b"old")
        base.write_bytes(b"old text")
        with self.assertRaises(RuntimeError):
            self.cli(str(f), "--timeline", "--refresh")
        self.assertEqual(index.read_bytes(), b"old")
        self.assertEqual(base.read_bytes(), b"old text")

    def test_timeline_evicted_media_does_not_redownload(self):
        url = "https://example.org/clip"
        base = read.key(url)
        read.save(
            base,
            {
                "method": "本地语音转写",
                "info": {"seconds": 5},
                "rows": [[0, 5, "文字"]],
            },
        )
        read.save(
            base.with_suffix(".scenes"),
            {
                "version": 1,
                "source": [123, 456],
                "events": [[0, "起始画面"]],
                "samples": 10,
            },
        )
        with patch.object(read, "acquire", side_effect=AssertionError()):
            self.assertIn("起始画面", self.cli(url, "--timeline"))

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
