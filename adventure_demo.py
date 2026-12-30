#!/usr/bin/env python3
"""自动进冒险并开一个关卡、连进战斗服的最小演示。

流程（每一步都是游戏客户端/服务端原生的请求和回调）：
    1. 4399 账号密码登录 → 大厅服握手 → 拿 token
    2. 大厅发 getGameChannelServerInfo("rpg", null) → 拿冒险服的地址和端口
    3. 连冒险服，发 enterRpgServer(token)
    4. 发 createRpgTeam(难度id) 建队（= 选好关卡难度）
    5. 发 startRpgMatch 开始挑战，收推送 callbackRpgTeamChangeStatus(1/2/3)
       和 callBackStartRpgGame(房间号, 战斗服地址, 端口, 时间戳, 签名)
    6. 大厅发 loginBattle(账号, 1) 取战斗服登录要用的 additionalJson（1 = Unity 引擎）
    7. 连战斗服（Unity 身份）：先开一条 fake 连接登录（方法 2，loginType=2）并保持，
       主连接再以 loginType=1 登录（方法 2）→ 加载完成（方法 3，-1）
       → 收到第一帧快照（方法 2，LZ4）= 已经在战斗里
       → 每 20 毫秒发一条“原地不动”的用户指令（方法 31，Unity 格式），挂 --hold 秒：
         不发用户指令的连接约 125～130 秒会被服务端断开
    8. 收尾：关战斗服连接、leaveRpgTeam 退队

运行：
    export SSJJ_ACCOUNT=你的4399账号  SSJJ_PASSWORD=你的密码
    python3 adventure_demo.py --zone 15 --diff 1011 --hold 10
不设环境变量时会提示输入（密码不显示）。

凭据只放内存，不打印、不落盘；开局签名也不打印。
"""
import argparse
import getpass
import os
import re
import sys
import time

from ssjj_battle import BattleConnection, BattleLogin, BattlePlayer, LOGIN_TYPE_FAKE, LOGIN_TYPE_UNITY
from ssjj_login import connect_any, login_lobby
from ssjj_wire import WireError

DEFAULT_ZONE = 15          # 电信八区
DEFAULT_DIFF = 1011        # 冒险主线「工业区01」，1 人难度，冒险 Lv.1 左右就能进

# createRpgTeam 的回包 code < 0 是拒绝（官方语言包 RPG_JOIN_TEAM_RET_-n）
CREATE_ERRORS = {
    -1: "关卡不存在", -2: "已经在别的队伍里", -3: "难度无效", -4: "队伍已满", -5: "队伍不存在",
    -6: "队伍不在等待状态", -7: "不是队长", -8: "人数超上限", -9: "密码错",
    -10: "冒险等级没到关卡要求", -11: "耐力（行动力）不足",
}
TEAM_STATUS = {0: "等待", 1: "匹配中", 2: "已匹配", 3: "游戏中"}
START_FAIL = {180: "冒险模式爆满", 181: "冒险模式爆满"}
HEART = "———"


def say(msg=""):
    print(msg, flush=True)


def _backup_ports(e):
    """Endpoint.metadata.backupPoints，形如 "2400,2401,2402"（备用端口，和主端口同一台机）。"""
    md = e.get("metadata")
    raw = None
    if isinstance(md, dict):
        raw = md.get("backupPoints")
    elif isinstance(md, list):
        for item in md:
            if isinstance(item, dict) and item.get("key") == "backupPoints":
                raw = item.get("value")
    if raw is None:
        return []
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    parts = re.split(r"[,\s]+", raw) if isinstance(raw, str) else [str(x) for x in raw]
    return [int(p) for p in parts if p.strip().isdigit()]


def rpg_candidates(ep):
    """从 callbackGetGameChannelServerInfo 的回包拆出冒险服候选地址。"""
    e = ep.param(1)
    if not isinstance(e, dict):
        raise WireError("getGameChannelServerInfo 的回包形状不对（没有 Endpoint 对象）")
    domain = str(e.get("domain") or "").strip()
    ip = str(e.get("ip") or "").strip()
    port = int(e.get("port") or 0)
    host = domain or ip
    if not host or not port:
        raise WireError("冒险服地址缺失：%r" % (e,))
    out = [(host, port)]
    if ip and ip != host:
        out.append((ip, port))
    for bp in _backup_ports(e):
        out.append((host, bp))
    seen, uniq = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def gcid_of(user_data):
    """全局角色号 = 运营商号×1e12 + 大区 loginId×1e8 + 区内角色号（官方 UserIdUtil.generateGCid）。冒险的战斗服登录用它当 userId。"""
    op = int(user_data.get("operatorId") or 0)
    li = int(user_data.get("loginId") or 0)
    cid = int(user_data.get("characterId") or 0)
    if not cid:
        raise WireError("大厅用户数据里没有 characterId")
    return op * 1_000_000_000_000 + li * 100_000_000 + cid


