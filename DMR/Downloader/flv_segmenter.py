"""
按关键帧切分连续的 AVC/AAC FLV 流，用当前序列头初始化各分段。
"""
import struct


# ---------------- H.264 SPS 解析（用于生成正确的 onMetaData 宽高） ----------------
class _BitReader:
    def __init__(self, data):
        self.d = data
        self.pos = 0

    def u(self, n):
        v = 0
        for _ in range(n):
            byte = self.d[self.pos >> 3]
            bit = (byte >> (7 - (self.pos & 7))) & 1
            v = (v << 1) | bit
            self.pos += 1
        return v

    def ue(self):
        lz = 0
        while self.u(1) == 0:
            lz += 1
            if lz > 32:
                raise ValueError('bad ue')
        return (1 << lz) - 1 + (self.u(lz) if lz else 0)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k % 2 else -(k // 2)


def _unescape(data):
    out = bytearray()
    i = 0
    while i < len(data):
        if i + 2 < len(data) and data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 3:
            out += b'\x00\x00'
            i += 3
        else:
            out.append(data[i])
            i += 1
    return bytes(out)


def parse_sps(nal):
    """输入含 NAL header 的 SPS，返回 (width, height)。失败返回 None。"""
    try:
        br = _BitReader(_unescape(nal[1:]))
        profile_idc = br.u(8)
        br.u(8)          # constraint flags + reserved
        br.u(8)          # level_idc
        br.ue()          # sps_id
        chroma = 1
        if profile_idc in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma = br.ue()
            if chroma == 3:
                br.u(1)
            br.ue()
            br.ue()
            br.u(1)
            if br.u(1):                      # seq_scaling_matrix_present
                for i in range(8 if chroma != 3 else 12):
                    if br.u(1):
                        last, nxt, size = 8, 8, (16 if i < 6 else 64)
                        for _ in range(size):
                            if nxt:
                                nxt = (last + br.se() + 256) % 256
                            last = nxt or last
        br.ue()                              # log2_max_frame_num_minus4
        poc = br.ue()
        if poc == 0:
            br.ue()
        elif poc == 1:
            br.u(1)
            br.se()
            br.se()
            for _ in range(br.ue()):
                br.se()
        br.ue()                              # max_num_ref_frames
        br.u(1)
        w_mbs = br.ue() + 1
        h_units = br.ue() + 1
        frame_mbs_only = br.u(1)
        if not frame_mbs_only:
            br.u(1)
        br.u(1)                              # direct_8x8_inference
        crop = [0, 0, 0, 0]
        if br.u(1):
            crop = [br.ue() for _ in range(4)]
        width = w_mbs * 16
        height = (2 - frame_mbs_only) * h_units * 16
        if chroma == 0:
            cw, ch = 1, 2 - frame_mbs_only
        else:
            cw = 2 if chroma in (1, 2) else 1
            ch = (2 if chroma == 1 else 1) * (2 - frame_mbs_only)
        width -= (crop[0] + crop[1]) * cw
        height -= (crop[2] + crop[3]) * ch
        if 0 < width <= 8192 and 0 < height <= 8192:
            return width, height
    except (IndexError, ValueError):
        pass
    return None


def inband_paramsets_from_avc_config(body):
    """把 AVCDecoderConfigurationRecord 里的 SPS/PPS 转成【带长度前缀的 NAL】，
    用于直接插进关键帧内部。

    为什么要插进关键帧里：播放器拖进度条时是按字节位置跳到关键帧 tag 上的，
    紧挨在它前面几十字节的那个「参数集 tag」会被整个跳过，于是播放器继续用文件头里的
    旧参数集解码新参数集的画面。把参数集放进关键帧的数据里供跳转后读取。
    """
    try:
        cfg = body[5:]
        if len(cfg) < 7 or cfg[0] != 1:
            return b''
        nal_len_size = (cfg[4] & 0x03) + 1
        out = bytearray()
        off = 5
        n = cfg[off] & 0x1f          # numOfSequenceParameterSets
        off += 1
        for _ in range(n):
            ln = struct.unpack('>H', cfg[off:off + 2])[0]
            out += ln.to_bytes(nal_len_size, 'big') + cfg[off + 2:off + 2 + ln]
            off += 2 + ln
        n = cfg[off]                 # numOfPictureParameterSets
        off += 1
        for _ in range(n):
            ln = struct.unpack('>H', cfg[off:off + 2])[0]
            out += ln.to_bytes(nal_len_size, 'big') + cfg[off + 2:off + 2 + ln]
            off += 2 + ln
        return bytes(out)
    except (IndexError, OverflowError, struct.error):
        return b''


def sps_from_avc_config(body):
    """从 FLV 视频 tag(AVC sequence header) 中取出第一个 SPS NAL。"""
    try:
        cfg = body[5:]
        if len(cfg) < 7 or cfg[0] != 1:
            return None
        n = cfg[5] & 0x1f
        off = 6
        for _ in range(n):
            ln = struct.unpack('>H', cfg[off:off + 2])[0]
            nal = cfg[off + 2:off + 2 + ln]
            if nal and (nal[0] & 0x1f) == 7:
                return nal
            off += 2 + ln
    except struct.error:
        pass
    return None


# ---------------- AMF0 onMetaData ----------------
def _amf_str(s):
    b = s.encode('utf8')
    return b'\x02' + struct.pack('>H', len(b)) + b


def _amf_prop(name, value):
    b = name.encode('utf8')
    out = struct.pack('>H', len(b)) + b
    if isinstance(value, bool):
        out += b'\x01' + (b'\x01' if value else b'\x00')
    else:
        out += b'\x00' + struct.pack('>d', float(value))
    return out


def build_metadata_tag(width, height, framerate=0, has_audio=True):
    props = [('duration', 0), ('width', width or 0), ('height', height or 0),
             ('framerate', framerate or 0), ('videocodecid', 7)]
    if has_audio:
        props += [('audiocodecid', 10)]
    body = _amf_str('onMetaData') + b'\x08' + struct.pack('>I', len(props))
    for k, v in props:
        body += _amf_prop(k, v)
    body += b'\x00\x00\x09'
    return body


FLV_HEADER = b'FLV\x01\x05\x00\x00\x00\x09' + b'\x00\x00\x00\x00'


def write_tag(f, ttype, ts, body):
    f.write(bytes([ttype]))
    f.write(len(body).to_bytes(3, 'big'))
    f.write((ts & 0xFFFFFF).to_bytes(3, 'big'))
    f.write(bytes([(ts >> 24) & 0xFF]))
    f.write(b'\x00\x00\x00')
    f.write(body)
    f.write(struct.pack('>I', 11 + len(body)))


class FLVSegmenter:
    """把连续的 FLV 字节流切成多个可独立播放的 FLV 文件。

    open_new(index) -> 返回 (文件对象, 文件名)
    on_open(文件名) 和 on_close(文件名) -> 打开和写完分段时的回调
    """

    def __init__(self, open_new, on_close=None, segment_seconds=3600, logger=None,
                 split_on_resolution_change=False, on_open=None):
        self.open_new = open_new
        self.on_open = on_open
        self.on_close = on_close
        self.segment_ms = int(segment_seconds * 1000) if segment_seconds else 0
        self.logger = logger
        # False(默认)：PK 时不额外切分P，允许一个分P里中途换分辨率（播放器/剪辑软件能正常处理）
        # True：像 Stream-gears 那样每次分辨率变化就切一个新分P
        self.split_on_resolution_change = split_on_resolution_change
        self._want_split = False

        self.avc_seq = None          # 最新的 AVC sequence header body
        self.aac_seq = None          # 最新的 AAC sequence header body
        self.width = self.height = 0

        self.f = None
        self.fname = None
        self.index = 0
        self.ts_offset = None
        self.seg_start_ts = 0
        # 本分P内参数集是否变过（PK 在分P中途开始/结束）。变过之后要在每个关键帧前
        # 重发一次参数集，否则播放器拖进度条跳过中间那个参数集就会花屏。
        self._seq_changed_in_segment = False
        # 刚收到、还没决定要写进哪个分P的参数集
        self._pending_avc = None
        self._pending_aac = None
        self._inband = b''            # 当前参数集的「可内嵌进关键帧」形式

    # ---------- 内部 ----------
    def _start_file(self):
        self.f, self.fname = self.open_new(self.index)
        if self.on_open:
            self.on_open(self.fname)
        self.index += 1
        self._seq_changed_in_segment = False
        self.f.write(FLV_HEADER)
        # 分段初始参数必须与分段起始关键帧一致。
        write_tag(self.f, 18, 0, build_metadata_tag(self.width, self.height,
                                                    has_audio=self.aac_seq is not None))
        if self.avc_seq:
            write_tag(self.f, 9, 0, self.avc_seq)
        if self.aac_seq:
            write_tag(self.f, 8, 0, self.aac_seq)

    def _close_file(self):
        if self.f:
            self.f.close()
            fname = self.fname
            self.f = self.fname = None
            if self.on_close and fname:
                self.on_close(fname)

    def _rel(self, ts):
        """把绝对时间戳换算成当前分P内的相对时间戳。"""
        if self.ts_offset is None:
            return 0
        return max(0, ts - self.ts_offset)

    # ---------- 对外 ----------
    def feed_tag(self, ttype, ts, body):
        is_video = ttype == 9
        is_audio = ttype == 8
        is_avc_frame = False
        is_kf = False

        if is_video and len(body) >= 2:
            codec = body[0] & 0x0f
            if codec == 7:
                if body[1] == 0:                       # AVC sequence header
                    new = body != self.avc_seq
                    old_wh = (self.width, self.height)
                    self.avc_seq = body
                    self._inband = inband_paramsets_from_avc_config(body)
                    sps = sps_from_avc_config(body)
                    if sps:
                        wh = parse_sps(sps)
                        if wh:
                            self.width, self.height = wh
                    if new:
                        if self.logger:
                            self.logger.info(
                                f'检测到画面参数变化(SPS/PPS 更新) {old_wh[0]}x{old_wh[1]} -> '
                                f'{self.width}x{self.height}，新分P将使用新参数集写入文件头')
                        if self.split_on_resolution_change and (self.width, self.height) != old_wh \
                                and self.f is not None:
                            self._want_split = True
                    # 【不要在这里直接写文件】。参数集变化紧跟着的往往就是一个关键帧，
                    # 而那个关键帧可能正好触发切分P。若此刻写进当前文件，新参数集就被
                    # 追加到了【旧】分P的末尾 —— 旧分P结尾会被对不上的参数集污染，
                    # 拖进度条到旧分P末尾就会花屏。
                    # 所以先挂起，等下一个 AVC 画面再决定写到哪个分P，跳过交错的音频。
                    if new:
                        self._pending_avc = body
                    return
                # AVCPacketType: 0=参数集(上面已处理) 1=真正的画面数据 2=流结束标记(空包)
                # 必须判 body[1]==1，否则结尾那个 5 字节的「流结束标记」会被误当成关键帧：
                # 既可能在结尾触发一次多余的切分P，也会被塞进参数集，
                # 变成一个「有参数集没画面」的畸形单元，转码时报 missing picture / no frame。
                is_avc_frame = body[1] == 1 and len(body) > 5
                is_kf = is_avc_frame and ((body[0] >> 4) & 0x0f) == 1
            else:
                raise ValueError('ffmpeg_seamless 需要 AVC/H.264 视频')
        elif is_audio and len(body) >= 2:
            if ((body[0] >> 4) & 0x0f) == 10 and body[1] == 0:   # AAC sequence header
                if body != self.aac_seq:
                    self._pending_aac = body
                self.aac_seq = body
                return
        elif ttype == 18:
            return          # 元数据由我们自己重建，丢弃上游的

        # 第一个可用的 tag：必须等到有 SPS 且是关键帧才能开始
        started_new = False
        if self.f is None:
            if not is_kf or not self.avc_seq:
                return
            self._start_file()
            self.ts_offset = ts
            self.seg_start_ts = ts
            started_new = True

        # 到点了 + 关键帧 -> 切分段（分辨率变化时可选立即切）
        due = self.segment_ms and (ts - self.seg_start_ts) >= self.segment_ms
        if is_kf and (due or self._want_split):
            self._want_split = False
            self._close_file()
            self._start_file()
            self.ts_offset = ts
            self.seg_start_ts = ts
            started_new = True

        rel = self._rel(ts)

        if started_new:
            # _start_file() 已经用最新参数集建好了文件头，挂起的参数集就不必再写
            self._pending_avc = self._pending_aac = None
        else:
            # 参数集在分P中途变化：写在它真实发生的时间点上
            if is_avc_frame and self._pending_avc:
                write_tag(self.f, 9, rel, self._pending_avc)
                self._pending_avc = None
                self._seq_changed_in_segment = True
            if self._pending_aac:
                write_tag(self.f, 8, rel, self._pending_aac)
                self._pending_aac = None
        # 本分P里参数集变过之后（PK 在分P中途开始/结束），把参数集直接塞进后续每个
        # 关键帧内部。这样播放器无论拖到哪里，只要能定位到关键帧就一定拿得到正确参数集。
        # 每个关键帧多几十字节，代价可忽略。
        if is_kf and self._seq_changed_in_segment and self._inband:
            body = body[:5] + self._inband + body[5:]

        write_tag(self.f, ttype, rel, body)

    def run(self, stream):
        """从二进制流(如 ffmpeg 的 stdout)读取 FLV 并分段写出。"""
        # 跳过 FLV 文件头
        hdr = self._read_exact(stream, 9)
        if not hdr or hdr[:3] != b'FLV':
            raise RuntimeError('输入不是 FLV 流')
        data_offset = struct.unpack('>I', hdr[5:9])[0]
        if data_offset > 9:
            self._read_exact(stream, data_offset - 9)
        self._read_exact(stream, 4)     # PreviousTagSize0

        try:
            while head := self._read_exact(stream, 11):
                ttype = head[0] & 0x1f
                size = int.from_bytes(head[1:4], 'big')
                ts = int.from_bytes(head[4:7], 'big') | (head[7] << 24)
                body = self._read_exact(stream, size)
                if body is None:
                    break
                # 先保存完整的 tag；停止时可能刚好截断结尾的 PreviousTagSize。
                self.feed_tag(ttype, ts, body)
                if self._read_exact(stream, 4) is None:
                    break
            self._close_file()
        finally:
            if self.f is not None:
                self.f.close()

    @staticmethod
    def _read_exact(stream, n):
        out = b''
        while len(out) < n:
            chunk = stream.read(n - len(out))
            if not chunk:
                return None
            out += chunk
        return out
