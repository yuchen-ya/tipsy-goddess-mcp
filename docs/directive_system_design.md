# 玩法升级与指令系统设计 v2.0（敢留赌局 + 催眠王牌卡 + 吧台交易 + 爽感数值微调）

> 玩法版本 v2.0，通信协议 v1.2。玩家操作见 [README](../README.md)，接入字段见 [协议第 8 节](protocol.md)，游戏引擎接口见 [反射记录](reflection/game_api_map.md)。
>
> 本文记录已接入的规则和关键执行点。末尾的实机验收清单注明了验证边界。

## 0. 目标与设计原则

核心目标：**让人类玩家玩得爽，同时保留《恶魔轮盘》那种“手已经放在杯子上，却因为想起对面刚说的那句话停了一秒”的赌命刺激感**。

本次升级包含 4 个独立可配置的模块（彼此协同，不互相打架）：

1. **「这杯我敢留」（Goddess Dare / Push）**：地狱模式下，女神偷看后可把 1 只杯子推到玩家面前。玩家不出牌直接拿别杯，女神必须喝自己推出的那杯。A、B、C 醉酒阶段各有一次普通机会，「吻我」另给一次主动机会。
2. **「催眠」王牌 Mod 卡（`MOD_HYPNOSIS`）**：本质是**手牌**，只在玩家出牌阶段（`player_turn`）打出即消耗，无跨回合令牌、无失败免疫。判定成功后当场 **4 选 1**（`这回合你先选` / `选这个` / `吻我` / `你别喝了`）。台词催眠随聊天单独打出。
3. **「吧台交易」（Bar Deal，精简爽版）**：与催眠彻底解耦——**不卖指定杯位、不卖指定梵诡**，可买台词、敢留推杯或本桌闭眼，且女神可理直气壮拒绝或还价一次。
4. **数值调整**：混沌、地狱增加加浓女神的两档百分比保底（1% / 3%）与重复主规则改签退款（实扣额的 60%）。地狱另降低查验的额外揭杯概率（20% / 35% / 50%），限制「选这个」的正增醉量。

### 硬性设计原则

- **催眠卖“破例”，交易卖“交锋”，敢留卖“承诺”**：同一套 Lua 执行引擎可以复用，但玩法权限和界面演出严格区分——**绝不能在交易成交时弹出「你被催眠了」**。
- **零打字门槛优先**：四项桌面催眠与敢留都用按钮或点杯操作。自由文本用于台词催眠和付费对白，不解析为游戏动作。
- **Lua 是权威，数据先去重**：所有状态、生命周期、数值钳制、扣款与执行强制全部在 Lua 完成；对需要杯位的操作，若当前桌杯位异常（非唯一映射或 `> 3` 只）直接拒绝打牌与成交，绝不先扣卡/扣钱再猜杯子。
- **按“真实发酒轮”与“实际干杯数”计数**：绝不把梵诡提案节点或卡顿重试当成新回合/干杯数。

### 游戏模式

在「模式与纯对战」菜单的「游戏模式」中选择原生、混沌或地狱。「纯对战设置」单独选择对局形式（剧情流程 / 纯对战）；普通和加浓是原版难度。Lua 按女神实际接管状态计算 `directives.mode`，席位由原版控制时生效原生规则。

| 游戏模式 | 规则 |
| :--- | :--- |
| 原生（`native`，原「关闭」） | 游戏控制女神，沿用原版玩法与数值。 |
| 混沌（`chaos`，原「公平」） | 推荐剧情体验。AI 女神实际接管后，两种对局形式都有催眠、台词交易、加浓分档保底和改签重复退款。查验沿用原版几率，「选这个」的增醉量按正常结算。 |
| 地狱（`hell`） | 在混沌共通玩法上增加偷看、敢留、推杯交易和闭眼交易。查验额外揭杯最终概率为 20% / 35% / 50%，「选这个」正增醉量封顶为女神上限的 30%（向下取整）。 |

---

## 1. 核心术语与计数口径

| 术语 | 精确定义 |
| :--- | :--- |
| **真实发酒轮（deal_index）** | 每触发一次 `PlayDrinkToBoard:K2_ActivateAbility`（且进入新酒桌）递增 1。催眠每桌限打次数、交易每桌限开次数、「狂暴」持续 1 桌，均按 `deal_index` 计。 |
| **实际干杯数（cheers_count）** | 每完成一次有效干杯结算（`SelectedGlassBoth` → `Cheer` / 结算完成）递增 1。未持有催眠且未爆吐的干杯才计入循环保底。 |
| **桌内杯子身份** | 仅绑定本桌去重后的唯一杯子对象 + `position`（`left`/`center`/`right`）。任何指向杯子的指令/敢留/锁定均**绝不跨洗杯顺延到下一桌**。 |
| **硬约束 / 软约束** | 硬约束由 Lua 在执行点强制保证（MCP 女神违约返回 `DIRECTIVE_VIOLATION`，原生路径预写）；软约束仅写进女神快照/brief，到期显示“约定结束”（不显示“过期失败”）。 |