def main(argv=None):
    ap = argparse.ArgumentParser(description="自动进冒险、开一个关卡并连进战斗服（演示）")
    ap.add_argument("--zone", type=int, default=DEFAULT_ZONE, help="区号 sid，默认 %d（电信八区）" % DEFAULT_ZONE)
    ap.add_argument("--diff", type=int, default=DEFAULT_DIFF, help="难度 id（rpg_map_level_difficulty_client 的 id），默认 %d" % DEFAULT_DIFF)
    ap.add_argument("--keep-team", action="store_true", help="开战后不退队（默认会 leaveRpgTeam）")
    ap.add_argument("--hold", type=int, default=10, help="进战斗后发“原地不动”指令并挂着的秒数，默认 10；0 = 收到第一帧快照就退")
    a = ap.parse_args(argv)

    account = os.environ.get("SSJJ_ACCOUNT", "").strip()
    password = os.environ.get("SSJJ_PASSWORD", "")
    if not account:
        account = input("4399 账号: ").strip()
    if not password:
        password = getpass.getpass("4399 密码（不显示）: ")
    if not account or not password:
        say("没有账号或密码")
        return 2

    lobby = rpg = battle = fake = None
    try:
        # ---------------------------------------------------------- 1. 登录大厅
        say("[1/8] 4399 账号密码登录 → 大厅（区 %d）" % a.zone)
        lobby = login_lobby(account, password, a.zone, trace=lambda s: say("       " + s))
        ud = lobby.user_data
        role = "%s Lv.%s" % (ud.get("playerName") or "?", ud.get("lv") or "?")
        gcid = gcid_of(ud)
        say("      角色：%s，全局角色号 %d（token 已拿到，%d 字节）" % (role, gcid, len(lobby.token)))

        # ---------------------------------------------------------- 2. 找冒险服
        say("[2/8] 大厅取冒险服地址：getGameChannelServerInfo(\"rpg\")")
        ep = lobby.conn.call("getGameChannelServerInfo", {"callbackGetGameChannelServerInfo"}, "rpg", None)
        cands = rpg_candidates(ep)
        say("      冒险服候选：%s" % "、".join("%s:%d" % c for c in cands))

        # ---------------------------------------------------------- 3. 进冒险服
        say("[3/8] 连冒险服并进入：enterRpgServer(token)")
        rpg = connect_any(cands, trace=lambda s: say("       " + s))
        en = rpg.call("enterRpgServer", {"callbackEnterRpgServerSuccess"}, lobby.token)
        if en.param(0) is True:
            say("      已进入冒险服（服务器说上一局还没打完；下一局开战时服务端会重置队伍）")
        else:
            say("      已进入冒险服")
        rpg.start_heartbeat()

        # 冒险服的推送：匹配状态变化直接打印；开局/失败由下面的 call 等到
        def on_push(p):
            if p.name == "callbackRpgTeamChangeStatus":
                st = p.param(0)
                say("      推送 callbackRpgTeamChangeStatus(%s) → %s" % (st, TEAM_STATUS.get(st, "未知")))
            elif p.name == "callbackRpgUserChangeInGameServer":
                say("      推送 callbackRpgUserChangeInGameServer(%s)" % (p.param(0),))
        rpg.listen(on_push)

        # ---------------------------------------------------------- 4. 建队（选关）
        say("[4/8] 建队：createRpgTeam(%d)" % a.diff)
        t = rpg.call("createRpgTeam", {"callbackCreateRpgTeam"}, a.diff)
        code = t.param(0)
        if code == -2:                      # 上一局留下的队伍：退掉再建一次
            say("      返回 -2（已经在别的队伍里），先 leaveRpgTeam 再重试")
            rpg.call("leaveRpgTeam", {"callbackLeaveRpgTeam"}, timeout=8)
            t = rpg.call("createRpgTeam", {"callbackCreateRpgTeam"}, a.diff)
            code = t.param(0)
        if not isinstance(code, (int, float)) or code < 0:
            why = CREATE_ERRORS.get(int(code), "未知错误") if isinstance(code, (int, float)) else "回包格式不对"
            raise WireError("建队被拒（code=%s：%s）" % (code, why))
        team = t.param(1)
        if isinstance(team, dict):
            tid = team.get("teamId")
            if isinstance(tid, float) and tid.is_integer():
                tid = int(tid)
            say("      建队成功：队伍号 %s，状态 %s，人数上限 %s（整包较大，这里不展开）" % (
                tid, TEAM_STATUS.get(team.get("teamStatus"), team.get("teamStatus")), team.get("capacity")))
        else:
            say("      建队成功（code=%s）" % code)

        # ---------------------------------------------------------- 5. 开战
        say("[5/8] 开始挑战：startRpgMatch")
        r = rpg.call("startRpgMatch", {"callBackStartRpgGame", "callBackStartGameFail"}, timeout=25)
        if r.name == "callBackStartGameFail":
            fc = r.param(0)
            raise WireError("开战失败（code=%s：%s）" % (fc, START_FAIL.get(fc, "ERROR-%s" % fc)))

        room_id, bip, bport, timestamp, sign = (r.params + [None] * 5)[:5]
        say("      推送 callBackStartRpgGame：")
        say("        房间号（字符串）：%s" % room_id)
        say("        战斗服：%s:%s" % (bip, bport))
        say("        签名：<已隐藏，%d 字节>" % len(str(sign or "")))

        # ---------------------------------------------------------- 6. 战斗服登录附加串
        say("[6/8] 大厅取战斗服登录附加串：loginBattle(账号, 1)")
        lb = lobby.conn.call("loginBattle", {"callbackLoginBattle"}, lobby.username, 1)
        additional = str(lb.param(0) or "")
        say("      已取得 additionalJson（%d 字节）" % len(additional))

        # ---------------------------------------------------------- 7. 连战斗服进战斗（Unity 身份）
        say("[7/8] 连战斗服并进入（Unity 身份）：%s:%s" % (bip, bport))
        room_num = int(str(room_id))

        def make_login(login_type):
            return BattleLogin(room_id=room_num, user_id=gcid, timestamp=str(timestamp), sign=str(sign),
                               scene_host=str(bip), scene_port=int(bport), login_type=login_type,
                               additional_json=additional)

        fake = BattleConnection.connect(str(bip), int(bport))
        if not fake.login(make_login(LOGIN_TYPE_FAKE)):
            raise WireError("战斗服拒绝了 fake 连接登录（方法 1 的字段 1 不是 1）")
        say("      已连上战斗服：fake 连接登录成功（方法 2，loginType=2），保持连接")

        battle = BattleConnection.connect(str(bip), int(bport))
        say("      主连接已连上，发登录（方法 2，loginType=1 = Unity 身份）")

        def on_battle(method, content):
            if method == 9:
                p = BattlePlayer.parse(content)
                if p:
                    say("      战斗服推送 玩家登录（方法 9）：编号 %s，名字 %s，角色号 %s" % (p.entity_id, p.name, p.char_key))
            elif method == 111 and battle.map_id is not None:
                say("      战斗服推送 地图号（方法 111）：%s" % battle.map_id)
        battle.listen(on_battle)

        if not battle.login(make_login(LOGIN_TYPE_UNITY)):
            raise WireError("战斗服拒绝了主连接登录（方法 1 的字段 1 不是 1）")
        say("      战斗服登录成功（方法 1 回 1）")
        battle.send_loaded()
        say("      已发“加载完成”（方法 3，-1），等第一帧快照…")
        if not battle.wait_snapshot(10):
            raise WireError("10 秒内没等到战斗快照")
        me = next((p for p in battle.players.values() if p.char_key == gcid), None)
        say("      已在战斗中：地图号 %s，玩家表 %d 人%s" % (
            battle.map_id, len(battle.players),
            "（自己：编号 %s，名字 %s，角色号 %s）" % (me.entity_id, me.name, me.char_key) if me else ""))
        if a.hold > 0:
            say("      开始每 20 毫秒发一条“原地不动”用户指令（方法 31，Unity 格式，60Hz），挂 %d 秒…" % a.hold)
            battle.start_idle_commands(60)
            t0 = time.time()
            for i in range(1, a.hold + 1):
                time.sleep(max(0.0, t0 + i - time.time()))
                say("        战斗中 +%ds：快照累计 %d 帧，指令累计 %d 条" % (i, battle.snapshots, battle.cmds_sent))
            say("-> 已在战斗中挂了 %d 秒，连接没被断开。演示到此为止（只发原地不动指令，不移动不操作角色）。" % a.hold)
        else:
            say("-> 已进入战斗（--hold 0，不发用户指令也不挂着）。")

        # ---------------------------------------------------------- 8. 收尾
        say("[8/8] 收尾")
        battle.close()
        fake.close()
        say("      已断开战斗服（主连接 + fake 连接）")
        if not a.keep_team:
            try:
                rpg.call("leaveRpgTeam", {"callbackLeaveRpgTeam"}, timeout=6)
                say("      已退队（leaveRpgTeam）")
            except WireError as e:
                say("      退队没等到回包（不影响演示）：%s" % e)
        else:
            say("      保留队伍（--keep-team）")
        say(HEART)
        say("完成。")
        return 0
    except WireError as e:
        say("失败：%s" % e)
        return 1
    except KeyboardInterrupt:
        say("\n中断")
        return 130
    finally:
        for c in (battle, fake, rpg, lobby and lobby.conn):
            if c is not None:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
        time.sleep(0.2)


if __name__ == "__main__":
    sys.exit(main())
