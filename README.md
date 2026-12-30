# BattleTeams-AdventureDemo

生死狙击（4399）**冒险模式**的最小演示：用 4399 账号密码登录，自动进冒险服、建队选关、开始挑战，然后连进战斗服，直到收到第一帧战斗快照（已经在战斗里）为止。

只用 Python 标准库 + `cryptography`（登录页密码加密），没有第三方游戏库，也没有任何打包好的客户端。读完可以明白：

- 大厅服、冒险服怎么用同一套 APC 帧通信（4 字节长度 + zlib 标志 + AMF3 的 `common.net.APC`）
- 怎么从大厅拿到冒险服地址（`getGameChannelServerInfo("rpg")`），再 `enterRpgServer(token)` 进去
- 怎么建队选难度（`createRpgTeam(难度id)`）、开战（`startRpgMatch`）、从推送里拿到开局参数（`callBackStartRpgGame`）
- 怎么用开局参数连战斗服：`loginBattle` 取 `additionalJson` → Unity 身份连战斗服（fake 连接 + 主连接登录，方法 2）→ 加载完成（方法 3）→ 收快照（方法 2）
- 怎么不被当成挂机：每 20 毫秒发一条“原地不动”的用户指令（方法 31，Unity 格式）；不发约 125～130 秒会被服务端断开

## 运行

需要 Python 3.9+。

```bash
python3 -m pip install -r requirements.txt

export SSJJ_ACCOUNT=你的4399账号
export SSJJ_PASSWORD=你的密码
python3 adventure_demo.py --zone 15 --diff 1011 --hold 10
```

不设环境变量时会提示输入（密码不显示）。`--zone` 是区号 sid，默认 `15` = 电信八区；`--diff` 是难度 id，默认 `1011`（冒险主线「工业区01」，1 人难度，冒险等级 1 级左右就能进）；`--hold` 是进战斗后发“原地不动”指令并挂着的秒数（默认 10，0 = 收到第一帧快照就退）。

正常输出（示意）：

```
[1/8] 4399 账号密码登录 → 大厅（区 15）
       play-sid-15 → HTTP 302 → ...
       ...
      角色：某某某 Lv.22，全局角色号 …（token 已拿到，39 字节）
[2/8] 大厅取冒险服地址：getGameChannelServerInfo("rpg")
      冒险服候选：rpg-39.xxx.4399ssjj.com:2400、…:2401、…:2402
[3/8] 连冒险服并进入：enterRpgServer(token)
      已进入冒险服
[4/8] 建队：createRpgTeam(1011)
      建队成功：队伍号 …，状态 等待，人数上限 1（整包较大，这里不展开）
[5/8] 开始挑战：startRpgMatch
      推送 callbackRpgTeamChangeStatus(1) → 匹配中
      推送 callbackRpgTeamChangeStatus(2) → 已匹配
      推送 callbackRpgTeamChangeStatus(3) → 游戏中
      推送 callBackStartRpgGame：
        房间号（字符串）：…
        战斗服：xxx.ssjj.abd007.com:1808
        签名：<已隐藏，32 字节>
[6/8] 大厅取战斗服登录附加串：loginBattle(账号, 1)
      已取得 additionalJson（88 字节）
[7/8] 连战斗服并进入（Unity 身份）：xxx.ssjj.abd007.com:1808
      已连上战斗服：fake 连接登录成功（方法 2，loginType=2），保持连接
      主连接已连上，发登录（方法 2，loginType=1 = Unity 身份）
      战斗服登录成功（方法 1 回 1）
      已发“加载完成”（方法 3，-1），等第一帧快照…
      战斗服推送 地图号（方法 111）：100001
      战斗服推送 玩家登录（方法 9）：编号 1，名字 某某某，角色号 …
      已在战斗中：地图号 100001，玩家表 1 人（自己：编号 1，名字 某某某，角色号 …）
      开始每 20 毫秒发一条“原地不动”用户指令（方法 31，Unity 格式，60Hz），挂 10 秒…
        战斗中 +1s：快照累计 11 帧，指令累计 61 条
        ...
        战斗中 +10s：快照累计 100 帧，指令累计 600 条
-> 已在战斗中挂了 10 秒，连接没被断开。演示到此为止（只发原地不动指令，不移动不操作角色）。
[8/8] 收尾
      已断开战斗服（主连接 + fake 连接）
      已退队（leaveRpgTeam）
———
完成。
```

## 文件

| 文件 | 内容 |
|---|---|
| `adventure_demo.py` | 主流程 + 命令行：大厅 → 冒险服地址 → 进冒险服 → 建队 → 开始挑战 → 连战斗服进战斗 → 收尾 |
| `ssjj_login.py` | 4399 账号密码登录、Pauth 换大厅登录凭据、`hall_config.xml`、大厅握手 |
| `ssjj_wire.py` | AMF3 编解码、APC 帧、带心跳和“按回调方法名等回包”的 TCP 连接（大厅 / 冒险服用） |
| `ssjj_battle.py` | 战斗服连接：protobuf 最小编解码、LoginData、读帧（登录结果 / 快照 / 玩家列表 / 地图号）、用户指令编码（原地不动） |

