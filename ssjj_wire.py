"""底层协议：AMF3 编解码、APC 帧、一条带心跳和按回调名等待的游戏 TCP 连接。

大厅服、冒险服（以及频道服、战斗服）都用这一套帧：
    4 字节大端长度 | 1 字节标志（0 原样，非 0 zlib）| AMF3 的 common.net.APC 对象
APC 只有 functionName 和 parameters，没有 requestId——回包靠回调方法名（callbackXxx）对应请求。
"""
import socket
import struct
import threading
import zlib


class WireError(Exception):
    """连接 / 协议层的可预期失败。消息直接给人看。"""


# ==================================================================== AMF3

MAX_DEPTH = 128


class Reader:
    """AMF3 解码。值映射：None / bool / int / float / str / bytes / list / dict。"""

    def __init__(self, data, pos=0):
        self.d = data
        self.p = pos
        self.strs, self.objs, self.traits = [], [], []
        self.depth = 0

    def _byte(self):
        if self.p >= len(self.d):
            raise WireError("AMF3 数据提前结束")
        b = self.d[self.p]
        self.p += 1
        return b

    def _u29(self):
        b = self._byte()
        if b < 0x80:
            return b
        r = b & 0x7F
        b = self._byte()
        if b < 0x80:
            return (r << 7) | b
        r = (r << 7) | (b & 0x7F)
        b = self._byte()
        if b < 0x80:
            return (r << 7) | b
        r = (r << 7) | (b & 0x7F)
        return (r << 8) | self._byte()      # 第 4 字节用满 8 位

    def _double(self):
        if self.p + 8 > len(self.d):
            raise WireError("AMF3 数据提前结束")
        v = struct.unpack(">d", self.d[self.p:self.p + 8])[0]
        self.p += 8
        return v

    def _string(self):
        h = self._u29()
        if not h & 1:
            return self.strs[h >> 1]
        n = h >> 1
        if n == 0:
            return ""
        if self.p + n > len(self.d):
            raise WireError("AMF3 字符串超出数据末尾")
        s = self.d[self.p:self.p + n].decode("utf-8", "replace")
        self.p += n
        self.strs.append(s)
        return s

    def value(self):
        m = self._byte()
        if m in (0x00, 0x01):
            return None
        if m == 0x02:
            return False
        if m == 0x03:
            return True
        if m == 0x04:
            v = self._u29()
            return v - 0x20000000 if v & 0x10000000 else v
        if m == 0x05:
            return self._double()
        if m == 0x06:
            return self._string()
        if m == 0x08:
            return self._date()
        if m == 0x09:
            return self._array()
        if m == 0x0A:
            return self._obj()
        if m == 0x0C:
            return self._bytes()
        raise WireError("不支持的 AMF3 类型 0x%x（位置 %d）" % (m, self.p - 1))

    def _date(self):
        h = self._u29()
        if not h & 1:
            return self.objs[h >> 1]
        v = self._double()
        self.objs.append(v)
        return v

    def _bytes(self):
        h = self._u29()
        if not h & 1:
            return self.objs[h >> 1]
        n = h >> 1
        if self.p + n > len(self.d):
            raise WireError("AMF3 ByteArray 超出数据末尾")
        v = bytes(self.d[self.p:self.p + n])
        self.p += n
        self.objs.append(v)
        return v

    def _array(self):
        h = self._u29()
        if not h & 1:
            return self.objs[h >> 1]
        n = h >> 1
        if n > len(self.d) - self.p:
            raise WireError("AMF3 数组个数 %d 超出剩余数据" % n)
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise WireError("AMF3 嵌套太深")
        lst = []
        idx = len(self.objs)
        self.objs.append(lst)
        assoc = None
        while True:                       # 关联部分（键值对，直到空串）
            k = self._string()
            if not k:
                break
            v = self.value()
            if assoc is None:
                assoc = {}
            assoc[k] = v
        for _ in range(n):
            lst.append(self.value())
        self.depth -= 1
        if assoc is None:
            return lst
        for i, v in enumerate(lst):       # 既有稠密又有键值：合成对象，稠密项用下标当键
            assoc[str(i)] = v
        self.objs[idx] = assoc
        return assoc

    def _obj(self):
        h = self._u29()
        if not h & 1:
            return self.objs[h >> 1]
        if not h & 2:
            names, dynamic = self.traits[h >> 2]
        else:
            if h & 4:
                raise WireError("不支持 Externalizable 对象")
            n = h >> 4
            if n > len(self.d) - self.p:
                raise WireError("AMF3 sealed 属性个数 %d 超出剩余数据" % n)
            self._string()                # 类名，读的时候用不到
            names = [self._string() for _ in range(n)]
            dynamic = bool(h & 8)
            self.traits.append((names, dynamic))
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise WireError("AMF3 嵌套太深")
        out = {}
        self.objs.append(out)
        for nm in names:
            out[nm] = self.value()
        if dynamic:
            while True:
                k = self._string()
                if not k:
                    break
                out[k] = self.value()
        self.depth -= 1
        return out


