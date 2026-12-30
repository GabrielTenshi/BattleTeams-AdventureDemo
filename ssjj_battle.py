"""战斗服连接（冒险开局之后）：protobuf 帧、登录、加载完成、收快照。

帧：[4 字节大端长度][protobuf{1: 方法号, 2: 内容}]
客户端→服务端：
    2  登录（内容是 LoginData protobuf）
    3  加载完成（TCP 模式内容 = varint 字段 1 = -1）
服务端→客户端：
    1  登录结果（字段 1 = 1 表示成功）
    2  快照（内容以 "LZ4" 开头）
    9  玩家登录（1 对局内编号、2 名字、4 完整角色号）
    111 地图号（字段 1）
"""
import socket
import struct
import threading
import time

from ssjj_wire import WireError

LOGIN_TYPE_UNITY = 1       # 官方 loginType：1 Unity 主连接
LOGIN_TYPE_FAKE = 2        # 2 = fake 连接（Unity 身份要先以它登录并保持，主连接再以 1 登录）
CMD_METHOD_UNITY_TCP = 31  # Unity 格式的用户指令（TCP）


# ==================================================================== protobuf（最小编解码）

def _varint(n):
    n &= (1 << 64) - 1     # 负数按 64 位补码写成 10 字节
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def varint_field(num, v):
    return _varint(num << 3) + _varint(v)


def bytes_field(num, data):
    return _varint((num << 3) | 2) + _varint(len(data)) + bytes(data)


def string_field(num, s):
    return bytes_field(num, s.encode("utf-8"))


def pb_parse(buf):
    """返回 [(字段号, 线型, 值)]：线型 0 → 无符号整数；2 → bytes；1 → 8 字节 bytes；5 → 4 字节 bytes。"""
    i, n, out = 0, len(buf), []

    def read_varint():
        nonlocal i
        shift = v = 0
        while True:
            if i >= n:
                raise WireError("protobuf 数据提前结束")
            b = buf[i]
            i += 1
            v |= (b & 0x7F) << shift
            if not b & 0x80:
                return v
            shift += 7

    while i < n:
        tag = read_varint()
        num, wt = tag >> 3, tag & 7
        if wt == 0:
            out.append((num, 0, read_varint()))
        elif wt == 2:
            ln = read_varint()
            if i + ln > n:
                raise WireError("protobuf 长度非法")
            out.append((num, 2, bytes(buf[i:i + ln])))
            i += ln
        elif wt == 1:
            out.append((num, 1, bytes(buf[i:i + 8])))
            i += 8
        elif wt == 5:
            out.append((num, 5, bytes(buf[i:i + 4])))
            i += 4
        else:
            raise WireError("不支持的 protobuf 线型 %d" % wt)
    return out


def pb_first(fields, num, default=None):
    for f, _, v in fields:
        if f == num:
            return v
    return default


# ==================================================================== 登录 / 玩家

class BattleLogin:
    """战斗服登录用的 LoginData。sign、timestamp 是一次性的，不打印。"""

    def __init__(self, room_id, user_id, timestamp, sign, scene_host, scene_port, login_type, additional_json=""):
        self.room_id = room_id
        self.user_id = user_id
        self.timestamp = timestamp
        self.sign = sign
        self.scene_host = scene_host
        self.scene_port = scene_port
        self.login_type = login_type
        self.additional_json = additional_json

    def encode(self):
        b = (varint_field(1, self.room_id) + varint_field(2, self.user_id) + string_field(3, str(self.timestamp))
             + string_field(4, str(self.sign)) + string_field(100, str(self.scene_host))
             + varint_field(101, self.scene_port) + varint_field(200, self.login_type))
        if self.additional_json:
            b += string_field(201, self.additional_json)
        return b


class BattlePlayer:
    """玩家登录帧（方法 9）：1 对局内编号、2 名字、4 完整角色号。"""

    def __init__(self, entity_id, name, char_key):
        self.entity_id, self.name, self.char_key = entity_id, name, char_key

    @staticmethod
    def parse(content):
        try:
            f = pb_parse(content)
        except WireError:
            return None
        eid, key = pb_first(f, 1), pb_first(f, 4)
        if eid is None or key is None:
            return None
        name = pb_first(f, 2, b"")
        return BattlePlayer(eid, name.decode("utf-8", "replace") if isinstance(name, bytes) else "", key)


def loaded_body():
    """“加载完成”（方法 3）的正文：TCP 模式带 -1。"""
    return varint_field(1, -1)


def encode_idle(seq, render_time, frame_interval, latency=0):
    """Unity 格式的“原地不动”用户指令（TCP 方法 31）。

    布局：首字节 31 | 延迟 | seq i32 | renderTime i32 | 最新快照 seq i32 | 标志 0xBF | frameInterval | moveForward | moveRight
          | Buttons i32 | bagId<<5|weapon | yaw i16 | pitch i16（整数都是大端，视角是百分之一度）
    """
    b = bytearray()
    b.append(31)
    b.append(min(255, max(0, latency)))
    b += struct.pack(">iii", seq, render_time, 0)   # 最新快照 seq 填 0 = 不确认，服务端一直发完整快照
    b.append(0xBF)
    b.append(frame_interval & 0xFF)
    b.append(0)                      # moveForward
    b.append(0)                      # moveRight
    b += struct.pack(">I", 0)        # Buttons
    b.append(0)                      # bagId<<5 | weapon
    b += struct.pack(">hh", 0, 0)    # yaw, pitch
    return bytes(b)


