"""4399 账号密码登录 → 大厅登录 → 拿到大厅 token。

链路：
    账号密码 → ptlogin → Pauth cookie
    Pauth → play-sid → login.php → lobby.php → lobby_truly.php → 页面里的 flashvars（登录签名等）
    flashvars + {resurl}/config/hall_config.xml → 大厅服地址 → TCP 握手 → getUserDataByLogin → token

凭据只放内存、不打印、不落盘。密码按官方登录页的方式加密（AES-256-CBC，OpenSSL "Salted__" 包装），
需要 `pip install cryptography`。
"""
import base64
import hashlib
import http.cookiejar
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from ssjj_wire import Connection, WireError

CDN = "https://cdn.4399ssjj.com"
PLAY_URL = "https://my.4399.com/yxssjj/play-sid-"
UA_LOGIN = "Mozilla/5.0 (Windows NT 6.1; Win64; x64; rv:56.0) Gecko/20100101 Firefox/56.0"
UA_WEB = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
MICRO_VERSION = "1.0.1.475"
DEVICE_INFO = "50:EB:F6:24:FF:09"
PASSWORD_KEY = b"lzYW5qaXVqa"
PT_BASE = "https://ptlogin.4399.com/ptlogin"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Http:
    """不跟随跳转的 GET/POST，带 cookie 罐（4399 回的跳转头是小写 location，逐跳手动走）。"""

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect())

    def request(self, url, data=None, headers=None, ua=UA_LOGIN, cookie=None, timeout=30):
        hdrs = {"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9"}
        if cookie:
            hdrs["Cookie"] = cookie
        if headers:
            hdrs.update(headers)
        body = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
        last = None
        for _ in range(2):
            try:
                try:
                    r = self.opener.open(urllib.request.Request(url, data=body, headers=hdrs), timeout=timeout)
                except urllib.error.HTTPError as e:
                    r = e
                h = {k.lower(): v for k, v in r.headers.items()}
                return r.status if hasattr(r, "status") else r.code, h, r.headers.get_all("Set-Cookie") or [], r.read()
            except (urllib.error.URLError, OSError) as e:
                last = e
        raise WireError("请求失败 %s: %s" % (url.split("?")[0], last))

    def cookie(self, name):
        for c in self.jar:
            if c.name == name:
                return c.value
        return None


class Creds:
    """Pauth 换到的游戏登录凭据（大厅 loginV3 用）。repr 里不带签名。"""

    def __init__(self, username, timestamp, sign, is_adult, ext, res_url):
        self.username, self.timestamp, self.sign = username, timestamp, sign
        self.is_adult, self.ext, self.res_url = is_adult, ext, res_url

    def __repr__(self):
        return "Creds(账号 %s)" % self.username


# ------------------------------------------------------------------ 账号密码 → Pauth

def _derive_key_iv(password, salt, key_len=32, iv_len=16):
    out, prev = b"", b""
    while len(out) < key_len + iv_len:
        prev = hashlib.md5(prev + password + salt).digest()
        out += prev
    return out[:key_len], out[key_len:key_len + iv_len]


def encrypt_password(plain):
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        raise WireError("缺少 cryptography 模块：python3 -m pip install cryptography")
    salt = os.urandom(8)
    key, iv = _derive_key_iv(PASSWORD_KEY, salt)
    raw = plain.encode("utf-8")
    pad = 16 - len(raw) % 16
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(raw + bytes([pad]) * pad) + enc.finalize()
    return base64.b64encode(b"Salted__" + salt + ct).decode("ascii")


def password_login(account, password):
    """4399 账号密码登录，返回 Pauth。要验证码或失败抛 WireError。"""
    h = Http()
    h.request(PT_BASE + "/loginFrame.do", ua=UA_WEB)
    form = [
        ("loginFrom", "uframe"), ("postLoginHandler", "refreshParent"), ("layoutSelfAdapting", "true"), ("externalLogin", "qq"),
        ("displayMode", "embed"), ("layout", "vertical"), ("bizId", ""), ("appId", "u4399"), ("gameId", ""),
        ("css", "https://uc.img4399.com/root/css/ptlogin.css?8928ab0"), ("redirectUrl", ""), ("mainDivId", "popup_login_div"),
        ("includeFcmInfo", "false"), ("level", "0"), ("regLevel", "4"), ("userNameLabel", "4399用户名"),
        ("userNameTip", "请输入4399用户名"), ("welcomeTip", "欢迎回到4399"), ("sec", "1"),
        ("password", encrypt_password(password)), ("iframeId", "popup_login_frame"), ("username", account), ("autoLogin", "on"),
    ]
    st, _, _, body = h.request(PT_BASE + "/login.do?v=1", data=form, ua=UA_WEB, headers={
        "Origin": "https://ptlogin.4399.com", "Referer": PT_BASE + "/loginFrame.do",
        "Content-Type": "application/x-www-form-urlencoded"})
    pauth = h.cookie("Pauth")
    if not pauth:
        text = body.decode("utf-8", "replace")
        if "captcha" in text.lower() or "验证码" in text:
            raise WireError("账号登录需要验证码（登录环境被风控），先在官方客户端登录一次或稍后再试")
        raise WireError("账号密码登录失败（HTTP %d）" % st)
    return pauth