class Writer:
    """AMF3 编码，只写发请求要用的类型。字符串引用表去重，空串不进表。"""

    def __init__(self):
        self.b = bytearray()
        self.strs = {}

    def bytes(self):
        return bytes(self.b)

    def marker(self, m):
        self.b.append(m)

    def u29(self, value):
        v = value & 0x1FFFFFFF
        if v < 0x80:
            self.b.append(v)
        elif v < 0x4000:
            self.b += bytes([(v >> 7) | 0x80, v & 0x7F])
        elif v < 0x200000:
            self.b += bytes([((v >> 14) & 0x7F) | 0x80, ((v >> 7) & 0x7F) | 0x80, v & 0x7F])
        else:
            self.b += bytes([((v >> 22) & 0x7F) | 0x80, ((v >> 15) & 0x7F) | 0x80, ((v >> 8) & 0x7F) | 0x80, v & 0xFF])

    def string(self, s):
        if not s:
            self.u29(1)
            return
        i = self.strs.get(s)
        if i is not None:
            self.u29(i << 1)
            return
        raw = s.encode("utf-8")
        self.u29((len(raw) << 1) | 1)
        self.b += raw
        self.strs[s] = len(self.strs)

    def _double(self, v):
        self.b.append(0x05)
        self.b += struct.pack(">d", v)

    def value(self, v):
        if v is None:
            self.b.append(0x01)
        elif v is True:
            self.b.append(0x03)
        elif v is False:
            self.b.append(0x02)
        elif isinstance(v, int):
            if -0x10000000 <= v <= 0x0FFFFFFF:
                self.b.append(0x04)
                self.u29(v)
            else:
                self._double(float(v))
        elif isinstance(v, float):
            self._double(v)
        elif isinstance(v, str):
            self.b.append(0x06)
            self.string(v)
        elif isinstance(v, (bytes, bytearray)):
            self.b.append(0x0C)
            self.u29((len(v) << 1) | 1)
            self.b += v
        elif isinstance(v, (list, tuple)):
            self.b.append(0x09)
            self.u29((len(v) << 1) | 1)
            self.string("")
            for x in v:
                self.value(x)
        elif isinstance(v, dict):         # 匿名对象（全动态）
            self.b.append(0x0A)
            self.u29(0x0B)
            self.string("")
            for k, x in v.items():
                self.string(str(k))
                self.value(x)
            self.string("")
        else:
            raise WireError("不能编码 %s" % type(v).__name__)


# ==================================================================== APC 帧

class Apc:
    def __init__(self, name, params):
        self.name = name
        self.params = params

    def param(self, i, default=None):
        return self.params[i] if 0 <= i < len(self.params) else default


def build_apc(name, params):
    """functionName / parameters 是固定成员，isTrace 是动态属性；和真实客户端发的字节一样。"""
    w = Writer()
    w.marker(0x0A)
    w.u29((2 << 4) | 8 | 3)
    w.string("common.net.APC")
    w.string("functionName")
    w.string("parameters")
    w.value(name)
    w.value(list(params))
    w.string("isTrace")
    w.value(True)
    w.string("")
    return w.bytes()


def frame(payload, flag=0):
    return struct.pack(">IB", len(payload) + 1, flag) + payload


