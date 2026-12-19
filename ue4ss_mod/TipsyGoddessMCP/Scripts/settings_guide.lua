-- Native settings overlay. All positions and hit areas share the centred 1920 x 1080 canvas.
local guide = {}
local modes = {
    { "off", "原生", "老规矩", "敬爱情与命运。照原版规矩，陪梵·醺儿喝到最后。" },
    { "fair", "混沌", "边喝边聊", "尽管搭话、催眠、讨价还价。她不偷看，查验也照旧。" },
    { "hell", "地狱", "和她对赌", "她能偷看，也敢推杯。查验更难多看一杯，「选这个」最多灌她三成酒量。" },
}
local rows = {
    { "原版剧情", true, true, true },
    { "和 AI 女神搭话", false, true, true },
    { "催眠牌", false, true, true },
    { "买她一句台词", false, true, true },
    { "主规则冷却", false, "隔一次提案", "隔一次提案" },
    { "改签主规则重复", false, "退 60%", "退 60%" },
    { "加浓时增醉保底", false, true, true },
    { "洗杯后她能偷看", false, false, true },
    { "花钱请她闭眼", false, false, true },
    { "这杯我敢留", false, false, "主动或付费" },
    { "推杯后先出牌", false, false, "30% 扫兴" },
    { "查验多看一杯", "照旧", "照旧", "更难" },
    { "指定杯增醉上限", false, "不封顶", "酒量的 30%" },
}