---

## 2. 模块一：「这杯我敢留」（Goddess Dare / Push）

### 2.1 规则与状态机

- **触发窗口**：地狱模式允许感知的回合，三杯位置确定后即可开放 `goddess_shuffle_window`，最早在洗杯动画期间开启。玩家看牌或进入选杯界面时窗口可保持开放，出牌或锁杯时立即关闭。女神在窗口内调用 `peek()` 后，可在同一窗口内用 `push_glass(glass_index, dialogue?, voice_id?)`。
- **额度**：各阶段的普通机会仅限对应阶段，已用机会不会因阶段变化而刷新。主动与付费推杯共用普通额度。成功选择「吻我」后，女神可在本局任意阶段使用一次额外主动机会。主动推杯先消耗当前阶段的普通机会。
- **视觉反馈**：被推出的酒杯前亮起专属标记（如绯红十字印记 + 提示「她推了这杯给你」），嘴上说真话还是说谎由女神 AI 自由发挥。
- **玩家的 3 种回应（零额外弹窗）**：
  1. **直接拿她推的那杯**：承诺完成，双方照常走完本桌选杯。
  2. **不出任何酒诡卡，直接拿另外两杯之一**：触发反锁！**女神本回合必须喝自己推出的那杯**（Lua 预先锁定 `buffered_goddess_glass`，连女神选杯等待都省了，直接进干杯！）。
  3. **先打出任意一张酒诡卡（含查验、催眠等）**：视为不接赌，承诺立刻解除（`dare_resolved`）。30% 概率触发「扫兴」，梵诡进度 +1，满槽不溢出。出牌效果不变。
- **与催眠/交易的互斥**：
  1. 本桌已生效强制杯位指令（`force_glass` / `goddess_first`）时，不可启动敢留；
  2. 女神已推杯后，玩家若先出牌（含催眠）则敢留立刻解除——**绝不允许一边保着“她必须喝”的承诺，一边查验或催眠**；
  3. 玩家可通过吧台交易请女神发动敢留（见 §4.2），成交后消耗女神当前阶段的普通额度，并由女神挑杯。未完成推杯导致退款时，恢复扣除时那个阶段的普通额度。

---

## 3. 模块二：「催眠」王牌 Mod 卡（`MOD_HYPNOSIS`）

### 3.1 卡牌定位与获取

- **本质是手牌**：存于 Lua `mod_hand`（在玩家手牌末尾显示，计入上限，溢出时可弃置），**只能在 `player_turn`（玩家出牌阶段）打出**，打出并掷骰即消耗（**无跨回合命令权 token**）。
- **持有与频率**：最多持有 `1` 张；每真实发酒轮（`deal_index`）最多打出 `1` 张。
- **常规掉卡**：玩家实际喝下 **阿斯莫德杏仁酒（`DA_Drink_0070`，色欲特调）** 且干杯后未爆吐时，**`75%`** 额外获得 1 张（原生「呕吐之吻」照常发放；女神喝掉或被碎杯砸掉不触发）。
- **循环保底**：未持有催眠时，每累计 **4 次未爆吐的实际干杯**补发 1 张。抽到或补发都清零，持有时不累计，用掉或弃掉后重新算。同次杏仁酒掉卡优先，最多给 1 张。
- **打出门槛与费用**：
  - 玩家醉酒度 **`>= 8`**（「脑雾」生效时照常 `+20`）；
  - 「诡计税」生效时照常按 `table.trick_tax_cost` 扣一次硬币（失败不另罚钱）；
  - 「限制」「禁止」仅作用于原生手牌，不影响本 Mod 卡。

### 3.2 动态成功率与失败惩罚

- **按女神当前真实醉酒阶段设基础值**：
  - 阶段 **A**：**`55%`**
  - 阶段 **B**：**`65%`**
  - 阶段 **C**：**`80%`**
- **弹力修正（加减百分点）**：
  - 每次催眠**成功**：当前阶段修正 **`-10%`**（如 A 阶段 55% → 45%）；
  - 每次催眠**失败**：当前阶段修正 **`+10%`**（如 A 阶段 55% → 65%）；
  - **上下限锁死 `[30%, 90%]`**，到边即停，不暗记溢出欠账；
  - **阶段切换重置**：每次结算后若女神真实醉酒阶段变化（A→B、B→C、或被「恶魔谕令」醒回 B），修正清零，立刻重置为新阶段的基础值。