# ------------------------------------------------------------------ Pauth → 大厅登录凭据

_FLASHVAR = re.compile(r"flashvars\.(\w+)\s*=\s*'([^']*)';")


def _json_str(raw, key):
    """extParams 是 URL 编码、且内部引号被转义成 \\" 的 JSON，先还原再取字符串字段。"""
    j = urllib.parse.unquote_plus(raw).replace('\\"', '"')
    m = re.search('"' + re.escape(key) + r'"\s*:\s*"([^"]*)"', j)
    return m.group(1).replace("\\/", "/") if m else ""


def parse_flashvars(text):
    """lobby_truly.php 页面里逐行的 flashvars.key = 'value'; → 字典。同名键后出现的覆盖前面的。"""
    params = {}
    for line in text.splitlines():
        if "wdapp.isAirMicroClient" in line:   # 遇到 AIR 分支标记那一行就停
            break
        m = _FLASHVAR.search(line)
        if m:
            params[m.group(1)] = urllib.parse.unquote_plus(m.group(2))
    return params


def fetch_flashvars(pauth, zone, trace=lambda s: None):
    """Pauth → 这个区大厅页面里原始的 flashvars。trace 只记跳转路径和状态码，不记参数。"""
    def hop(name, st, loc):
        trace("%s → HTTP %s%s" % (name, st, (" → " + loc.split("?")[0]) if loc else ""))

    h = Http()
    play = PLAY_URL + str(zone)
    st, hd, _, _ = h.request(play, cookie="Pauth=" + pauth)
    hop("play-sid-%s" % zone, st, hd.get("location"))
    if not hd.get("location"):
        raise WireError("play-sid-%s 返回 %s，没有跳转（Pauth 失效？或者 4399 在维护）" % (zone, st))
    login_url = urllib.parse.urljoin(play, hd["location"])
    if urllib.parse.urlparse(login_url).path.endswith("/restrict"):
        raise WireError("这个账号被防沉迷限制了，进不了游戏")

    st, hd, sc, _ = h.request(login_url)
    hop("login.php", st, hd.get("location"))
    if st == 200 and not hd.get("location"):      # 新区会回「选择生死狙击1 / RPG2」分支页；选 RPG1 重发
        login_url += ("&" if "?" in login_url else "?") + "rpgType=1"
        st, hd, sc, _ = h.request(login_url)
        hop("login.php（选 RPG1）", st, hd.get("location"))
    if not hd.get("location"):
        if not urllib.parse.urlparse(login_url).path.endswith("/login.php") and st < 500 and st not in (408, 429):
            raise WireError("Pauth 无效或已过期，请重新登录 4399 取一个新的")
        raise WireError("login.php 返回 %s，没有跳转（4399 的问题，不一定是 Pauth 失效）" % st)
    lobby = urllib.parse.urljoin(login_url, hd["location"])
    cookies = "; ".join(c.split(";")[0] for c in sc)

    st, hd, _, _ = h.request(lobby, cookie=cookies or None)
    hop("lobby.php", st, hd.get("location"))

    truly = lobby.replace("lobby.php", "lobby_truly.php")
    truly += ("&" if "?" in truly else "?") + "_weapp=1"
    cookie = "ssjj_isMicroClient=1; ssjj_microVersion=%s; ssjj_deviceInfo=%s; ssjj_lobbyScale=1" % (MICRO_VERSION, DEVICE_INFO)
    if cookies:
        cookie += "; " + cookies
    st, hd, _, body = h.request(truly, cookie=cookie)
    hop("lobby_truly.php", st, hd.get("location"))
    if st != 200:
        raise WireError("lobby_truly 返回 %s" % st)
    return parse_flashvars(body.decode("utf-8", "replace"))