-- Up to 14 lines per page. * marks a rule, @ marks a line spoken by 梵.
local chapters = {
    hyp = {
        { "催眠牌", "「嘻嘻。又冒出什么坏心思啦？」", [[*怎么拿到？
喝阿斯莫德杏仁酒没爆吐，75%% 能拿到。
没牌时平安干杯 4 次必得。用掉或弃掉重算。

*怎么出牌？
醉酒度达到 8，轮到你时点牌或按 %s。
「脑雾」下要到 28。诡计税照交。
占一格手牌，最多留一张，每桌限出一次。
弃掉不换钱，打出就消耗。

*清醒 55%%     微醉 65%%     烂醉 80%%
成功后降 10 个百分点，失败后升 10 个百分点。
最低 30%%，最高 90%%，换阶段重算。
直接出牌，成功就四选一，失败得「烂醉 Lv.1」。]] },
        { "她会听我哪句话？", "「……是，亲爱的……」", [[*这回合你先选！
她先选，当场亮出杯里的酒。再由你挑一杯。
*选这个！
你指哪杯，她喝哪杯。地狱里最多灌她三成酒量。
*吻我！  ·  每局一次
醉酒比例低的一方追平对方，最多到爆吐前 1 点。
这桌都不喝。本局余下的「呕吐之吻」有一半
几率全转给她，一半平分，单数多的 1 点归你。

*你别喝了！
@「阻止一个酒鬼喝酒？亲爱的，你认真的？」
你独饮，没爆吐拿 200 金币。她立刻填满梵诡槽，
解除规则冷却，桌末提案。她会暴走到下桌结束，
下桌首次换酒也收费。]] },
        { "台词催眠", "「喵……谁说猫咪就不会骗人啦？」", [[*出牌时打开聊天，选「用催眠卡发送」
耗一张牌，照常判定。成功后不用四选一，
还能继续出牌。失败就收下「烂醉 Lv.1」。

*想听原话？用引号圈起来。
比如让她说「我是猫娘，只会喵喵叫。」
整条最多 40 字，引号里限 1 至 20 字。
不用引号，就暗示她下一句的身份、语气或称呼。

*催眠余韵  ·  换桌就散
台词说完，暗示还在。她可能挑杯时偏心你，
也可能一边喵喵叫，一边算计你。入戏多深由她定。
想指定她喝哪杯，得直接出牌选「选这个！」。
普通聊天不耗牌，和付费台词一样，都不留余韵。]] },
    },
    trade = {
        { "吧台交易", "「亲爱的，开个价呀。」", [[按 %s，10 枚硬币起。每桌只能开价一次，
每局最多谈成两笔。成交才扣钱。

*确认酒组前 · 仅限地狱
「这回合，不许偷看。」她能偷看时才可以谈。
谈成后，这桌换酒也得闭眼。没谈妥就确认
酒组，自动撤单，分文不扣。

*轮到你出牌时 · 混沌与地狱
买她一句台词，或让她换个称呼。地狱还能
逼她推一杯。哪杯她挑，指定杯位和梵诡不卖。

她能答应、拒绝或加价一次。
谈妥前直接锁杯，买卖就作罢，不扣钱。]] },
        { "十枚，够不够？", "「再加五枚，我就说给你听。」", [[你把 10 枚硬币推过去。
说句「我认输」来听听？

她笑着拨回硬币，要你再加五枚。
你又添了 5 枚。她收下钱，凑到你耳边。
@「……我认输。」

她只答应说这三个字，酒可还得接着喝。

*她有 20 秒答复，抬价后你有 15 秒决定。
拒绝或超时都不扣钱，这桌也不能再开价。

最多写 40 字。用成对引号圈起 1 至 20 字，
她得照着念。否则只约定下一句的口气或称呼。]] },
        { "没推杯，钱还你", "「等等，亲爱的。总得让我挑一杯吧？」", [[*什么时候能开价？
地狱里，这桌得允许偷看。你没出过牌，
她没推过杯，这一阶段的普通机会还得在。

*谈妥了
她不用先偷看，自己挑一杯推过来，
花掉这次普通机会。

她 20 秒还没推，或你赶在她之前出牌、
锁杯，硬币全退，推杯机会也还给她。

杯子推过来后再出牌就算弃赌。钱不退，
还有 30%% 的机会惹她「扫兴」，梵诡进度 +1。]] },
    },
    dare = {
        { "这杯我敢留", "「这杯是水哦。……不信我呀？」", [[地狱里，洗完杯她能偷看，再推一杯给你。
杯底亮起绯红印记，赌约就算立下了。

*信她，就拿这杯。
你喝她推来的酒，她从剩下两杯里挑。

*不信？直接拿别杯。
只要你没出牌，她就得喝下自己推来的那杯。

@「真扫兴。」
先出任何牌，赌约作废。牌照常生效，
但有 30%% 概率让梵诡进度 +1。
查验和催眠也算。]] },
        { "她只看了一眼", "她的指尖在杯沿停了一瞬。", [[*抢在她前面
洗杯时她能偷看一次。看牌和悬停不关窗，
你一出牌或锁杯，她就来不及偷看或推杯了。
横幅淡去后，左上角的粉红眼睛会留到换桌。

*轮到你使坏了
之后你调换、再洗、翻倍，或用「查验」
看到了什么，她可都不知道。

选梵诡或梵诡生效时，她不能偷看。
想请她闭眼？确认酒组前按 %s 谈。

清醒、微醉、烂醉各能推一次，付费也算。
「吻我！」另送她一次主动推杯的机会，
能留到下一阶段，不能拿钱买。]] },
    },
    values = {
        { "梵诡与改签", "「同一招，亲爱的还想再尝一次？」", [[*主规则冷却  ·  混沌与地狱
梵刚提过的主规则，得隔一次主动提案才能
再提。就算你拒签也一样。

*什么时候解除？
她切换醉酒阶段，或你成功使出「你别喝了！」，
冷却立刻解除。只剩一条可选时也允许重复。

*花钱改签  ·  随机抽取
改签不受冷却限制，也不算她主动提了一次。
主规则重复？退改签费的 60%%，零头舍去。

*双倍和三倍同签才算五倍
酒的度数和硬币收支翻到五倍。分开提案不叠加。]] },
        { "酒桌上的细账", "「亲爱的，算得这么清楚呀？」", [[*加浓保底  ·  混沌与地狱
只算梵喝酒时的正增量。淡酒（+1）至少涨她
酒量的 1%%，烈酒（+5 或 +9）至少 3%%，向上取整。
只在结算时显示补差。比如 5 点补到 8 点，
酒瓶上方就会出现「加浓 +3」。

*查验  ·  地狱
你点的那杯照样能看清。Lv.2、Lv.3、满级
额外揭杯几率从 30%%、60%%、90%%
降到 20%%、35%%、50%%。

*「选这个！」
地狱里最多灌她三成酒量，零头舍去。混沌不封顶。]] },
    },
}