def parse_apc(body):
    """解一帧的正文（标志字节 + 载荷）。"""
    if not body:
        raise WireError("空帧")
    payload = zlib.decompress(body[1:]) if body[0] != 0 else body[1:]
    v = Reader(payload).value()
    if not isinstance(v, dict):
        raise WireError("收到的帧不是 APC 对象")
    name = v.get("functionName")
    if not isinstance(name, str):
        raise WireError("APC 没有 functionName")
    ps = v.get("parameters")
    return Apc(name, ps if isinstance(ps, list) else [])


MAX_FRAME = 16 * 1024 * 1024
CONNECT_TIMEOUT = 6.0
CALL_TIMEOUT = 15.0
HEARTBEAT_SEC = 20.0


class _Waiter:
    def __init__(self, expect):
        self.expect = expect
        self.event = threading.Event()
        self.result = None
        self.error = None


class Connection:
    """一条游戏 TCP 连接：同步 call + 后台读线程 + 20 秒心跳。"""

    def __init__(self, sock, host, port):
        self.sock, self.host, self.port = sock, host, port
        self._wlock = threading.Lock()      # 心跳和命令可能同时写，帧不能交错
        self._lock = threading.Lock()
        self._waiters = []
        self._listeners = []
        self._closed = threading.Event()
        self._closed_by_us = False
        self._beat = None
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="apc-read-%s:%s" % (host, port))
        self._reader.start()

    @classmethod
    def connect(cls, host, port, timeout=CONNECT_TIMEOUT):
        try:
            s = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise WireError("连不上 %s:%s（%s）" % (host, port, e))
        s.settimeout(None)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return cls(s, host, port)

    # ------------------------------------------------------------ 订阅推送
    def listen(self, fn):
        """订阅服务器的所有帧 fn(Apc)。"""
        with self._lock:
            self._listeners.append(fn)
        return lambda: self._remove(self._listeners, fn)

    def _remove(self, lst, fn):
        with self._lock:
            if fn in lst:
                lst.remove(fn)

    # ------------------------------------------------------------ 收发
    def send(self, name, *params):
        data = frame(build_apc(name, params))
        with self._wlock:
            try:
                self.sock.sendall(data)
            except OSError as e:
                raise WireError("发送失败：%s" % e)

    def call(self, name, expect, *params, timeout=CALL_TIMEOUT):
        """发请求，等名字在 expect（集合）里的回包；超时抛 WireError。"""
        w = _Waiter(set(expect))
        with self._lock:
            if self._closed.is_set():
                raise WireError("连接已断开")
            self._waiters.append(w)
        try:
            self.send(name, *params)
            if not w.event.wait(timeout):
                raise WireError("等 %s 的回包超时（%d 秒）" % (name, timeout))
            if w.error:
                raise WireError(w.error)
            return w.result
        finally:
            with self._lock:
                if w in self._waiters:
                    self._waiters.remove(w)

    def start_heartbeat(self):
        if self._beat:
            return

        def beat():
            while not self._closed.wait(HEARTBEAT_SEC):
                try:
                    self.send("heartBeat")
                except WireError:
                    return
        self._beat = threading.Thread(target=beat, daemon=True, name="apc-beat-%s:%s" % (self.host, self.port))
        self._beat.start()

    def close(self):
        self._closed_by_us = True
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
                raise WireError("对端关闭了连接")
            buf += chunk
        return bytes(buf)

    def _read_loop(self):
        cause = None
        try:
            while True:
                n = struct.unpack(">I", self._recv_exact(4))[0]
                if n <= 0 or n > MAX_FRAME:
                    raise WireError("非法帧长度 %d" % n)
                a = parse_apc(self._recv_exact(n))
                for fn in list(self._listeners):
                    fn(a)        # 先交给推送处理，再放行等回包的 call
                with self._lock:
                    for w in self._waiters:
                        if w.result is None and a.name in w.expect:
                            w.result = a
                            w.event.set()
                            break
        except Exception as e:  # noqa: BLE001  读错、对端关闭、被本端关闭都走这里
            cause = None if self._closed_by_us else e
        finally:
            self._closed.set()
            with self._lock:
                for w in self._waiters:
                    if w.result is None:
                        w.error = "连接已断开" + ("：%s" % cause if cause else "")
                        w.event.set()
            try:
                self.sock.close()
            except OSError:
                pass