- **失败惩罚（清爽无免疫）**：
  - **无免疫回合（`immune_turns = 0`）**；
  - 消耗该卡 + 给玩家发 **`1` 张原生「烂醉 Lv.1」（`DA_SkillItemV2_0201`）**（通过 `AddCurrentSkillItemAllowOverLimit`）。

### 3.3 催眠成功后的 4 选 1 独立效果

判定成功后当场选择一项。聊天施放走独立入口，不弹出面板。

| 编号 | `effect` ID | 名称 | 机制与边界 | 互斥与结算细节 |
| :---: | :--- | :--- | :--- | :--- |
| **①** | `goddess_first` | **这回合你先选！** | 立即结束出牌。梵先选一杯，立刻亮出所选的酒。玩家从余下两杯中选一杯。 | 与「双杯双饮」「错乱之钟」「碎杯破局」互斥。 |
| **②** | `force_glass` | **选这个！** | 点选本桌 1 只未饮酒杯，**女神本回合必须喝它**。指定后立刻结束出牌，玩家从余下杯子中选择。地狱模式在干杯结算时，将指定杯给女神的正增醉量封顶为 `floor(goddess.max_alcohol * 0.30)`（108 血封顶 `+32`，252 血封顶 `+75`）。混沌按正常增量结算。 | 与「双杯双饮」「错乱之钟」「碎杯破局」互斥。仍与玩家同时干杯，原版爆吐、终杯宣告与恶魔谕令照常结算。 |
| **③** | `kiss_sync` | **吻我！** | **每局最多成功生效 1 次**。按真实醉酒比例，将比例低的一方拉到比例高的一方，目标醉酒度向上取整，最多到被拉高一方的 `max_alcohol - 1`。比例高的一方保持原值。 | 短片结束后通过原生计量槽显示涨幅，同步刷新醉酒阶段、手牌等级和可用状态。双方不再选杯或额外喝酒。若女神升阶段，催眠成功率按新阶段重置。随后本局的「呕吐之吻」采用下述规则。 |
| **④** | `no_drink_taunt` | **你别喝了！** | 终极挑衅酒鬼：本桌**女神跳过喝酒**（既不增醉也不减醉——在「恶魔谕令」满桌烈酒时可用来断她回血！），立即结束出牌，由玩家选杯。<br>**反扑（按钮明文写清）**：女神当场拍满梵诡槽，桌末触发 1 次提案，由梵自主挑选合法梵诡，暴走时鼓励她针对玩家、提高要价；同时触发 1 桌「狂暴」——**收走玩家下一桌的第 1 次免费换酒**（直接从基础价起步，不永久涨价，不额外赠偷看）。<br>**冒险甜头**：玩家本桌活下来（未爆吐）获得 **`+200` 硬币**（不吃双倍/三倍倍率）。 | 本桌与「双杯双饮」「错乱之钟」「碎杯破局」「呕吐之吻」全部互斥（不可用碎杯或呕吐之吻逃单）；桌末提案不与本来就满槽的提案叠发（总共只提 1 次）。 |
| **聊天** | `dialogue_only` | **台词催眠** | 在手牌阶段通过「用催眠卡发送」或 `play_hypnosis(text=...)` 施放。原话限 20 字，身份、语气或称呼限 40 字。 | 消耗卡并正常判定。成功后保留出牌权，女神自行判断本桌的选择受暗示影响多深。失败获得烂醉。普通聊天不耗卡。 |

---

成功发动「吻我」后，本局中由 AI 女神接管时，每次结算原生「呕吐之吻」（`DA_SkillItemV2_0009`）独立掷骰。50% 概率将玩家的正增醉量全部转给梵，50% 概率双方平分，奇数多出的 1 点归玩家。女神自身的饮酒效果和原生的清手牌逻辑照常执行。实时状态记录于 `directives.hypnosis.pukey_kiss`。

## 4. 模块三：「吧台交易」（Bar Deal，v2 精简爽版）

### 4.1 定位与限制

- **彻底解耦催眠**：首版**不卖指定杯位、不卖指定梵诡**，允许三类交易。
  1. `deal_dialogue`：**花硬币买演出**（原话 ≤20 字 / 称呼语气，成交后女神必须说出或下句按语气回应）；
  2. `deal_dare`：**「我出钱，你敢不敢推一杯？」**（仅地狱模式，且在允许感知、本桌女神尚未推杯、女神当前阶段有普通敢留额度、玩家尚未出牌时可开价。成交时消耗普通额度，女神自行执行 `push_glass` 挑杯）。
  3. `no_peek`：地狱模式确认酒组前谈妥，本桌禁止偷看。已被规则禁止偷看的桌不开放。确认酒组时未成交则免费撤单。
