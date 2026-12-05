from concurrent.futures import ThreadPoolExecutor, TimeoutError
import io
from pathlib import Path
import tempfile
from threading import Event, Thread
import unittest
from types import SimpleNamespace


def avc_sequence(sps, pps):
    return (b'\x17\x00\x00\x00\x00\x01' + sps[1:4] + b'\xff\xe1'
            + len(sps).to_bytes(2, 'big') + sps + b'\x01'
            + len(pps).to_bytes(2, 'big') + pps)


NORMAL = avc_sequence(bytes.fromhex('6742c00bd901408797011000000300100000030320f142a480'),
                      bytes.fromhex('68cb83cb20'))
PK_SPS = bytes.fromhex('6742c00dda0507ec0440000003004000000ca3c50aa8')
PK_PPS = bytes.fromhex('68ce0fc8')
PK = avc_sequence(PK_SPS, PK_PPS)
KEYFRAME = b'\x17\x01\x00\x00\x00\x00\x00\x00\x02\x65\x88'


def video_tags(data):
    tags = []
    offset = 13
    while offset < len(data):
        tag_type = data[offset]
        size = int.from_bytes(data[offset + 1:offset + 4], 'big')
        timestamp = (int.from_bytes(data[offset + 4:offset + 7], 'big')
                     | (data[offset + 7] << 24))
        if tag_type == 9:
            tags.append((timestamp, data[offset + 11:offset + 11 + size]))
        offset += 15 + size
    return tags


class TestFFmpegSeamless(unittest.TestCase):
    def test_pk_sequences_match_video_and_callbacks_follow_file_lifecycle(self):
        from DMR.Downloader import ffmpeg_seamless, flv_segmenter

        source = io.BytesIO(flv_segmenter.FLV_HEADER)
        source.seek(0, io.SEEK_END)
        for tag_type, timestamp, body in (
            (9, 0, NORMAL), (9, 0, KEYFRAME),
            (9, 1000, PK), (9, 1000, KEYFRAME),
            (9, 2000, KEYFRAME),
            (9, 4000, NORMAL), (8, 4000, b'\xaf\x01\x00'), (9, 4000, KEYFRAME),
            (9, 4500, b'\x17\x02\x00\x00\x00'),
        ):
            flv_segmenter.write_tag(source, tag_type, timestamp, body)
        source.seek(0)

        events = []
        outputs = []

        def on_open(filename):
            self.assertTrue(Path(filename).is_file())
            events.append(('open', filename))

        def on_close(filename):
            events.append(('close', filename))
            outputs.append(video_tags(Path(filename).read_bytes()))

        with tempfile.TemporaryDirectory() as output_dir:
            downloader = ffmpeg_seamless.FFmpegSeamlessDownloader(
                stream_url='https://example.invalid/live.flv', output_dir=output_dir,
                output_format='flv', ffmpeg='ffmpeg', segment=2,
                inprogress_callback=on_open, segment_callback=on_close,
            )
            downloader.ffmpeg_proc = SimpleNamespace(stdout=source)
            downloader._write_segments()

        self.assertEqual([kind for kind, _ in events], ['open', 'close'] * 3)
        self.assertEqual([filename for _, filename in events[::2]],
                         [filename for _, filename in events[1::2]])
        self.assertEqual(len({filename for _, filename in events}), 3)
        self.assertEqual(outputs[0][:3], [(0, NORMAL), (0, KEYFRAME), (1000, PK)])
        self.assertEqual(outputs[0][3][0], 1000)
        inband = len(PK_SPS).to_bytes(4, 'big') + PK_SPS + len(PK_PPS).to_bytes(4, 'big') + PK_PPS
        self.assertEqual(outputs[0][3][1], KEYFRAME[:5] + inband + KEYFRAME[5:])
        self.assertEqual(len(outputs[0]), 4)
        self.assertEqual(outputs[1], [(0, PK), (0, KEYFRAME)])
        self.assertEqual(outputs[2], [(0, NORMAL), (0, KEYFRAME),
                                      (500, b'\x17\x02\x00\x00\x00')])

    def test_concurrent_stop_waits_for_the_final_segment(self):
        from DMR.Downloader.ffmpeg_seamless import FFmpegSeamlessDownloader

        first_stop = Event()
        second_stop = Event()
        final_segment = Event()
        allow_close = Event()

        def check_process():
            first_stop.set()
            return 0

        def close_segment():
            allow_close.wait()
            final_segment.set()

        def stop_again():
            second_stop.set()
            downloader.stop()
            return final_segment.is_set()

        downloader = FFmpegSeamlessDownloader(
            stream_url='https://example.invalid/live.flv', output_dir='.',
            output_format='flv', ffmpeg='ffmpeg',
        )
        downloader.ffmpeg_proc = SimpleNamespace(poll=check_process, stdin=io.BytesIO(), stdout=io.BytesIO())
        downloader._segment_writer = Thread(target=close_segment, daemon=True)
        downloader._stderr_reader = Thread(target=lambda: None, daemon=True)
        downloader._segment_writer.start()
        downloader._stderr_reader.start()
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(downloader.stop)
            try:
                self.assertTrue(first_stop.wait(2))
                second = executor.submit(stop_again)
                self.assertTrue(second_stop.wait(2))
                with self.assertRaises(TimeoutError):
                    second.result(timeout=0.1)
            finally:
                allow_close.set()
            first.result(timeout=2)
            self.assertTrue(second.result(timeout=2))