def fetch_creds(pauth, zone, trace=lambda s: None):
    """Pauth 换这个区的登录凭据。"""
    params = fetch_flashvars(pauth, zone, trace)
    username = params.get("username")
    if not username:
        raise WireError("页面里没有 flashvars（页面改版，或者被跳到了异常页）")
    ext = params.get("extParams", "")
    try:
        is_adult = int(params.get("isadult", "0").strip())
    except ValueError:
        is_adult = 0
    return Creds(
        username=username, timestamp=params.get("timestamp", ""), sign=params.get("sign", ""), is_adult=is_adult,
        # 字段顺序和官方一致: loginUrl, clientIp, isMicroClient, microVersion, deviceInfo
        ext={"loginUrl": _json_str(ext, "loginUrl"), "clientIp": _json_str(ext, "clientIp"),
             "isMicroClient": 1, "microVersion": MICRO_VERSION, "deviceInfo": DEVICE_INFO},
        res_url=params.get("resurl_back", "").rstrip("/"),
    )


# ------------------------------------------------------------------ 大厅

def hall_candidates(base):
    """官方客户端读 {resurl}/config/hall_config.xml 里的 <servers>（host:port|host:port|...）。"""
    st, _, _, body = Http().request("%s/config/hall_config.xml?%d" % (base, int(time.time() * 1000)), ua=UA_WEB)
    if st != 200:
        raise WireError("hall_config.xml 返回 %s" % st)
    m = re.search(r"<servers>\s*([^<]*?)\s*</servers>", body.decode("utf-8", "replace"))
    if not m:
        raise WireError("hall_config.xml 里没有 <servers>")
    out = []
    for s in m.group(1).split("|"):
        s = s.strip()
        i = s.rfind(":")
        if i > 0 and s[i + 1:].isdigit():
            out.append((s[:i], int(s[i + 1:])))
    if not out:
        raise WireError("hall_config.xml 的 <servers> 是空的")
    return out


def connect_any(candidates, trace=lambda s: None):
    """按顺序连候选地址，返回第一条连上的连接。"""
    errs = []
    for host, port in candidates:
        try:
            c = Connection.connect(host, port)
            trace("连上 %s:%s" % (host, port))
            return c
        except WireError as e:
            errs.append(str(e))
            trace(str(e))
    raise WireError("候选地址都连不上：" + "；".join(errs[:4]))


def handshake(c, creds):
    """大厅握手：ping → getUserCharacterState → getPatchca → loginV3 → getUserDataByLogin。"""
    c.call("ping", {"ping"})
    args = (creds.username, creds.timestamp, creds.is_adult, creds.sign, creds.ext)
    cs = c.call("getUserCharacterState", {"callbackGetUserCharacterState"}, *args)
    if cs.param(0) is not True:
        raise WireError("这个游戏账号在此区没有角色（先进官方客户端创个角色）")
    pc = c.call("getPatchca", {"callbackGetPatchca"}, *args)
    p0 = pc.param(0)
    if isinstance(p0, (bytes, bytearray)) and len(p0) > 0:
        raise WireError("这个账号登录需要验证码，先在官方客户端登录一次")
    lg = c.call("loginV3", {"callBackLoginV3"}, creds.username, 1, creds.timestamp, creds.sign, creds.is_adult, creds.ext, None)
    rc = lg.param(0)
    if rc != 1:
        raise WireError("这个游戏账号在此区被封禁" if rc == 4 else "游戏服务器拒绝登录（返回码 %s）" % rc)
    ud = c.call("getUserDataByLogin", {"callBackGetUserDataByLogin"})
    data = ud.param(0)
    return data if isinstance(data, dict) else {}


class Lobby:
    """一次大厅登录：conn（保持心跳）+ 用户数据（含 token）。用完 close()。"""

    def __init__(self, zone, conn, user_data, username):
        self.zone, self.conn, self.user_data, self.username = zone, conn, user_data, username

    @property
    def token(self):
        return str(self.user_data.get("token") or "")

    def close(self):
        self.conn.close()


def login_lobby(account, password, zone, trace=lambda s: None):
    """账号密码 → 登录这个区的大厅。"""
    pauth = password_login(account, password)
    trace("账号密码登录成功，拿到 Pauth")
    creds = fetch_creds(pauth, zone, trace)
    trace("取到大厅登录凭据（账号 %s）" % creds.username)
    base = creds.res_url or "%s/s%d" % (CDN, zone)
    cands = hall_candidates(base)
    trace("大厅候选 %d 个" % len(cands))
    conn = connect_any(cands, trace)
    try:
        user_data = handshake(conn, creds)
        trace("大厅握手完成")
        conn.start_heartbeat()
        return Lobby(zone, conn, user_data, creds.username)
    except BaseException:
        conn.close()
        raise
