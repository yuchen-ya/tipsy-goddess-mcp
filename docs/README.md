# 项目文档

[版本公告](https://github.com/yuchen-ya/tipsy-goddess-mcp/releases) · [从旧版升级](../README.md#upgrade) · [MCP 协议 v1.2](protocol.md)

| 想了解什么 | 从这里开始 |
| --- | --- |
| 闪退、命令卡住时怎么查，代码按什么顺序拆 | [故障记录与重构方案](refactoring_plan.md) |
| 安装前如何备份，发现进度异常怎么办 | [备份位置和恢复方法](../README.md#save-protection) · 同时使用其他 Mod 时建议另留一份副本 |
| 切换催眠卡皮肤，预览两种判定结果 | [卡面和演出](../README.md#previews) · [核对部署素材](hypnosis_animation_brief.md#skin-files) |
| 「查验」动画后没有新操作 | [玩家排查步骤](../README.md#trick-timeout) · [玩家席超时状态](protocol.md#trick-movie-probe) |
| 鼠标聊天、开价和回应还价 | [酒桌操作速查](../README.md#table-controls) · [界面与交互](directive_system_design.md#8-界面与交互p4) |
| 安装、接入、玩法与测试命令 | [项目首页](../README.md) · [RE-UE4SS 安装和部署](../scripts/ue4ss_setup/README.md) |
| 玩家和梵能看到什么 | [规则书](../data/rules.md) · [玩家人设](../data/persona_darling.md) · [梵的人设](../data/persona_femme_soule.md) |
| 数值、原生控件、事件时机 | [玩法实现与验收](directive_system_design.md) · [Lua 参数](../ue4ss_mod/TipsyGoddessMCP/Scripts/config.lua) |
| 席位、指令、错误码 | [协议](protocol.md) 第 8 节涵盖新增机制，第 1–7 节保留旧版示例 |
| 替换卡面、视频和语音 | [演出说明](hypnosis_animation_brief.md) · [定位图](hypnosis_layout.svg) · [语音索引](voice_inventory.md) |
| UE 控件和回调 | [游戏 API 映射](reflection/game_api_map.md) |
| 协议与版权声明 | [非商业许可](../LICENSE) · [第三方与版权说明](../THIRD_PARTY_NOTICES.md) |

## 说明

- 本开源仓库不含游戏本体、不含 UE4SS 导出的 C++ SDK 头文件（`docs/reflection/headers/*.hpp`）及原始全量本地化 dump（`docs/reflection/runtime_localization_dump.json`）。如需本机核对 UE 反射符号，可在自己的正版游戏上通过 `BacchusProbe` 或 UE4SS `Ctrl+H` 本地导出。
- 运行时正式演出视频与 UI 素材位于 [ue4ss_mod/TipsyGoddessMCP/assets/](../ue4ss_mod/TipsyGoddessMCP/assets/)；分层草稿、中间渲染视频及本机录屏不随开源仓库分发。
