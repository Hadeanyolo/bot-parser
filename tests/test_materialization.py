from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from botparser.config import MediaConfig
from botparser.parser_lite import ParserLiteBackend
from botparser._vendor.parser_lite.data import AudioContent, VideoContent, ImageContent, LivePhotoContent
from botparser._vendor.parser_lite.utils.ffmpeg import FFmpeg
PARSER_LITE_AVAILABLE = True
def config(root, **changes):
    from dataclasses import replace
    return replace(MediaConfig(cache_dir=root), **changes)
@unittest.skipUnless(PARSER_LITE_AVAILABLE, "parser-lite dependencies unavailable")
class ParserLiteMaterializationTests(unittest.IsolatedAsyncioTestCase):
    class TrackedAudio(AudioContent):
        __slots__ = ("calls", "path")

        def __init__(self, path: Path):
            super().__init__(path_task=None, duration=1)
            self.calls = 0
            self.path = path

        async def get_path(self):
            self.calls += 1
            return self.path

    class TrackedVideo(VideoContent):
        __slots__ = ("calls", "path")

        def __init__(self, path: Path):
            super().__init__(path_task=None, duration=1)
            self.calls = 0
            self.path = path

        async def get_path(self):
            self.calls += 1
            return self.path

    class TrackedImage(ImageContent):
        __slots__ = ("calls", "path")

        def __init__(self, path: Path):
            super().__init__(path_task=None)
            self.calls = 0
            self.path = path

        async def get_path(self):
            self.calls += 1
            return self.path

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = object.__new__(ParserLiteBackend)
        self.backend.config = config(self.root)
        self.author = SimpleNamespace(name="Douyin")

    async def asyncTearDown(self):
        self.temp.cleanup()

    def result(self, content):
        return SimpleNamespace(author=self.author, content=content)

    async def test_video_result_skips_auxiliary_audio_and_text(self):
        audio = self.TrackedAudio(self.root / "audio.mp3")
        video = self.TrackedVideo(self.root / "video.mp4")
        audio.path.write_bytes(b"audio")
        video.path.write_bytes(b"video")

        immediate, forward = await self.backend._content_nodes(
            self.result(["title", audio, video])
        )

        self.assertEqual(audio.calls, 0)
        self.assertEqual(video.calls, 1)
        self.assertEqual([node.kind for node in immediate], ["video"])
        self.assertEqual(forward, [])

    async def test_video_only_result_materializes_video(self):
        video = self.TrackedVideo(self.root / "video.mp4")
        video.path.write_bytes(b"video")

        immediate, forward = await self.backend._content_nodes(self.result([video]))

        self.assertEqual(video.calls, 1)
        self.assertEqual([node.kind for node in immediate], ["video"])
        self.assertEqual(forward, [])

    async def test_image_only_result_keeps_existing_text_and_image_behavior(self):
        image = self.TrackedImage(self.root / "image.jpg")
        image.path.write_bytes(b"image")

        immediate, forward = await self.backend._content_nodes(
            self.result(["caption", image])
        )

        self.assertEqual(image.calls, 1)
        self.assertEqual(immediate, [])
        self.assertEqual([node.kind for node in forward], ["text", "image"])

    async def test_live_photo_remains_a_forward_video(self):
        base = self.root / "base.jpg"
        video = self.root / "live.mov"
        output = self.root / "live.mp4"
        base.write_bytes(b"base")
        video.write_bytes(b"video")
        output.write_bytes(b"merged")

        class TrackedLivePhoto(LivePhotoContent):
            __slots__ = ("base_calls", "path_calls", "base_path", "video_path")

            def __init__(self):
                super().__init__(path_task=None, base_image=None, loop=1)
                self.base_calls = 0
                self.path_calls = 0
                self.base_path = base
                self.video_path = video

            async def get_base(self):
                self.base_calls += 1
                return self.base_path

            async def get_path(self):
                self.path_calls += 1
                return self.video_path

        async def merge(cls, image_path, video_path, bgm_path=None, loop=1):
            return output

        live = TrackedLivePhoto()
        with patch.object(FFmpeg, "merge_to_live_mp4", new=classmethod(merge)):
            immediate, forward = await self.backend._content_nodes(self.result([live]))

        self.assertEqual(immediate, [])
        self.assertEqual([node.kind for node in forward], ["video"])
        self.assertEqual(live.base_calls, 1)
        self.assertEqual(live.path_calls, 1)


class GalleryAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_seven_small_images_and_actual_capacity_refusal(self):
        from dataclasses import replace
        import errno
        from unittest.mock import AsyncMock
        from botparser import MediaConfig, MediaService, PlatformConfig
        from botparser._vendor.parser_lite.download.task import DownloadTaskWrapper
        for limited in (False, True):
            with self.subTest(limited=limited), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                cfg = MediaConfig(cache_dir=root)
                if limited:
                    sites = dict(cfg.platforms)
                    sites['x'] = PlatformConfig(max_size_mb=1)
                    cfg = replace(cfg, platforms=sites, cache_max_bytes=4 * 1024 * 1024)
                written = []
                async def download(index):
                    path = root / f'{index}.jpg'
                    path.write_bytes(b'x' * (800 * 1024 if limited else 2048))
                    written.append(path)
                    return path
                images = [ImageContent(DownloadTaskWrapper(download, (i,), {}, 'offline')) for i in range(7)]
                result = SimpleNamespace(author=SimpleNamespace(name='test'), content=images, repost=None)
                async with MediaService(cfg) as service:
                    with patch.object(service.backend, '_metadata', new=AsyncMock(return_value=result)), patch('botparser.cache.shutil.disk_usage', return_value=SimpleNamespace(free=10 * 1024**3)):
                        if limited:
                            with self.assertRaises(OSError) as error:
                                await service.parse('https://x.com/example/status/123', user_key='test')
                            self.assertEqual(error.exception.errno, errno.ENOSPC)
                            self.assertGreater(len(written), 0)
                            self.assertLess(len(written), 7)
                            self.assertLessEqual(sum(p.stat().st_size for p in written), cfg.cache_max_bytes)
                        else:
                            lease = await service.parse('https://x.com/example/status/123', user_key='test')
                            self.assertEqual(len(lease.bundle.paths), 7)
                            self.assertEqual(sum(p.stat().st_size for p in lease.bundle.paths), 7 * 2048)
                            lease.release()
                        self.assertEqual(service.cache._reserved_bytes, 0)
                        self.assertEqual(service.cache._writers, 0)
