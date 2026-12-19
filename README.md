> ⚠️ **本 Mod 可能造成存档损坏。发现进度异常，请立即求助你的 Agent。**
>
> 本项目内置了存档保护和恢复机制，但不保证 100% 可靠，尤其是在同时使用其他 Mod 的情况下。就我个人而言，只有在项目开发最早期遇到过一次无法恢复存档、只能重新开始游戏的情况。
>
> 建议使用前先手动备份存档。遇到问题时，可以把[备份位置和恢复方法](#save-protection)发给你的 Agent。

<div align="center">

# 🍷 The Tipsy Goddess · 酒鬼女神的酒诡 AI 扩展 Mod

**让真正的大模型坐到酒桌对面——和梵·醺儿边喝、边聊、边催眠、边讨价还价。**

[![Game](https://img.shields.io/badge/Game-PUKEY%20GODDESS%20SHOT%20TRICK-c93b6b?style=flat-square)](https://store.steampowered.com/app/4150720)
[![Engine](https://img.shields.io/badge/UE%205.8-RE--UE4SS%20Lua-5a3e85?style=flat-square)](scripts/ue4ss_setup/README.md)
[![Protocol](https://img.shields.io/badge/MCP-Protocol%20v1.2-2d7d6f?style=flat-square)](docs/protocol.md)
[![License](https://img.shields.io/badge/License-Non--Commercial%20%7C%20AS%20IS-444444?style=flat-square)](LICENSE)

[📌 近期更新](#updates) · [🎬 催眠皮肤与演出](#previews) · [🎲 酒桌操作](#table-controls) · [🚀 安装与升级](#install) · [🛡️ 存档保护](#save-protection) · [🛠️ 开发者与命令行](#developer)

<br/>

<img src="docs/media/showcase_modes.jpg" width="100%" alt="游戏内「模式与纯对战」界面：原生 / 混沌 / 地狱三档模式与催眠牌、吧台交易、这杯我敢留入口"/>

*▲ 无缝融入原版菜单的「模式与纯对战」总览页：三档规则、玩法图鉴、连接控制与纯对战配置一站切换*

</div>

---

<a id="updates"></a>

## 📌 近期更新

**从 v2.2 升级？** [更新仓库并重新部署](#upgrade)后，在游戏内按 **F5 → 连接与控制 → 催眠卡皮肤** 即可切换。只更新仓库，游戏目录里的旧脚本和视频不会跟着变。

- **催眠卡**　默认使用动态爱心，也可切回原版漩涡。手牌和判定演出使用同一套皮肤，[成功和失败都有对应动画](#previews)。
- **「吻我！」和反制**　更新接吻与「呕吐之吻」平分短片。修复播放中途可能被打断的问题，让接吻画面淡到全黑再回到酒桌。
- **地狱模式**　梵偷看时你也能看牌、进入选杯。出牌或锁杯会关掉她本桌的偷看和主动推杯窗口。
- **指定酒杯**　「选这个！」可以点酒杯或下方标签。「这回合你先选！」会把提示放在杯下，方便看清梵拿走的酒。
- **原生酒诡卡**　合入 [PR #1](https://github.com/yuchen-ya/tipsy-goddess-mcp/pull/1)，修复「查验」动画后可能卡住、无法继续选杯的问题。[玩家席超时处理](#trick-timeout)

## ✨ 模组亮点

本 Mod 为《**PUKEY GODDESS SHOT TRICK（酒鬼女神的酒诡）**》打造了完整的 **AI 接管与玩法扩展系统**。通过 RE-UE4SS 接入本地双席位 MCP 服务，你可以接入任意支持 MCP 的外部大模型，用三种姿势逛地狱酒吧：

- 🥂 **真人 vs AI 梵**：只接入女神席位。她会根据桌上的酒、你的出牌和你打字说的话实时吐槽、演戏、诈唬，并自动匹配游戏原版配音。
- 🤖 **AI 替你出手**：打开「由 AI 替我出手」，让智能体坐上玩家席替你打牌喝酒。
- 🔥 **双 AI 同桌拼酒**：两个独立模型分别坐上玩家席与女神席，**严格战争迷雾隔离**（互不偷看底牌和未知酒杯），看两个 AI 互相读心与嘴炮。

| 游戏模式 | 适合场景 | 核心体验 |
| :--- | :--- | :--- |
| **原生** | 回归原版 | 原版女神逻辑与原版数值，可随时在游戏内一键切回。 |
| **混沌** *(推荐)* | 剧情与互动 | AI 女神实时对话、**「催眠」王牌卡**、**吧台买台词**、主规则冷却与改签退款。查验沿用原版几率，「选这个」不封顶。 |
| **地狱** | 读牌与心理博弈 | 在混沌基础上开放 **洗杯时偷看**、**「这杯我敢留」推杯赌局**、**付费推杯 & 闭眼交易**；查验额外揭杯降为 `20% / 35% / 50%`，「选这个」正增醉封顶女神上限 30%。 |

---

<a id="previews"></a>

## 🎬 演出与实机预览

### 🔮 一张催眠卡，两套演出

按 **F5 → 连接与控制 → 催眠卡皮肤**，点击这一行即可在「动态爱心」与「原版漩涡」之间切换。选择保存在本机，重启后仍然生效。皮肤只改变画面，获得方式、醉酒门槛和成功率相同。

<table>
  <tr>
    <th width="28%">手牌</th>
    <th width="72%">出牌演出</th>
  </tr>
  <tr>
    <td align="center">
      <img src="docs/media/hypnosis_heart.gif" width="152" alt="粉白波纹向外扩散，爱心随节奏跳动"/>
      <br/><b>动态爱心</b> · 默认
    </td>
    <td align="center">
      <img src="docs/media/hypnosis_success.gif" width="100%" alt="爱心卡飞入，消散成漩涡，梵的双眼出现螺旋"/>
      <br/><b>成功后进入四选一</b> · <a href="ue4ss_mod/TipsyGoddessMCP/assets/hypnosis-success-heart.mp4">成功短片</a> / <a href="ue4ss_mod/TipsyGoddessMCP/assets/hypnosis-fail-heart.mp4">失败短片</a>
    </td>
  </tr>
  <tr>
    <td align="center">
      <img src="ue4ss_mod/TipsyGoddessMCP/assets/hypnosis_card.png" width="152" alt="酒红色原版漩涡催眠卡"/>
      <br/><b>原版漩涡</b>
    </td>
    <td align="center">
      <img src="docs/media/hypnosis_fail.gif" width="100%" alt="原版漩涡卡飞入，梵恢复清醒，催眠失败"/>
      <br/><b>失败后返回手牌</b> · <a href="ue4ss_mod/TipsyGoddessMCP/assets/hypnosis-success-v8.1.mp4">成功短片</a> / <a href="ue4ss_mod/TipsyGoddessMCP/assets/hypnosis-fail-v8.1.mp4">失败短片</a>
    </td>
  </tr>
</table>

**怎么拿牌？** 选混沌或地狱模式，让 AI 接管女神。喝下阿斯莫德杏仁酒且未爆吐，有 **75%** 几率拿到催眠卡。没持牌时，每平安干杯 **4 次**保底获得一张。最多持有一张，每桌限用一次。

**怎么看演出？** 关闭「加速演出」，在出牌阶段点击卡牌或按 **H**。成功后[选择一个效果](#hypnosis-choices)，失败会得到一张「烂醉 Lv.1」。聊天框里的「用催眠卡发送」走台词催眠，不会打开四选一。

<p align="center">
  <img src="docs/media/showcase_hand.jpg" width="92%" alt="催眠牌原生融入 8 张手牌与弃牌界面实机截图"/>
  <br/><sub>▲ 原版漩涡实机示例。催眠卡占一个手牌位，悬停可查看当前成功率与醉酒门槛，满手时可在弃牌界面选择它。</sub>
</p>

---

### 💋 专属剧情演出：「吻我！」与「呕吐之吻」反制

每局只能选一次「吻我！」。黑场台词结束后播放接吻短片，双方跳过喝酒，醉酒比例较低的一方追平较高的一方，最多到自身上限减 1。此后本局每次「呕吐之吻」都有一半概率由双方平分玩家的正增醉量，另一半概率全部转给梵。

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/media/kiss_me.gif" width="100%" alt="吻我专属演出 GIF"/>
      <br/><sub><a href="ue4ss_mod/TipsyGoddessMCP/assets/kiss-me-polished.mp4"><b>「吻我！」v4</b> · 完整版 8 秒</a></sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/media/pukey_counter.gif" width="100%" alt="呕吐之吻反制演出 GIF"/>
      <br/><sub><a href="ue4ss_mod/TipsyGoddessMCP/assets/pukey-counter.mp4"><b>「呕吐之吻」平分反制</b> · 完整版 12.25 秒</a></sub>
    </td>
  </tr>
</table>

---

### 👁️ 地狱模式心理战：偷看与「这杯我敢留」

地狱模式下，梵每桌最多偷看一次三杯原酒。她可以在洗杯动画中提前做决定。你可以照常看牌、进入选杯界面，出牌或锁杯就会立即关闭她的偷看和主动推杯窗口。她若偷看成功，等杯子落稳后，你会看到左上角的粉红眼睛和顶部横幅。横幅淡出后，眼睛会保留到本回合结束。选规则、有规则生效或已成交「买闭眼」的这桌，她不能偷看。

梵还可以把一杯酒推到你面前，发起 **「这杯我敢留」**。

- 你**直接喝别杯**（不出任何牌）→ **反锁成功！** 她必须当场喝下自己推出的那杯；
- 你**先出了任意牌** → 承诺作废，有 **30%** 概率触发「扫兴」（梵诡槽 +1）。

<table>
  <tr>
    <td width="58%" align="center">
      <img src="docs/media/showcase_peek.jpg" width="100%" alt="地狱模式女神偷看实机截图"/>
      <br/><sub>▲ 左上角偷看标识 + 顶部横幅提示 + AI 梵实时放话</sub>
    </td>
    <td width="42%" align="center">
      <img src="ue4ss_mod/TipsyGoddessMCP/assets/settings_dare.png" width="100%" alt="这杯我敢留横幅"/>
      <br/><sub><b>「这杯我敢留」</b>地狱限定推杯赌局</sub>
      <br/><br/>
      <img src="ue4ss_mod/TipsyGoddessMCP/assets/settings_trade.png" width="100%" alt="吧台交易横幅"/>
      <br/><sub><b>「吧台交易」</b>点右下角入口或按 <code>B</code> 买台词 / 逼推杯 / 买闭眼</sub>
    </td>
  </tr>
</table>

---

### 🖥️ 模式菜单、鼠标聊天与吧台交易

在标题界面或游戏菜单点 **「模式与纯对战」**，也可以在对局中按 **`F5`** 打开。聊天和交易都可以用鼠标操作，原有快捷键仍然可用。

<p align="center">
  <img src="docs/media/showcase_title.jpg" width="88%" alt="游戏标题页原生融入「模式与纯对战」入口"/>
  <br/><sub>▲ 原生标题界面直接接入「模式与纯对战」，一键开启满级全卡纯对战或带着 AI 进剧情</sub>
</p>

---

<a id="table-controls"></a>

## 🎲 酒桌操作速查

### 左下角「说」怎么用？

在混沌或地狱模式的酒桌上，点左下角圆形 **「说」** 按钮或按 `T` 打开聊天框。点左侧的「对 双方」或按 `F7`，可以在双方、女神、我方 AI 之间切换。

- **普通聊天**　输入文字后点「发送」或按 `Enter`，不消耗催眠卡。点输入框外或按 `Esc` 关闭。
- **台词催眠**　「说」的外圈变紫时，表示你现在可以用催眠卡。点「用催眠卡发送」才会出牌。想让梵说原话，可以输入 `请说“这杯算我输”`。

「说」会在聊天框、菜单、查看手牌、弃牌和催眠演出期间隐藏。标题页、原生模式和 3D 酒吧探索中也不显示。

### 右下角怎么开价？

真人操作玩家席、AI 接管女神后，右下角会在可以交易时显示入口。**「余2」表示本局还可成交两笔**，每桌只能开价一次。硬币不足 10 枚、次数用完或上一笔还没谈完时，入口会隐藏。

| 时机 | 点哪里 | 可以谈什么 |
| :--- | :--- | :--- |
| 确认酒组前 | **买闭眼** 或 `B` | 仅限地狱模式且本桌允许偷看。成交后换酒也要闭眼。还没成交就确认酒组，会免费撤单。 |
| 出牌阶段 | **吧台交易** 或 `B` | 混沌和地狱都能「买台词」。地狱模式还可选「逼推杯」，由梵挑杯。 |

1. 在「吧台酒账」上选交易类型，用 **−50、−10、+10、+50** 调价，最低 10 币。买台词要填写内容，推杯和闭眼可以留空。
2. 点 **「开价」** 或按 `Enter`。也可以直接输入 `60 币，“这杯我敢喝”` 指定价格和原话。文字最多 40 字，成对引号内的原话限 1–20 字。提交前可点「取消」或按 `Esc`。
3. 梵有 20 秒回应，最多还价一次。看到「梵的还价」后，15 秒内点 **「成交」**（`Enter`）或 **「算了」**（`Esc`）。只有成交才扣币。谈价时直接选定酒杯会撤单。

### 其他常用操作

| 操作 | 功能说明 |
| :--- | :--- |
| **`F5`** | 打开「模式与纯对战」菜单，切换模式和催眠卡皮肤、查看玩法图鉴、复制 MCP 地址或配置纯对战。 |
| **`H`** 或点击卡牌 | 打出「催眠」王牌卡（基础门槛 8 醉酒度，脑雾时 28；A/B/C 阶段基础成功率 `55% / 65% / 80%`，成功降低 10 个百分点、失败提高 10 个百分点 并得一张烂醉，范围 `[30%, 90%]`，换阶段重置）。 |

<a id="hypnosis-choices"></a>

### 催眠成功后的四选一

| 选项 | 效果 |
| :--- | :--- |
| **这回合你先选！** | 梵先挑一杯并**立刻亮出杯里的酒**，你再从剩下两杯中选。 |
| **选这个！** | 点击酒杯或杯下的「选这杯」为梵指定一杯，再选自己的酒（地狱模式正增醉量上限为梵酒量上限的 30%，向下取整）。 |
| **吻我！** *(每局一次)* | 醉酒比例较低的一方追平较高的一方（向上取整，最多至自身上限减 1），本桌直接结算；之后本局每次「呕吐之吻」一半概率全转给梵，一半双方平分。 |
| **你别喝了！** | 梵跳过饮酒、梵诡槽填满并在桌末自主提案；你未爆吐可得 **200 金币**。她会暴走到下一桌结束，并收走下一桌首次免费换酒。 |

> 完整数值、加浓保底、改签退款及边界细则见 [完整规则书](data/rules.md) 与 [玩法实现文档](docs/directive_system_design.md)。

---

<a id="install"></a>

## 🚀 安装与升级

<a id="upgrade"></a>

### 已经装过 Mod

退出游戏并[备份存档](#save-protection)。如果用 Git 安装，在仓库的 `main` 分支运行以下命令。用 ZIP 安装的玩家请先下载并解压最新版，在新目录里跳过第一行。

```powershell
git pull --ff-only
uv sync --locked --extra dev --python 3.12
.\scripts\ue4ss_setup\deploy_mod.ps1
```

部署会同步游戏目录下的 `Scripts` 和 `assets`，并移除这两个目录中仓库没有的文件。自制素材请先另存。重启游戏后，按 **F5 → 连接与控制**，看到「催眠卡皮肤」即可确认新菜单已加载。若菜单已更新但出牌仍显示旧卡面，请[核对部署的素材](docs/hypnosis_animation_brief.md#skin-files)。

### 首次安装

**前置要求**：Windows + 正版 Steam《**PUKEY GODDESS SHOT TRICK**》+ [uv](https://docs.astral.sh/uv/)（Python 包管理器）。

#### 第 1 步：下载并部署 Mod

**先关闭游戏并手动备份存档**，确认备份已保存在独立位置。[下载 main 分支 ZIP](https://github.com/yuchen-ya/tipsy-goddess-mcp/archive/refs/heads/main.zip) 并解压，或用 Git 克隆本仓库。在包含 `pyproject.toml` 的目录中打开 PowerShell，执行以下命令。

```powershell
uv sync --locked --extra dev --python 3.12

# 首次安装 RE-UE4SS 时执行（已装好的机器可跳过）
.\scripts\ue4ss_setup\install_ue4ss.ps1

# 部署 Lua 脚本、演出素材与游戏内后台启动器
.\scripts\ue4ss_setup\deploy_mod.ps1
```

> 💡 两个脚本会自动从 Steam 注册表与库目录探测游戏位置（也支持 `-GameRoot "<路径>"` 或环境变量 `TIPSY_GAME_ROOT` 手动指定）。下载 RE-UE4SS 如需代理或离线包，可传 `-Proxy "http://127.0.0.1:<端口>"` 或 `-ZipPath "<zip路径>"`。想一键关闭 Mod 可运行 `.\scripts\ue4ss_setup\deploy_mod.ps1 -Disable`。

#### 第 2 步：在游戏内选择模式

1. 正常通过 Steam 启动游戏，在标题画面点击 **「模式与纯对战」**。
2. 在「游戏模式」中选择 **混沌**（推荐剧情互动）或 **地狱**（高强度读牌博弈）。
3. 想要直接满级全卡开打？点底部 **「开始纯对战」**；想要带着 AI 梵推剧情？直接返回标题点 **继续游戏 / 新游戏**。

#### 第 3 步：接上你的 AI 客户端

在游戏内切到 **「连接与控制」**，一键复制席位地址并添加到任意支持 Streamable HTTP 的 MCP 客户端（如 Claude、Cursor、Codex、Antigravity 或自带 CLI）：

| 席位 | MCP Streamable HTTP 地址 | 默认人设 |
| :--- | :--- | :--- |
| 🍷 **梵 Femme Soule（女神）** | `http://127.0.0.1:47651/mcp/goddess` | [femme_soule_persona](data/persona_femme_soule.md) |
| 🃏 **Darling（玩家）** | `http://127.0.0.1:47651/mcp/player` | [darling_persona](data/persona_darling.md) |

- **自己玩**：只接 `/mcp/goddess`，让 AI 调用 `wait_for_turn` 即可坐上对面陪你喝！
- **双 AI 对战**：开启「由 AI 替我出手」，让两个独立客户端各接一个席位，各自循环调用 `wait_for_turn`。
- 连接正常与否可随时打开本机健康检查：`http://127.0.0.1:47651/health`（只有 AI 实际接管女神后，混沌/地狱新玩法才会生效）。

---

<a id="trick-timeout"></a>

### 「查验」后一直没轮到我，怎么办？

正常情况下，目标杯揭晓、出牌动画退场后才会开放下一步操作。如果 MCP 玩家席收到 `trick_movie_probe_timeout`，说明 Mod 已连续 15 秒无法确认原生动画状态。**先看游戏画面，不要重复出牌。** 用 `get_state` 查看当前状态，等 `legal_actions` 出现可用动作再继续。若一直没有恢复，请保留 `UE4SS.log` 和操作前后的对局日志。[查看协议说明](docs/protocol.md#trick-movie-probe)

---

<a id="save-protection"></a>

## 🛡️ 纯对战与剧情存档保护

**发现进度异常时，请立即求助你的 Agent。** 先退出游戏，告诉 Agent 进度哪里不对、最近使用了哪些 Mod，请它先保留现有文件的副本，再检查下表中的存档、备份和保护标记。

**手动备份**　退出游戏后，在资源管理器地址栏粘贴 `%USERPROFILE%\AppData\LocalLow\AllianceArts\PUKEY_GODDESS_SHOT_TRICK`，把整个文件夹复制到别处留一份。纯对战启动前也会尝试自动备份已有的 `GameData.sav`。

| 项目 | 默认位置 |
| :--- | :--- |
| 游戏剧情存档 | `%USERPROFILE%\AppData\LocalLow\AllianceArts\PUKEY_GODDESS_SHOT_TRICK\GameData.sav` |
| 自动保护备份 | `%LOCALAPPDATA%\TipsyGoddessMCP\ipc\` 下的 `pb_save_guard_GameData.sav.bak` 与 `pb_save_guard_dirty.flag` |
| 后台服务日志 | `%LOCALAPPDATA%\TipsyGoddessMCP\server.log` |

**恢复前先留好副本。** 将当前存档文件夹、自动备份和保护标记分别复制到安全位置。正常退出纯对战时，Mod 会尝试还原原存档。如果游戏意外退出，下次加载 Mod 时会读取 `pb_save_guard_dirty.flag`，根据其中的内容决定如何处理。

- `existed=1` 表示进入纯对战前已有存档。Mod 会尝试从 `pb_save_guard_GameData.sav.bak` 恢复。即使没有手动备份，也可以先检查这份文件。
- 如果保护标记里写着 `existed=0`，说明进入纯对战时没有检测到原存档。下次加载 Mod 时，它会尝试移除后来生成的 `GameData.sav`。此时请勿直接放入手动备份后带着 Mod 启动游戏。
- 如果从标题进入剧情或挑战时游戏仍在写盘，或还原失败，标记里可能出现 `manual_recovery`。这表示需要人工核对备份。Mod 会暂停自动恢复和新的纯对战备份，避免旧备份覆盖新进度。

**需要手动恢复时**，先停用本 Mod 和其他会改写存档的 Mod。保持游戏关闭，用确认无误的手动备份恢复存档，再启动原版游戏核对进度。确认无误后退出游戏，把旧保护标记和对应备份一起移到单独的归档目录，再启用 Mod。

---

<a id="developer"></a>

## 🛠️ 开发者与命令行（高级用法）

<details>
<summary><b>📦 自定义配置、手动启动服务与快进模式</b></summary>

需要自定义超时、对局日志或纯对战数值时，将 [config.example.toml](config.example.toml) 复制为本机 `config.toml` 后重新运行 `deploy_mod.ps1`（移动仓库、更新 Lua 或正式素材后也需要关掉游戏重跑一次 `deploy_mod.ps1`）。

游戏托管的后台服务会随游戏自动启停，通常无需手动启动。如需手动调试或配合模拟器运行：

```powershell
.venv\Scripts\python.exe -m mcp_server
.venv\Scripts\python.exe -m mcp_server --pure-battle --hell --auto-exit-with-game
.venv\Scripts\python.exe -m mcp_server --pure-battle --hell --fast-forward
.venv\Scripts\python.exe -m mcp_server --stdio --seat goddess
```

- `--fast-forward` 用于双 AI 自动跑局，会跳过演出动画。
- `--match-log-dir <目录>` 可保存完整 JSONL 对局日志，配合 [AI 对局日志字幕工具](scripts/recording/README.md) 可把双方操作和台词直接合成双侧滚动 ASS 字幕到录屏中。
- 无游戏环境调试可运行内置模拟器：`.venv\Scripts\python.exe -m mcp_server.mock_game --ipc-dir .\tmp_ipc --max-candles 2`（服务侧同样传入 `--ipc-dir .\tmp_ipc`）。

</details>

<details>
<summary><b>🔧 MCP 工具清单与内置命令行客户端（tipsy-goddess-client）</b></summary>

| 类别 | 玩家席 `/mcp/player` | 女神席 `/mcp/goddess` |
| :--- | :--- | :--- |
| 通用 | `wait_for_turn`、`get_state`、`say_dialogue`、`release_seat` | 同左 |
| 原生行动 | `respond_drink_deal`、`play_trick_card`、`select_glass`、`respond_rule_proposal`、`choose_skill_item`、`discard_cards` | `select_glass`、`propose_rule`、`peek`、`pass_window` |
| 扩展玩法 | `play_hypnosis`、`choose_hypnosis_effect`、`offer_deal`、`respond_deal_counter` | `push_glass`、`respond_deal` |

双方均可读取资源 `game://rules` 与 `game://catalog`，按 `legal_actions` 确认当前合法操作；常规行动可附带 `dialogue` 与 `wait_next=true` 等待下一决策点，开价使用 `wait_response`。

**常驻命令行客户端示例**（玩家席用端口 `18765`，女神席把地址换成 `/goddess` 并用 `18766`）：

```powershell
.venv\Scripts\tipsy-goddess-client.exe --url http://127.0.0.1:47651/mcp/player --daemon --control-port 18765 --compact

# 在另一个 PowerShell 窗口调用
$client = '.venv\Scripts\tipsy-goddess-client.exe'
& $client --via-port 18765 --read-resource game://rules
& $client --via-port 18765 --tool wait_for_turn
& $client --via-port 18765 --tool get_state --no-compact

# PowerShell 5.1 传中文台词（避免命令行引号/编码转义问题）
@{text='干杯！'} | ConvertTo-Json -Compress | Set-Content -Encoding UTF8 .\dialogue.json
& $client --via-port 18765 --tool say_dialogue --args '@dialogue.json'

# 结束并释放席位
& $client --via-port 18765 --shutdown
```

在 UTF-8 Bash 下也可用 `--args -` 从标准输入读取 JSON，或用 `.venv\Scripts\python.exe -m mcp_server.mcp_client_cli --url http://127.0.0.1:47651/mcp/goddess --interactive` 启动 JSONL 交互会话。

</details>

<a id="tests"></a>

<details>
<summary><b>🧪 自动化测试、项目目录与完整文档索引</b></summary>

```powershell
# Python 服务与双席位端到端测试
uv run --locked --extra dev python -m pytest -q

# Lua 5.4 离线回归（覆盖存档保护、手牌、UI、催眠/交易与真实文件 IPC 联调）
uv run --locked --extra dev python ue4ss_mod/TipsyGoddessMCP/verify_offline.py
```

| 目录 / 文档 | 说明 |
| :--- | :--- |
| [ue4ss_mod/TipsyGoddessMCP/Scripts/](ue4ss_mod/TipsyGoddessMCP/Scripts/) | RE-UE4SS Lua 桥接、原生 UI 注入与玩法结算（参数见 [config.lua](ue4ss_mod/TipsyGoddessMCP/Scripts/config.lua)） |
| [ue4ss_mod/TipsyGoddessMCP/assets/](ue4ss_mod/TipsyGoddessMCP/assets/) | 运行时图像、动态卡面和演出视频（替换规范见 [演出说明](docs/hypnosis_animation_brief.md)） |
| [mcp_server/](mcp_server/) | 双席位 Streamable HTTP/stdio MCP 服务、战争迷雾过滤、配音解析与模拟器 |
| [data/](data/) | 提供给模型的 [规则书](data/rules.md)、双方人设、本地化目录与语音索引 |
| [docs/](docs/README.md) | [协议 v1.2](docs/protocol.md)、[玩法设计](docs/directive_system_design.md)、[语音索引](docs/voice_inventory.md)、[UE 反射映射](docs/reflection/game_api_map.md) |
| [scripts/](scripts/) | [UE4SS 安装部署](scripts/ue4ss_setup/README.md)、[OBS 录屏与双侧 AI 字幕](scripts/recording/README.md)、语音目录重建 |

</details>

---

## ⚖️ 版权、许可与免责声明

- **仅限非商业用途**：本项目原创代码与文档采用 [非商业开源许可](LICENSE)，禁止任何形式的商业使用；再分发时须保留本许可与 [第三方与版权说明](THIRD_PARTY_NOTICES.md)。
- **游戏版权归属**：本仓库**不含游戏本体**，运行须自行拥有 Steam 正版《PUKEY GODDESS SHOT TRICK》。游戏角色、原版语音、原版立绘与商标等全部知识产权均归游戏原版权方（Alliance Arts 及原开发团队）所有；模组随附的二创演出与图素仅供非商业 Mod 使用，底层素材所有权仍归游戏版权方。
- **风险自担（AS IS）**：本模组按“现状”提供，不附带任何明示或默示担保。使用本模组可能带来的游戏崩溃、存档损坏或任何其他损失均由使用者自行承担，作者不承担任何责任。