local gold = { R=.87, G=.56, B=.27, A=1 }
local mint = { R=.22, G=.89, B=.65, A=1 }
local rose = { R=1, G=.29, B=.41, A=1 }
local pink = { R=1, G=.32, B=.59, A=1 }
local muted = { R=.63, G=.51, B=.60, A=1 }
local ink = { R=.011, G=.008, B=.017, A=.97 }
local wine = { R=.041, G=.016, B=.036, A=.98 }
local line = { R=.77, G=.55, B=.40, A=.19 }

local function rect(x, y, w, h)
    return { anchor={X=0,Y=0}, align={X=0,Y=0}, pos={X=x,Y=y}, size={X=w,Y=h} }
end

local state_reader = require("state_reader")
local is_valid = state_reader.is_valid
local safe_call = state_reader.safe_call

function guide.mount(ui, page, modal)
    local function panel(parent, x, y, w, h)
        local c = modal.construct("/Script/UMG.CanvasPanel", page.outer)
        if not is_valid(c) then error("settings_guide: failed to construct CanvasPanel") end
        modal.place(parent, c, rect(x,y,w,h))
        safe_call(c, "SetVisibility", 3)
        return c
    end
    local function fill(parent, x, y, w, h, color)
        local b = modal.construct("/Script/UMG.Border", page.outer)
        if not is_valid(b) then error("settings_guide: failed to construct Border") end
        safe_call(b, "SetBrushColor", color)
        safe_call(b, "SetVisibility", 3)
        modal.place(parent, b, rect(x,y,w,h))
        return b
    end
    local function label(parent, x, y, text, size, color, center)
        local t = modal.text(page.outer, text, size, color or modal.COLORS.text, false)
        if not is_valid(t) then error("settings_guide: failed to construct TextBlock") end
        local align = center and .5 or 0
        modal.place(parent, t, {anchor={X=0,Y=0},align={X=align,Y=.5},pos={X=x,Y=y}})
        return {txt=t}
    end
    local function image(parent, key, x,y,w,h)
        return modal.skin(page, parent, key, rect(x,y,w,h))
    end
    local function target(id, hint, layout, group)
        local e = modal.add_button(page, id, "", hint, layout, {variant="glass",tab="ai"})
        if e == nil then error("settings_guide: failed to add target button " .. tostring(id)) end
        e.group = group
        return e
    end
    local function key(which)
        return ui:dir_hotkey_name(which) or (which == "hypnosis" and "牌面" or "交易按钮")
    end
    local s = { part=1, labels={}, markers={}, cards={} }
    page.guide = s
    s.main = panel(page.canvas,0,0,1920,1080)
    local main = s.main
    if not image(main,"head",140,196,1640,68) then
        label(main,140,229,"今晚怎么玩？",24,gold)
        label(main,1110,229,"吧台新花样",24,gold)
    end
    s.helper = label(main,585,231,"",15,muted)
    local table_art = image(main,"table",140,256,932,604)
    if not table_art then
        fill(main,140,270,932,590,ink)
        fill(main,140,270,932,70,wine)
        label(main,166,305,"酒桌规矩",20,gold)
        label(main,310,305,"● 开启    — 关闭",14,muted)
    end
    s.highlight = image(main,"selected",472,270,200,590)
        or fill(main,472,270,200,590,{R=.012,G=.07,B=.054,A=.88})
    local ribbon = image(main,"rec",736,252,72,25)
    for i,mode in ipairs(modes) do
        local x = 472+(i-1)*200
        local id = mode[1]
        image(main,"radio",x+36,276,42,42)
        s.markers[id] = image(main,"chosen",x+36,276,42,42)
        s.labels[id] = label(main,x+117,297,mode[2],21,nil,true)
        local caption = (id=="fair" and not ribbon) and "边喝边聊 · 推荐" or mode[3]
        label(main,x+100,325,caption,14,muted,true)
        target("mode:"..id, mode[2].."  ·  "..mode[4],rect(x,270,200,590))
    end
    for i,row in ipairs(rows) do
        local y = 340+(i-1)*40
        if not table_art then fill(main,140,y,932,1,line) end
        label(main,166,y+20,row[1],17)
        for j=1,3 do
            local value = row[j+1]
            local x = 572+(j-1)*200
            if value == true then
                if not image(main,"tick",x-13,y+7,26,26) then label(main,x,y+20,"●",16,mint,true) end
            elseif value == false then
                label(main,x,y+20,"—",15,{R=.38,G=.30,B=.38,A=1},true)
            else
                label(main,x,y+20,value,16,(j==3 and value~=row[3]) and rose or nil,true)
            end
        end
    end
    s.list = panel(main,1110,270,670,590)
    local cards = {
        { "hyp", "催眠牌", "「……好，我喝这杯……」", "怎么拿到催眠牌？", "hypnosis", 164, {R=1,G=.44,B=.63,A=1} },
        { "trade", "吧台交易", "「亲爱的，开个价呀。」", "什么时候开价？", "deal", 197, gold },
        { "dare", "这杯我敢留  ·  地狱限定", "「不敢喝？那就我喝。」", "先出牌会怎样？", nil, nil, rose },
    }
    for i,card in ipairs(cards) do
        local y = (i-1)*202
        if not image(s.list,card[1],0,y,670,186) then
            fill(s.list,0,y,670,186,wine)
            label(s.list,30,y+37,card[2],23)
        end
        if card[5] then
            label(s.list,card[6],y+38,ui:dir_hotkey_name(card[5]) or "—",14,card[7],true)
        end
        label(s.list,20,y+80,card[3],17,pink)
        s.cards[i] = label(s.list,30,y+112,"",16)
        label(s.list,30,y+152,card[4].."  >",15,card[7])
        target("guide:"..card[1],card[4],rect(1110,270+y,670,186),"list")
    end
    s.detail = panel(main,1110,270,670,590)
    if not image(s.detail,"paper",0,0,670,590) then fill(s.detail,0,0,670,590,wine) end
    fill(s.detail,0,0,670,2,line)
    s.title = label(s.detail,28,40,"",23,gold)
    s.number = label(s.detail,596,40,"",16,muted,true)
    s.quote = label(s.detail,28,87,"",17,pink)
    fill(s.detail,28,114,614,1,line)
    s.lines = {}
    for i=1,14 do
        s.lines[i] = label(s.detail,30,143+(i-1)*27,"",16,modal.COLORS.text)
    end
    fill(s.detail,28,518,614,1,line)
    local function button(id, text, hint, x,y,w,group)
        local e = modal.add_button(page,id,text,hint,rect(x,y,w,48),{tab="ai",font=16,variant="link"})
        if e == nil then error("settings_guide: failed to add button " .. tostring(id)) end
        e.group = group
    end
    button("guide:values","细看酒桌规矩  >","主规则冷却、改签退款、加浓保底与选杯",1560,205,220,"list")
    button("guide:close","返回指南  Esc","收起说明，回到吧台",1560,205,220,"detail")
    button("guide:prev","<  上一页","翻回上一页",1138,794,170,"prev")
    button("guide:next","下一页  >","翻到下一页",1540,794,212,"next")
    s.current = label(page.canvas,221,907,"",18,mint,true)
    s.summary = label(page.canvas,330,907,"",16,modal.COLORS.text)
    s.status = label(page.canvas,1550,907,"",16,gold,true)
    modal.add_button(page,"status","","查看女神连接与接管状态",rect(1320,881,460,53),{variant="glass"})
    s.hotkey = key
