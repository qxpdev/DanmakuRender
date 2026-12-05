"""将 FFmpeg 输出的连续 FLV 按当前 AVC 参数集分段。"""

from datetime import datetime
import io
from os.path import join
import re
import subprocess
import threading
import time

from .ffmpeg import FFmpegDownloader
from .flv_segmenter import FLVSegmenter


class FFmpegSeamlessDownloader(FFmpegDownloader):
    default_audio_args = [
        '-c:a', 'aac', '-b:a', '192k', '-ar', '44100', '-ac', '2',
        '-af', 'aresample=async=1:min_hard_comp=0.100000:first_pts=0',
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._process_lock = threading.Lock()

    def _build_args(self):
        stream_args = self.advanced_video_args.get('ffmpeg_stream_args', [
            '-rw_timeout', '10000000', '-analyzeduration', '15000000',
            '-probesize', '50000000', '-thread_queue_size', '16',
        ])
        if self.advanced_video_args.get('copy_audio'):
            audio_args = ['-c:a', 'copy']
        else:
            audio_args = self.advanced_video_args.get('ffmpeg_audio_args', self.default_audio_args)
        return [
            self.ffmpeg, '-y',
            '-headers', ''.join(f'{key}: {value}\r\n' for key, value in self.header.items()),
            *stream_args, '-i', self.stream_url, '-map', '0:v:0', '-map', '0:a:0?',
            '-c:v', 'copy', *audio_args, '-f', 'flv', '-flvflags', 'no_duration_filesize',
            'pipe:1',
        ]

    def _read_stderr(self):
        # 文本模式同时识别进度行的 CR 和普通日志的 LF。
        with io.TextIOWrapper(self.ffmpeg_proc.stderr, encoding='utf-8', errors='replace') as stderr:
            for line in stderr:
                line = line.strip()
                if line:
                    line = re.sub(r'''https?://[^\s'"<>]+''', '<直播流>', line)
                    self._append_line(line)
                    if self.debug:
                        self.logger.debug('%s', line)

    def _open_new_file(self, index):
        timestamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        filename = join(self.output_dir, f'[正在录制]{self.taskname}-{timestamp}-Part{index:03d}.flv')
        return open(filename, 'wb'), filename

    def _write_segments(self):
        segmenter = FLVSegmenter(
            open_new=self._open_new_file,
            on_open=self.inprogress_callback,
            on_close=self.segment_callback,
            segment_seconds=self.segment,
            logger=self.logger,
            split_on_resolution_change=self.advanced_video_args.get('split_on_resolution_change', False),
        )
        segmenter.run(self.ffmpeg_proc.stdout)

    def _run_segment_writer(self):
        try:
            self._write_segments()
        except Exception as error:
            self._segment_error = error

    def start_helper(self):
        with self._process_lock:
            if self.stoped:
                return
            self.start_time = time.time()
            self.download_stable = False
            self._segment_error = None
            self._init_line_buffer()
            self.ffmpeg_proc = subprocess.Popen(
                self._build_args(), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
            self._segment_writer = threading.Thread(target=self._run_segment_writer, daemon=True)
            self._stderr_reader.start()
            self._segment_writer.start()

        low_speed = window_baseline = 0
        next_check = 15
        while not self.stoped:
            if self._segment_error is not None:
                raise RuntimeError(f'{self.taskname} FLV 分段失败: {self._segment_error}') from self._segment_error
            if self.ffmpeg_proc.poll() is not None:
                if self.stoped:
                    return
                self.logger.debug('%s', self._log())
                raise RuntimeError('FFmpeg 退出.')

            line = self._drain_line()
            if line is None:
                time.sleep(1)
            elif 'Opening' not in line:
                # FFmpeg 在此只打开输入，实际分段回调由 FLV 写线程发出。
                low_speed = self._handle_line(line, low_speed)

            if self.duration > next_check:
                window_baseline = self._check_window_alive(window_baseline)
                next_check += 15

    def stop(self):
        with self._process_lock:
            if self.stoped:
                return
            self.stoped = True
            proc = self.ffmpeg_proc
            if proc is None:
                return

            if proc.poll() is None:
                try:
                    proc.stdin.write(b'q\n')
                    proc.stdin.close()
                except BrokenPipeError:
                    pass  # 子进程已关闭输入，下面等待退出。
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

            # 并发停止同样要等末段回调完成，调用方随后才可以关闭弹幕文件。
            self._segment_writer.join()
            self._stderr_reader.join()
            proc.stdout.close()
            proc.stdin.close()