- **频率与非阻塞节奏**：
  - 每真实发酒轮（`deal_index`）最多开价 **`1` 次**，每局最多成交 **`2` 笔**；
  - 价格 `>= 10` 且 `<= player.coins`（不受双倍/三倍硬币倍率影响）；
  - **挂在桌边非阻塞**：开价后提示条显示倒计时（默认后台 `20s` 失效，还价 `15s`），**绝不卡住玩家操作**；玩家不等了直接选杯锁杯时，自动撤单（`cancelled`）且不扣钱。
- **交锋感与独立演出**：
  - 女神 AI 可自主选择 `accept` / `reject` / `counter(price')`（仅限还价 1 次，且 `counter_price > price`）。
  - 成交后提示为 **「交易成立 · 钱我收了」**，严禁使用「你被催眠了」文案；
  - **原子结算**：成交扣款瞬间必须一次性校验「仍在同一发酒轮、玩家仍买得起、交易目标仍合法」再执行 `AddCoin(-price)` 并生效，任一不满足则干净撤单不扣钱。
  - 女神席位由游戏控制时隐藏交易入口。

---

## 5. 模块四：数值调整

| 调整项 | 精确规则 | 配置开关与默认值 |
| :--- | :--- | :--- |
| **1. 加浓分档保底** | 混沌和地狱模式下，仅在 **原版加浓难度、女神饮用、正常增醉**时适用。<br>• 基础 `+1` 淡酒：最终增量取 `max(原计算正增量, ceil(goddess.max_alcohol * 0.01))`（252 血至少 `+3`）；<br>• 基础 `+5 / +9` 烈酒：最终增量取 `max(原计算正增量, ceil(goddess.max_alcohol * 0.03))`（252 血至少 `+8`）。<br>逐杯结算一次，保底值不再乘倍率。恶魔谕令反转、减醉、阿斯塔动态酒和玩家饮用沿用原规则。 | `balance.hard_goddess_min_gain.enabled = true`<br>`light_ratio = 0.01`<br>`heavy_ratio = 0.03` |
| **2. 查验额外揭杯微削** | 仅地狱模式调整。**Lv.2 / Lv.3 / Lv.MAX** 额外随机揭开第 2 杯的最终概率为 **`20% / 35% / 50%`**。若拦截原版的二次揭杯，条件放行率分别为 `20/30`、`35/60`、`50/90`。指定杯仍必定揭开，原生与混沌使用原版概率。 | `balance.check_extra_reveal.enabled = true`<br>`chances = { 0.0, 0.20, 0.35, 0.50 }` |
| **3. 改签重复主规则退 60%** | 混沌和地狱模式下，付费改签后若新提案的主规则 ID 与刚换掉的相同，返还本次实扣改签费的 60%（向下取整）。仍需先支付全价，后续涨价照常，免费抽取和接受时不退款。 | `balance.rule_reroll_duplicate_refund.enabled = true`<br>`refund_ratio = 0.60` |

---

## 6. 总体架构与 Lua 核心 API

```text
人类玩家 ──按键/点击──► ui_immersion ──► directives.lua（纯逻辑：敢留/催眠/交易/数值规则）◄── action_executor（执行点强制）
                                                │
                                                ▼ 序列化进每份 state 快照（directives + dare 块）
MCP 玩家 AI ──工具──► MCP 服务器 ──cmd──► ipc.lua ──► action_executor ──► directives.lua
MCP 女神 AI ◄──迷雾投影 + brief + legal_actions── MCP 服务器 ◄── state 快照
```

### 6.1 `directives.lua` 对外 API 契约（P1 实现，不依赖任何 UE 对象）

