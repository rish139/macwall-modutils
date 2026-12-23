# MacWall Recorder 0.1.0

A watch-only RED4ext plugin for Epic 2.5.0 on macOS (game UUID `C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`; it refuses any
other build). It exists for faults that leave no crash and no error line, like the wrong SDK layout that made male V
bald (`porting/archivexl/README.md`). `tools/run_report.py` turns its files into findings.

Files: `<game>/red4ext/plugins/macwall_recorder/sessions/session-<date>-<pid>.log`, newest 20 kept.

| Part | What it does | Switch (`=1`) |
|---|---|---|
| Crash | Signal handler in front of the one already installed (Codeware's), which still runs after it. Writes signal, address, stack as `module+offset`, registers and the last 128 resources requested. Checked every 0.5 s, because Codeware may install its handler later | `MWREC_NO_CRASH` |
| Freeze | The Running state's per-frame callback is the heartbeat. After 10 s without a frame, and again after 30 s, writes the stack of every thread. Each thread is stopped only while its registers and frames are read, with no allocation in between | `MWREC_NO_FREEZE` |
| Damage | After `Entity::ReassembleAppearance`, compares each mesh component's path and appearance name and asks the resource depot whether the file exists. At most 200 lines, each part once | `MWREC_NO_DAMAGE` |
| Resources | Notes the hash of each resource request in a ring; writes nothing until a crash or freeze | `MWREC_NO_RESOURCES` |

Hooks: `0x103a9ad30` (`Entity_Reassemble`) and `0x101a1c514` (`ResourceLoader_RequestResource`), attached through the
loader, which chains them with the other plugins there. Each site's code words are checked first. Calls into the game:
`0x103787b54` (does this file exist) and `0x102da66ec` (name text). Component offsets come from the RTTI dump of this
build. All reads of game objects go through `mach_vm_read_overwrite`, so a bad pointer is an answer, not a crash.

First session in game (2026-12-23): all parts on, 219 rebuilds checked, normal exit, no false freeze. The two missing
files it found are named by the game's own `player_*_fpp_ep1.ent` and were never shipped; the report knows them.
Crash and freeze recording have only run in the tests so far.

Limits: it can say which plugins hook the code that builds characters, not which one wrote a wrong value. It checks
parts when a character or object is put together, not later changes. A process killed from outside leaves a session
without an ending, which the report points out.

```sh
scripts/install_recorder_plugin.sh             # build, test, snapshot, install
scripts/install_recorder_plugin.sh --verify
scripts/install_recorder_plugin.sh --uninstall
out/macwall-recorder-build/recorder_test       # real crashes and freezes in child processes
```