## 协议摘要

### 大厅与冒险服（APC 帧：4 字节长度 + zlib 标志 + AMF3 APC）

1. **登录**：`ptlogin.4399.com` 账号密码加密后提交 → `Pauth` cookie → `my.4399.com/yxssjj/play-sid-{区号}` → 逐跳跳到 `lobby_truly.php` → 页面 `flashvars` 里取 `username/timestamp/sign/isadult/extParams/resurl_back`。
2. **大厅握手**（同一 TCP 连接）：`ping` → `getUserCharacterState` → `getPatchca` → `loginV3` → `getUserDataByLogin`，回包里的 `token` 给冒险服用。握手后每 20 秒发 `heartBeat`。
3. **冒险服地址**：大厅连接发 `getGameChannelServerInfo("rpg", null)` → `callbackGetGameChannelServerInfo(1, Endpoint)`，取 `domain/ip/port`；端口会漂，连不上时换 `metadata.backupPoints` 里的备用端口（2400/2401/2402）。
4. **进冒险服**：连上去发 `enterRpgServer(token)` → `callbackEnterRpgServerSuccess(bool)`。**同一账号只允许一条冒险连接**，再连一条旧的那条会被服务器关掉。
5. **建队（选关）**：`createRpgTeam(难度id)` → `callbackCreateRpgTeam(code, RpgTeamInfo)`。`code < 0` 是拒绝：-1 关卡不存在、-2 已在别的队伍、-3 难度无效、-4 队伍已满、-5 队伍不存在、-6 队伍不在等待状态、-7 不是队长、-8 人数超上限、-9 密码错、-10 冒险等级没到关卡要求、-11 耐力不足。
6. **开战**：`startRpgMatch` → 依次推 `callbackRpgTeamChangeStatus(1)/(2)/(3)`，然后推
   `callBackStartRpgGame(房间号字符串, 战斗服 ip, 端口, 时间戳, 签名)`；失败推 `callBackStartGameFail(code)`（180/181 = 冒险模式爆满）。拿到这条推送 = 关卡已经开了。

### 战斗服（帧：4 字节长度 + protobuf{1: 方法号, 2: 内容}）

7. **附加串**：大厅连接发 `loginBattle(登录账号, 1)` → `callbackLoginBattle(additionalJson)`。第二个参数 1 = Unity 引擎。
8. **登录（Unity 身份）**：连 `callBackStartRpgGame` 给的战斗服地址，按官方 Unity 客户端的做法开两条连接：
   - 先开 **fake 连接**，发方法 2 登录，`loginType` = 2，保持不断开；
   - 再开 **主连接**，发方法 2 登录，`loginType` = 1。
   两条连接的 `LoginData` protobuf 内容一样：
   - 1 `roomId`（房间号字符串转成数字）
   - 2 `userId` = **全局角色号**（`operatorId×1e12 + loginId×1e8 + characterId`，来自大厅 `getUserDataByLogin`），不是区内 `characterId`
   - 3 `timestamp`、4 `sign`（`callBackStartRpgGame` 给的）
   - 100 `sceneHost`、101 `scenePort`（战斗服地址和端口）
   - 200 `loginType`（2 = fake，1 = Unity 主连接）
   - 201 `additionalJson`
   回包方法 1：字段 1 = 1 表示登录成功。
9. **加载完成**：主连接发方法 3，内容 `varint_field(1, -1)`（TCP 模式）。之后服务端推：方法 111 地图号、方法 9 玩家登录（字段 1 对局内编号、2 名字、4 角色号）、方法 2 快照（内容以 `LZ4` 开头）。收到第一帧快照 = 已经在战斗里。
10. **不挂机**：发完“加载完成”后每 20 毫秒发一条用户指令（TCP 方法 31，60 Hz），没动作就发“原地不动”。Unity 格式一条：
    `首字节 31 | 延迟 | seq i32 | renderTime i32 | 最新快照 seq i32 | 标志 0xBF | frameInterval | moveForward | moveRight | Buttons i32 | bagId<<5|weapon | yaw i16 | pitch i16`（整数大端，视角是百分之一度；最新快照 seq 填 0 = 不确认，服务端一直发完整快照）。**不发用户指令的连接约 125～130 秒被服务端断开**。

## 边界

- 演示**停在战斗中挂着**：只发“原地不动”的用户指令，不移动、不开火、不解析快照内容、不连 UDP/RTMFP、不下载游戏资源。
- 不做建房/进别人的房（服务器对低等级账号常常不回包）、房间列表、装备养成。
- 难度 id 来自游戏配置表 `rpg_map_level_difficulty_client` 的 `id`，不是“关卡号”。换别的关卡需要自己查表填 `--diff`（冒险等级不够会返回 -10）。
- 4399 账号登录可能需要验证码（登录环境被风控时）；脚本会明确报错，不会绕过。请先确认账号在该区已有角色。
- 凭据只放内存，不打印、不落盘；开局签名也不打印。
- 仅供协议学习与研究，请用你自己的账号并遵守游戏的服务条款。
