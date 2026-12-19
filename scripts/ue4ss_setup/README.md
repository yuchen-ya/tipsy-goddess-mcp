# RE-UE4SS Setup for *PUKEY GODDESS SHOT TRICK* (UE 5.8)

> ⚠️ **Back up your save before installing or updating.** This mod can cause save corruption. Pure Battle's [automatic backup](../../README.md#save-protection) can help recover progress, but recovery isn't guaranteed, especially if other mods also change saves. Close the game and copy the entire `%USERPROFILE%\AppData\LocalLow\AllianceArts\PUKEY_GODDESS_SHOT_TRICK` folder to a separate location.

## Target Environment

| Item | Verified Value |
| :--- | :--- |
| Game Title | *PUKEY GODDESS SHOT TRICK* (in-game: *Drunken Goddess Reflux*) |
| Steam AppID | `4150720` (Full game; demo was `5253020`) |
| Engine Version | Unreal Engine `5.8` (`++UE5+Release-5.8-CL-58902052`, Shipping, Stats: Off) |
| Executable | `<GameRoot>\PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe` |
| Core C++ Module | `/Script/Bacchus` (GAS + MVVM + UINavigation + ChobiScript + LocalizeSystem) |
| Verified RE-UE4SS Build | `UE4SS_v4.0.0-37-ge88ee20e.zip` (Git SHA `#12858c49`+, experimental2 channel on top of official UE 5.8-capable `v4.0.0`) |
| HashTable Pointer Hash | `Murmur64` (auto-detected, self-test passes 5236 classes in ~0.05 ms) |

## Quick Install / Re-apply

Ensure the game is **closed**, then run from PowerShell 5.1:

```powershell
.\scripts\ue4ss_setup\install_ue4ss.ps1
```

To also enable the diagnostic `BacchusProbe` reflection mod:

```powershell
.\scripts\ue4ss_setup\install_ue4ss.ps1 -EnableProbe
```

> All setup scripts auto-detect the Steam installation via Steam's registry entry and `libraryfolders.vdf` (override with `-GameRoot "<your Steam install path>"` or `$env:TIPSY_GAME_ROOT`; falls back to `C:\Program Files (x86)\Steam\steamapps\common\PUKEY_GODDESS_SHOT_TRICK`). GitHub downloads connect directly by default; pass `-Proxy "http://127.0.0.1:<port>"` or a local archive via `-ZipPath` if needed.

## Deploy or update TipsyGoddessMCP

For an existing Git checkout on `main`, run `git pull --ff-only` first. For a ZIP installation, extract a fresh copy and run the commands from its root.

The installer above sets up the loader and the optional probe. Run these commands from the repository root with the game closed to install the gameplay mod.

```powershell
uv sync --locked --extra dev --python 3.12
.\scripts\ue4ss_setup\deploy_mod.ps1
```

Pass the same `-GameRoot` to both scripts for a non-default Steam library. The deployer mirrors Lua and assets into the mod folder, removes stale files from those two destinations, generates the launch helpers and enables the mod. Keep working art outside the deployed folder. To disable the mod use `deploy_mod.ps1 -Disable`.

After restarting, open **F5 → 连接与控制 → 催眠卡皮肤**. Check that both skins are available. The [asset list](../../docs/hypnosis_animation_brief.md#skin-files) pairs each hand texture with its success and failure videos.

Deploy both mods together. The game suppresses controller input while a modal input lock is held. TipsyGoddessInput runs in its own Lua state and only publishes a timestamp for the left mouse button, Enter, Escape, Left, Right and F5–F10. It does not read text, manipulate game objects or write files. TipsyGoddessMCP consumes new signals on EngineTick. Its own Lua state must never register key callbacks. Keep the synchronous UE4SS callback and EngineTick on the supported build. Both hold the [same execution mutex](https://github.com/UE4SS-RE/RE-UE4SS/blob/e88ee20e/UE4SS/src/Mod/LuaMod.cpp#L4149-L4156). The asynchronous callback lacks that guard.

On startup check UE4SS.log for “Modal input relay ready”, “Lua build=” and “Started per-frame GameThread input”. The generated build.txt records the deployed Lua revision. For dirty or unversioned Lua deployments the deployer keeps the scripts under %LOCALAPPDATA%\TipsyGoddessMCP\diagnostics. The Python server independently logs “MCP build=” in server.log for a game-managed launch.

The game-managed server uses `127.0.0.1:47651` and runs Python from the repository's `.venv`. Redeploy if the repository moves. See the [project README](../../README.md) for seat URLs, save protection and the test commands.

## Installed Directory Layout

RE-UE4SS v4.0.0+ uses the clean `ue4ss/` subfolder layout:

```text
PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\
  PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe
  dwmapi.dll
  ue4ss\
    UE4SS.dll
    UE4SS-settings.ini
    UE4SS.log
    Mods\
      mods.txt
      shared\UEHelpers\UEHelpers.lua
      BacchusProbe\Scripts\main.lua
      TipsyGoddessInput\Scripts\main.lua
      TipsyGoddessMCP\
        build.txt
        enabled.txt
        Scripts\main.lua
        assets\
        bin\launch_mcp.pyw
```

## Critical Pitfalls & Configuration Rules

1. **MUST disable the three `ClientRestart` example mods** (known crash on PUKEY UE 5.8, confirmed in `Gaiser147/PUKEY-Mods`):
   In `ue4ss/Mods/mods.txt`:
   ```text
   CheatManagerEnablerMod : 0
   ConsoleCommandsMod : 0
   ConsoleEnablerMod : 0
   ```
   Also ensure no `enabled.txt` exists inside those three folders, and set `mod_enabled: false` if `mods.json` is used. **Never hook `PlayerController:ClientRestart` in custom Lua mods.**
2. **Thread safety**: Always run UObject/UMG/GAS reads & mutations on the game thread using `ExecuteInGameThread(function() ... end)` when triggered from `LoopAsync` or keybinds.
3. **Handle validity**: Always guard reflected handles with `if obj and obj:IsValid() then ... end`; UE4SS lookups can return invalid userdata rather than `nil`.
4. **`TMap` / deep reflection caution**: Avoid iterating arbitrary `TMap` internals blindly in Lua (can AV on UE 5.8); prefer C++ getter `UFunction`s (e.g. `GetAllSouls()`, `GetSkillRank(id)`, `FindSoulByID(id)`) or incremental flush logging.
5. **Single instance & Steam launch**: Launch via `Start-Process "steam://rungameid/4150720"`. Never launch a second Shipping instance while running. Pass `--disable-ue4ss` on the command line to temporarily bypass the proxy DLL without uninstalling.
6. **Hot reload & dumping**:
   - `EnableHotReloadSystem = 1` → `Ctrl + R` reloads Lua mods.
   - Built-in `Keybinds` mod: `Ctrl + H` (`GenerateSDK()`), `Ctrl + Numpad 5` (`DumpJMAP()`), `Ctrl + J` (`DumpAllObjects()`).

## Using `BacchusProbe` (Live Reflection Verification)

When the game is launched with `-EnableProbe`:

```powershell
.\scripts\ue4ss_setup\run_probe.ps1 -Command probe_all
```

This loads all 22 `GA_MainGameState_*` + `GA_Fam_SelectGlass` + `WB_MainGame_*` + `DA_LocalizeTextData_*` cooked assets on the game thread, inspects every reflected UProperty/UFunction/delegate on those Blueprints, dumps a sample of live localization entries, and triggers `GenerateSDK()` so updated Blueprint `.hpp` headers are written to `ue4ss/CXXHeaderDump/`.
