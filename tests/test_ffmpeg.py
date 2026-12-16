"""Real local FFmpeg/ffprobe; generated media only, no network."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from anyio import Path as AsyncPath

from botparser._vendor.parser_lite.config import Config, config_scope
from botparser._vendor.parser_lite.utils.ffmpeg import FFmpeg


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/ffprobe are not installed")
class FFmpegIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_generated_dash_stream_copy_and_probe(self):
        with tempfile.TemporaryDirectory() as directory, config_scope(Config(base_dir=Path(directory))):
            video, audio = AsyncPath(directory) / "v.mp4", AsyncPath(directory) / "a.m4a"
            await FFmpeg.exec_ffmpeg(["-y", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=10:d=0.5", "-c:v", "libx264", "-an", str(video)])
            await FFmpeg.exec_ffmpeg(["-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", "-c:a", "aac", "-vn", str(audio)])
            output = await FFmpeg.merge_av(video, audio)
            probe = json.loads(await FFmpeg.exec_probe(["-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)]))
            self.assertEqual({s["codec_type"] for s in probe["streams"]}, {"audio", "video"})
            self.assertEqual({s["codec_name"] for s in probe["streams"]}, {"aac", "h264"})
            self.assertGreater(float(probe["format"]["duration"]), 0)

    async def test_generated_live_photo(self):
        with tempfile.TemporaryDirectory() as directory, config_scope(Config(base_dir=Path(directory))):
            video, image = AsyncPath(directory) / "motion.mp4", AsyncPath(directory) / "still.png"
            await FFmpeg.exec_ffmpeg(["-y", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=10:d=1", "-c:v", "libx264", "-an", str(video)])
            await FFmpeg.exec_ffmpeg(["-y", "-f", "lavfi", "-i", "color=c=red:s=64x64", "-frames:v", "1", str(image)])
            output = await FFmpeg.merge_to_live_mp4(image, video, loop=1)
            probe = await FFmpeg._probe_media(output)
            self.assertGreater(float(probe["format"]["duration"]), 2)