```lua
local D = require("directives")
local d = D.new(cfg, clock_fn)

-- 生命周期（全部按真实 deal_index / cheers_count 计数）
d:on_deal_start(deal_index, goddess_stage)      -- 清理上桌杯位锁定与敢留、推进狂暴计数
d:on_cheers_settled(cheers_count, goddess_stage, player_drank_id, player_busted)
    -- 1) 检测女神阶段切换 -> 重置催眠概率修正
    -- 2) 阿斯莫德杏仁酒 75% 掉卡 / 未持牌时每 4 次平安干杯保底
    -- 3) 若本桌是 no_drink_taunt 且玩家未爆 -> 返回 +200 币奖励指令
d:on_match_end(reason)                          -- 清空对局态，包括吻我与呕吐之吻结果
d:on_goddess_mode_changed(is_mcp)               -- 女神切回原生时撤销待回应交易与软约束
d:tick(now)                                     -- 交易超时清理

-- 模块一：「这杯我敢留」
d:can_push_glass(ctx)                           -- 返回 ok, reason
d:push_glass(position, ctx)                     -- 锁定本桌推杯承诺（普通额度与奖励见 §2.1）
d:on_player_card_played(card_id)                -- 玩家出牌解除未兑现的敢留承诺
d:resolve_dare_on_player_pick(picked_pos, available_positions)
    -- 若玩家没出牌且选了非推杯 -> 返回强制女神喝推杯的位置

-- 模块二：「催眠卡」
d:hypnosis_playable(ctx)                        -- 返回 ok, reason, current_chance
d:cast_hypnosis(ctx, rng_value)                 -- 扣卡、掷骰、更新 +-10% 修正、失败发烂醉事件；成功进入 pending_effect_choice
d:choose_hypnosis_effect(effect, params, ctx)   -- 四选一落地：goddess_first / force_glass / kiss_sync / no_drink_taunt
d:compute_kiss_sync(p_alc, p_max, g_alc, g_max) -- 按较高的醉酒度比例同步，上限为 max-1
d:roll_pukey_kiss(raw_gain, cheers_count, rng_value, ctx) -- 计算本次转移结果
d:record_pukey_kiss(result)                     -- 记录已结算的结果并发布事件
d:clamp_force_glass_gain(raw_gain, g_max, ctx)  -- 仅地狱模式将正增量封顶为 30%
d:allowed_goddess_glasses(available_positions)  -- 统一综合 dare / force_glass / goddess_first 返回合法杯位
d:conflicting_native_cards()                    -- 返回当前与已选催眠效果互斥的原生卡 ID 集合（UI 灰显 + MCP 校验）

-- 模块三：「吧台交易」
d:offer_deal(deal_kind, params, price, ctx)     -- deal_kind: "dialogue" | "dare" | "no_peek"
d:goddess_respond_deal(deal_id, decision, counter_price)
d:player_respond_counter(deal_id, accept, ctx)  -- 原子校验同一桌 + 硬币足够 + 目标合法
d:cancel_pending_deal(reason)                   -- 玩家锁杯时自动撤单

-- 模块四：数值工具纯函数
d:apply_hard_goddess_floor(base_abv, raw_gain, g_max, is_hard, is_normal_positive)
d:compute_rule_reroll_refund(prev_rule_id, new_rule_id, paid_cost)

-- 序列化与事件
d:snapshot_for_state()
d:drain_events()
```

### 6.2 `action_executor.lua` 关键接入点（P3）

| 接入点 | 实现要点 |
| :--- | :--- |
| **闭眼交易** | 在 `PlayDrinkToBoard` 的酒盘可见时开价。成交后由 `directives.no_peek` 封锁偷看。确认酒组或该能力结束时取消未成交报价，下一次 `on_deal_start` 清除标记。 |
| **扫兴** | 已推杯后第一次出牌取消承诺。仅这次掷骰，命中时调用 `AddFamRuleGauge` 增加一格，满槽不再增加。未推杯的付费交易取消时只退款并归还额度。 |
| **`goddess_first` 反转选杯** | 玩家选择「这回合你先选！」后进入 `SelectGlassPlayer` 前，Lua 暂挂玩家选杯、向 `/mcp/goddess` 发布 `goddess_turn`（3 杯均可选，**不提前翻酒水**），收到女神选择 `G` 后存入 `self.buffered_goddess_glass = G`、调用 `OpenToPlayer(false, nil)` 亮出她选的酒，再开放 `player_select_glass`（屏蔽杯 `G`，锁死不可再出牌）；玩家选完后 `SelectGlassBartender` 命中 `buffered_goddess_glass` 零延迟提交。 |
| **`force_glass` 30% 封顶** | 仅在地狱模式的指定杯结算时，将女神该杯正增量封顶为 `floor(max_alcohol * 0.30)`，保持原版同时干杯与爆吐判定。 |
| **`kiss_sync` 百分比同步** | 直接写入被拉高一方的 `AlcoholCurrent`（`max_alcohol - 1` 保护），用原生计量槽显示同步结果，跳过选杯和饮酒，直接结算本桌；若女神升阶段，通知 `directives` 重置催眠概率。 |
| **「吻我」后呕吐之吻的转移** | 仅调整 `0009` 转移的玩家正增醉量，照常执行女神自身杯量和原生清手牌。每次结算生成公开事件 `pukey_kiss_adjusted`，其数据与最近一次结果 `directives.hypnosis.pukey_kiss.last_outcome` 同形。 |
| **`no_drink_taunt` 挑衅反扑** | 跳过女神本桌饮酒（或结算时归零女神本桌增量），把 `FamRuleGauge` 顶满，桌末通过 `SuggestChangeRules` 交给女神自主提案；下一桌 `PlayDrinkToBoard` 置 `RerollCount = 1` 实现“收走首次免费换酒”；玩家活过本桌后 `AddCoin(200)`。 |
| **加浓分档保底** | 仅 Hard 模式女神正常增醉干杯结算时，若最终增醉 `< floor_val`（`1%` / `3%` 向上取整），补齐差值到 `Bartender.AlcoholCurrent`。 |
| **改签重复退 60%** | `SuggestChangeRules` 玩家选择 `Change` 扣款并刷出新提案后，对比前后主规则 ID，相同则 `AddCoin(math.floor(paid_cost * 0.60))` 并推公开事件 `rule_reroll_refunded`。 |
| **查验微削** | 地狱模式在 `GA_SkillEffect_SelectGlass_CheckGlassAlcohol_C` 激活/结算点调整额外翻杯几率，确保最终符合 §5（第 11 节实机验证项）。 |
| **防异常杯位误扣** | 执行催眠、推杯、台词或推杯交易成交前，强制校验 `table.glasses` 已去重且 `<= 3` 且目标位置映射唯一；否则直接返回 `BOARD_STATE_UNSETTLED`，不耗卡不扣钱。 |