end

function guide.refresh(page, modal, visible, ipc)
    if not page or not page.guide then return end
    local s = page.guide
    local id = ipc:get_goddess_mode()
    local active = ipc:is_seat_mcp_active("goddess")
    local status = id=="off" and "原版女神陪你喝" or (active and "AI 女神已接管" or
        (ipc.paused and "接管暂停中 · 暂用原生规则" or "AI 女神未接管 · 暂用原生规则"))
    if s.visible ~= visible then
        s.visible = visible
        safe_call(s.main, "SetVisibility", visible and 3 or 1)
    end
    if s.mode ~= id then
        s.mode = id
        for i,mode in ipairs(modes) do
            local name, selected = mode[1], mode[1]==id
            if s.markers[name] then
                safe_call(s.markers[name], "SetVisibility", selected and 3 or 1)
            else
                modal.set_value(s.labels[name],(selected and "● " or "○ ")..mode[2])
            end
            safe_call(s.labels[name].txt, "SetColorAndOpacity", {SpecifiedColor=selected and mint or modal.COLORS.text})
            if selected then
                s.selected = mode
                s.to_x = (i-1)*200
            end
        end
        s.from_x = s.x or s.to_x
        s.move_at = os.clock()
        guide.animate(page,s.move_at)
        modal.set_value(s.current,"已选"..s.selected[2])
        modal.set_value(s.summary,s.selected[4])
        modal.set_value(s.cards[1],id=="off" and "混沌和地狱才能摸到这张牌。" or "醉酒度 8 起，可随聊天打出。")
        modal.set_value(s.cards[2],id=="off" and "混沌和地狱才开张。" or
            (id=="fair" and "10 枚硬币起，买她一句话。" or "台词、推杯、闭眼，10 币起。"))
        modal.set_value(s.cards[3],"别出牌。你挑别的，她喝这杯。")
    end
    modal.set_value(s.status, "●  "..status.."    >")
    if s.active ~= active then
        safe_call(s.status.txt, "SetColorAndOpacity", {SpecifiedColor=active and mint or gold})
        s.active = active
    end
    local pages = chapters[s.topic]
    local helper = "点击整列或按左右键切换  ·  剧情与纯对战共用"
    if pages then helper = #pages>1 and "左右键翻页  ·  Esc 返回吧台" or "Esc 返回吧台" end
    modal.set_value(s.helper, helper)
    modal.set_value(page.rows.back,visible and s.topic and "返回指南" or "返回")
    page.rows.back.hint = pages and "收起说明，回到吧台" or "关闭本页（Esc）"
    if not visible then return end
    if s.shown ~= s.topic or s.shown_part ~= s.part then
        s.shown, s.shown_part = s.topic, s.part
        safe_call(s.list, "SetVisibility", pages and 1 or 3)
        safe_call(s.detail, "SetVisibility", pages and 3 or 1)
        s.slide_at = os.clock()
        if pages then
            local chapter = pages[s.part]
            modal.set_value(s.title,chapter[1])
            modal.set_value(s.number,s.part.." / "..#pages)
            modal.set_value(s.quote,chapter[2])
            safe_call(s.quote.txt, "SetColorAndOpacity", {SpecifiedColor=chapter[2]:match("^「.*」$") and pink or muted})
            local body = string.format(chapter[3],s.hotkey(s.topic=="hyp" and "hypnosis" or "deal"))
            local next_line = (body.."\n"):gmatch("([^\n]*)\n")
            for _,entry in ipairs(s.lines) do
                local text = next_line() or ""
                local marker = text:match("^([*@])")
                local color = marker == "@" and pink or (marker == "*" and mint or modal.COLORS.text)
                safe_call(entry.txt, "SetColorAndOpacity", {SpecifiedColor=color})
                modal.set_value(entry,marker and text:sub(2) or text)
            end
        end
    end
    local show = { list=not pages, detail=pages, prev=pages and s.part>1, next=pages and s.part<#pages }
    for _,e in ipairs(page.buttons) do
        if e.group then modal.set_hidden(e, not show[e.group]) end
    end
end

function guide.arrow(page, direction)
    if not page or not page.guide then return nil end
    local s = page.guide
    if s.topic then
        local id = direction < 0 and "guide:prev" or "guide:next"
        if page.rows[id] and not page.rows[id].hidden then return id end
    else
        for i,mode in ipairs(modes) do
            if mode == s.selected then
                return "mode:"..modes[(i-1+direction)%3+1][1]
            end
        end
    end
end

function guide.click(page, command)
    if not page or not page.guide then return end
    local s = page.guide
    if command=="prev" or command=="next" then
        local n = s.part + (command=="prev" and -1 or 1)
        if not chapters[s.topic] or not chapters[s.topic][n] then return end
        s.part = n
    else
        s.topic = command~="close" and command or nil
        s.part = 1
    end
end

function guide.animate(page, now)
    if not page or not page.guide then return end
    local s = page.guide
    if s.move_at then
        local t = math.min(1, math.max(0,(now-s.move_at)/.18))
        s.x = s.to_x + (s.from_x-s.to_x)*(1-t)^3
        safe_call(s.highlight, "SetRenderTranslation", {X=s.x,Y=0})
        if t==1 then s.move_at = nil end
    end
    if not s.visible or not s.slide_at then return end
    local t = math.min(1,math.max(0,(now-s.slide_at)/.16))
    local panel = s.topic and s.detail or s.list
    safe_call(panel, "SetRenderOpacity", .45+.55*t)
    safe_call(panel, "SetRenderTranslation", {X=16*(1-t)^2,Y=0})
    if t==1 then s.slide_at = nil end
end

return guide