# ==================================================================== 连接

class BattleConnection:
    """一条战斗服 TCP 连接：同步发方法 + 后台读线程，记录方法号计数、自己进玩家表、地图号和快照数。"""

    def __init__(self, sock, host, port):
        self.sock, self.host, self.port = sock, host, port
        self._wlock = threading.Lock()
        self._lock = threading.Lock()
        self._listeners = []
        self._closed = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="battle-read-%s:%s" % (host, port))
        self.frames = {}                 # 方法号 → 收到的帧数
        self.players = {}                # 对局内编号 → BattlePlayer
        self.map_id = None
        self.snapshots = 0
        self.login_ok = None
        self._login_ev = threading.Event()
        self._snap_ev = threading.Event()
        self.cmds_sent = 0               # 已发的用户指令条数（seq）
        self._idle = None
        self._reader.start()

    @classmethod
    def connect(cls, host, port, timeout=6.0):
        try:
            s = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise WireError("连不上战斗服 %s:%s（%s）" % (host, port, e))
        s.settimeout(None)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return cls(s, host, port)

    def listen(self, fn):
        """订阅收到的每一帧 fn(method, content)。在读线程里调，要快。"""
        with self._lock:
            self._listeners.append(fn)

    # ------------------------------------------------------------ 收发
    def send(self, method, content=None):
        b = varint_field(1, method) + (bytes_field(2, content) if content is not None else b"")
        data = struct.pack(">I", len(b)) + b
        with self._wlock:
            try:
                self.sock.sendall(data)
            except OSError as e:
                raise WireError("战斗服发送失败：%s" % e)

    def login(self, login, timeout=8.0):
        """发方法 2（LoginData），等方法 1 的登录结果。"""
        self.send(2, login.encode())
        if not self._login_ev.wait(timeout):
            raise WireError("战斗服没有回复登录结果（%d 秒）" % timeout)
        return bool(self.login_ok)

    def send_loaded(self):
        """发方法 3“加载完成”（TCP 模式带 -1）；之后服务端开始推快照。"""
        self.send(3, loaded_body())

    def start_idle_commands(self, hz=60):
        """每 1/hz 秒发一条“原地不动”用户指令（方法 31，Unity 格式）。不发用户指令的连接约 125～130 秒会被服务端断开。"""
        if self._idle:
            return

        def loop():
            t0 = last = time.time()
            nxt = t0
            seq = 0
            while not self._closed.is_set():
                step = 1.0 / hz
                now = time.time()
                if now < nxt:
                    time.sleep(min(nxt - now, 0.01))
                    continue
                interval = step if seq == 0 else now - last
                last = now
                nxt += step
                if nxt < now - 0.5:          # 落后太多（休眠、卡顿）就不补发
                    nxt = now + step
                seq += 1
                ct = int((now - t0) * 1000)  # renderTime：从第一条指令起的毫秒数
                fi = max(1, min(255, int(interval * 1000)))
                try:
                    self.send(CMD_METHOD_UNITY_TCP, encode_idle(seq, ct, fi))
                except WireError:
                    return
                self.cmds_sent = seq
        self._idle = threading.Thread(target=loop, daemon=True, name="battle-cmd-%s:%s" % (self.host, self.port))
        self._idle.start()

    def wait_snapshot(self, timeout=10.0):
        """等第一帧快照（方法 2，内容以 LZ4 开头）。"""
        return self._snap_ev.wait(timeout)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    # ------------------------------------------------------------ 读循环
    def _recv_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise WireError("战斗服关闭了连接")
            buf += chunk
        return bytes(buf)

    def _read_loop(self):
        try:
            while True:
                n = struct.unpack(">I", self._recv_exact(4))[0]
                if n <= 0 or n > 16 * 1024 * 1024:
                    raise WireError("战斗服给了非法帧长度 %d" % n)
                raw = self._recv_exact(n)
                f = pb_parse(raw)
                method = int(pb_first(f, 1, 0))
                content = pb_first(f, 2) or b""
                self.frames[method] = self.frames.get(method, 0) + 1
                if method == 1 and not self._login_ev.is_set():
                    try:
                        self.login_ok = any(a == 1 and v == 1 for a, _, v in pb_parse(content))
                    except WireError:
                        self.login_ok = False
                    self._login_ev.set()
                elif method == 2 and content[:1] == b"L":     # "LZ4" 压缩的快照
                    self.snapshots += 1
                    self._snap_ev.set()
                elif method == 9:
                    p = BattlePlayer.parse(content)
                    if p:
                        self.players[p.entity_id] = p
                elif method == 111 and self.map_id is None:
                    try:
                        v = pb_first(pb_parse(content), 1)
                        if v is not None:
                            self.map_id = int(v)
                    except WireError:
                        pass
                for fn in list(self._listeners):
                    fn(method, content)
        except Exception:  # noqa: BLE001  对端关闭、本端关闭、读错都走这里
            pass
        finally:
            self._closed.set()
            self._login_ev.set()
            try:
                self.sock.close()
            except OSError:
                pass