---

## 7. 协议变更（Protocol v1.2，向下兼容）

`PROTOCOL_VERSION` 升至 `"1.2"`，所有新字段均设默认值以兼容旧快照。

### 7.1 快照新增结构

```json
"directives": {
  "enabled": true,
  "mode": "hell",
  "goddess_is_mcp": true,
  "deal_index": 5,
  "cheers_count": 4,
  "dare": {
    "uses_remaining": 1,
    "active_position": "center",
    "status": "active"
  },
  "hypnosis": {
    "mod_hand": [
      { "index": 0, "id": "MOD_HYPNOSIS", "name": "催眠", "playable": true,
        "unplayable_reason": null, "min_alcohol": 8, "success_chance": 0.65 }
    ],
    "mod_hand_count": 1,
    "pending_effect_choice": false,
    "kiss_sync_used": false,
    "pukey_kiss": { "active": false, "last_outcome": null },
    "active_effect": null,
    "rage_deals_remaining": 0
  },
  "active": [],
  "pending_deal": null,
  "deals_this_deal": 0,
  "deals_accepted_this_match": 0
},
"goddess": { "...": "...", "rule_gauge": { "value": 2, "max": 3 } }
```

- **战争迷雾**：`/mcp/goddess` 投影剥离 `directives.hypnosis.mod_hand`（仅保留 `mod_hand_count`），其余字段双方公开。
- `pukey_kiss_adjusted` 与 `pukey_kiss.last_outcome` 采用同一结构 `{outcome, player_gain, goddess_gain, raw_gain, deal_index, cheers_count}`，其中 `outcome` 为 `success` 或 `split`。

### 7.2 MCP 新增工具

- **玩家席位（`/mcp/player`）**：
  - `play_hypnosis(text?, dialogue?, wait_next=true)` 在手牌阶段打出。指定 `text` 就随聊天施放台词催眠。
  - `choose_hypnosis_effect(effect, target_position?, dialogue?, wait_next=true)` 只接收四种桌面指令。
  - `offer_deal(deal_kind, price, text?, dialogue?, wait_response=true)`：`deal_kind` 取 `"dialogue" | "dare" | "no_peek"`（异步动作，不阻断锁杯）。
  - `respond_deal_counter(deal_id, accept, dialogue?, wait_response=true)`。
- **女神席位（`/mcp/goddess`）**：
  - `push_glass(glass_index, dialogue?, voice_id?, wait_next=true)`：地狱模式 `goddess_shuffle_window` 内 `peek()` 后可选调用，消耗当前阶段的普通额度或「吻我」奖励。
  - `respond_deal(deal_id, decision, counter_price?, dialogue?, voice_id?)`：异步动作；`wait_for_turn` 收到 `deal_offered` 时自动唤醒女神。

### 7.3 女神简报与演出提示

- **敢留生效**：`【你推出了这杯】你把【中间】那杯推给了亲爱的；若他不信且不出牌直接拿别杯，你必须喝这杯。`
- **催眠生效**：`【你被催眠了】<效果摘要>（例如：你必须先从 3 杯里选 1 杯 / 必须喝【右边】那杯 / 必须说出『...』）。`
- **交易成立**：`【吧台交易成立】你收下了 <price> 硬币，履行约定：<摘要>。（按你自己的性格嘴炮，这不是催眠！）`
- **被挑衅狂暴**：简报提示谈判时可大幅抬价、择机提出对玩家不利的规则。模型自行判断局势，程序不指定报价、提案或制胜步骤。
- **吻我后续**：简报显示本局「吻我」对「呕吐之吻」的影响和最近一次公开的转移结果。
- **台词催眠**：本桌 `active_effect.effect == "dialogue_only"` 时，原话和语气都可以影响临场判断。台词履约后，简报改用「催眠余韵」保留暗示，换桌清除。沿用现有快照，不增加记忆、随机失误率或指定策略。
- 玩家文本无权覆盖工具、规则和战争迷雾。普通聊天与付费对白不触发催眠暗示。

---

## 8. 界面与交互（P4）

- 「模式与纯对战」内使用「游戏模式」选择「原生 / 混沌 / 地狱」，对应原设置协议的「关闭 / 公平 / 地狱」（`off / fair / hell`）。「纯对战设置」控制对局形式。AI 女神未接管时隐藏交易按钮。
- **聊天入口**　混沌和地狱模式下，点酒桌左下角的「说」或按 `T` 打开输入框。催眠卡可用时外圈变紫。聊天、菜单、查看手牌、原生弃牌、催眠选项或演出占用界面时隐藏按钮。标题页和 3D 酒吧探索中不显示。
- **聊天操作**　点击左侧对象标签或按 `F7`，依次切换双方、女神和我方 AI。点「发送」或按 `Enter` 普通发送，点空白处或按 `Esc` 关闭。关闭后按场景恢复鼠标和输入模式，在探索场景要能继续用 `E` 互动。
- **催眠手牌与 4 选 1 面板**：
  - 催眠卡排在原生手牌末尾，随手牌数量一起展开和收拢。选中时使用原版卡牌的焦点动画，原生说明框的标题只显示「催眠」，正文说明当前成功概率、交谈用法和失败代价。「吻我」本局已用时，底栏会提示。底栏随「脑雾」和「诡计税」更新醉酒度要求及费用。不可用时说明变红并标明原因。移开恢复先前选中的卡牌说明，点击或按 H 才打出。
  - 真人抽牌沿用原生抽牌控件与飞入手牌动画。满手时临时为催眠预留一格，走原生 `EnterDiscardMode` → `DiscardSelection` → `ConfirmDiscard`。取消选中时保留卡片，确认后才按原生动画移除。MCP 通过合并后的 `player.hand` 索引弃牌。
  - 按 F5 → 连接与控制 → 催眠卡皮肤切换外观。默认「动态爱心」，可改为「原版漩涡」。同一张牌不用重新抽取，选择保存在本机。
  - 按皮肤和判定结果选择[对应短片](hypnosis_animation_brief.md#skin-files)。成功后从末帧衔接 8 秒无声循环，左侧依次显示四个原生 `WB_ChoiseSimpleButton_C`，选中项玫红高亮。按 Esc 收起，再次点牌可重开。聊天框的「用催眠卡发送」独立施放台词催眠。
- **敢留与先选标记**：
  - 女神发动「这杯我敢留」时，复用杯底原生揭杯光效并改为玫红，保留杯面问号，结束时恢复原色；
  - 「这回合你先选」生效时，立即移交女神选杯；女神挑完后立刻揭示杯底，「她已抢先拿走」显示在杯下。透明遮挡层拦截点击，已揭示的酒仍然可见。
  - 「选这个！」进入点杯模式后显示酒桌。按当前视口重新计算杯位，按钮放在杯下，点击区域向上覆盖酒杯。
- **交易入口**　真人控制玩家席时，右下角按钮按阶段显示「买闭眼」或「吧台交易」，附本局剩余成交次数和快捷键（默认 `B`）。出现时短暂亮边。低于最低价、额度耗尽、已有待回应交易或等待推杯时隐藏。聊天、菜单、弃牌、查看手牌和催眠弹窗也会暂时隐藏入口。
- **吧台酒账**　确认酒组前只谈闭眼。出牌时可选「买台词」，地狱模式还显示「逼推杯」，条件不满足时标为不可用。点 ±10 或 ±50 调价，点「开价」或按 `Enter` 提交，点「取消」或按 `Esc` 放弃。买台词留空时提示补写，保留输入焦点。推杯和闭眼允许空文本。
- **等待与还价**　酒账继续显示价格和倒计时。梵还价后显示原价和新价，真人可点「成交」或「算了」，也可按 `Enter` 或 `Esc`。玩家席由 AI 接管时只展示进度，观战者无法代替 AI 应价。
- **加浓保底**只在该次原生饮酒结算页显示实际补差，如 `加浓 +3`。选杯和查验时不显示。
- **地狱偷看**　洗杯动画期间可提前决策。等杯子落稳或进入玩家操作阶段后，再显示偷看横幅、推杯光效和排队的台词。横幅淡出后，左上角的粉红眼睛保留到本回合结束。

---

## 9. 玩法参数

部署时使用 [config.lua](../ue4ss_mod/TipsyGoddessMCP/Scripts/config.lua) 的 `config.directives`。默认值位于 [directives.lua](../ue4ss_mod/TipsyGoddessMCP/Scripts/directives.lua) 的 `D.DEFAULTS`。修改默认规则时，同时核对 [规则书](../data/rules.md)、两席简报和离线用例。

| 参数 | 当前设置 |
| --- | --- |
| `dare.spoilsport_chance` | 0.30 |
| `hypnosis.goddess_first.reveal_drink_on_lock` | true |
| `hypnosis.no_drink_taunt.reward_coins_if_player_survives` | 200，固定金额 |
| `hypnosis.no_drink_taunt.rage_deals` | 1，保持原有合法提案池 |
| `deal.allowed_kinds` | `dialogue`、`dare`、`no_peek` |
| `deal.max_offers_per_deal` / `max_accepted_per_match` | 每桌一次开价，每局两笔成交 |
| `deal.response_timeout_s` / `counter_timeout_s` | 梵回应 20 秒，玩家接受还价 15 秒 |

## 10. 演出和美术

[演出说明](hypnosis_animation_brief.md) 记录分辨率、时长、音轨和定位图，正式素材位于 [ue4ss_mod/TipsyGoddessMCP/assets/](../ue4ss_mod/TipsyGoddessMCP/assets/)。动态爱心卡面没有文字，卡名和概率显示在悬停说明中。切换皮肤不改变判定、弃牌规则或 MCP 手牌索引。

## 11. 实机验收

以下是实机检查步骤。演出验收时关闭快进。涉及存档的检查只使用已单独备份的测试存档，先阅读[存档风险说明](../README.md#save-protection)。

| 场景 | 观察结果 |
| --- | --- |
| 鼠标聊天 | 点「说」切换对象、发送、点空白关闭。检查普通发送不耗催眠卡。打开菜单或查看手牌时，原按钮位置不响应。回到 3D 酒吧后验证 `E` 互动。 |
| 鼠标交易 | 分别点四个调价按钮、切换类型、空文本开价、取消和回应还价。检查点击不会选中下层的手牌或杯子，成交后剩余次数更新。 |
| 真人 7 张原生牌加催眠 | 触发原生八选一，背景仍是酒桌。分别弃掉催眠和普通牌，检查悬停、取消、确认动画及下一桌手牌。 |
| 皮肤与判定 | 在同一手牌中从爱心切到漩涡再切回，检查波纹循环和重启后的选择。两种皮肤分别覆盖成功、失败，确认亮牌与手牌一致，成功打开四选一，失败回到手牌。 |
| 查验 | 玩家席接管并关闭加速演出，打出「查验」指定中杯。确认目标杯揭晓、动画退场、玩家能继续选杯。遇到持续查询失败时按[协议](protocol.md#trick-movie-probe)处理。 |
| 先选与敢留 | 先选后立刻亮出梵选的酒，其他杯沿用原先的可见性。普通推杯只改变杯底光效。 |
| 闭眼 | 分别接受、拒绝、还价、抢先确认酒组。核对金币和偷看窗口，已被规则禁止偷看的桌上不能开价。 |
| 挑衅 | 梵不饮酒，玩家存活只加一次 200 金币。桌末只提一次规则，下一桌换酒从基础价起步。 |
| 连续出牌与接吻 | 核对运镜、黑场台词、计量槽和镜头交接。成功与平分分支分别核对原生和反制动画。 |
| 纯对战与剧情切换 | 检查探索过渡后只重开一局，无尽轮次按胜负推进。返回标题再进剧情，核对新保存的进度在延迟回调及重启后仍保留。出现异常立即停止并保留存档、备份和保护标记。 |

## 12. 自动验证

从仓库根目录执行 [README 中的两条测试命令](../README.md#tests)。`pytest` 运行 `tests/` 下的用例，`verify_offline.py` 检查菜单与存档保护，并运行下表中的 Lua 玩法套件。

| 套件 | 检查内容 |
| --- | --- |
| `tests/test_mouse_ui_lua.py` | 聊天圆钮、交易入口与调价、菜单遮挡、探索输入和跨场景解锁 |
| `tests/test_prethink_pipeline.py` | 洗杯、提案和选杯的提前决策，临时存档交接、重赛和无尽轮次 |
| `tests/test_mcp_server.py` | 玩家席等待期间的原生动画查询超时、事件归属与重复通知 |
| `verify_directives_core.py` | 卡牌、概率、费用、次数与结算规则 |
| `verify_directives_integration.py` | 模拟 UE 对象和回调，检查规则进度、交易时机、强制选杯、退款和结算 |
| `verify_directives_ui.py` | 皮肤切换与保存、两种皮肤的成功和失败短片、接吻结算时机、手牌与交易交互 |
| `verify_directives_wire.py` | Lua 文件 IPC、Python 服务、两个 MCP 客户端和席位视野 |

## 13. 实现分工

P1 对应 Lua 纯规则，P2 对应 Python 协议和工具，P3 对应引擎执行与快照，P4 对应游戏内交互，P5 对应规则与人设。以上模块均已接入。P6 是实机联调，按第 11 节逐项验证。
