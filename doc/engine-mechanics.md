# 引擎机制与汉化方案

本文件只写**当前成立**的结论，每条都带证据（IDA 地址 / 复跑命令）。
样本：Steam 版《Aoi Tori》，`cmvs32.exe` SHA-256 `3a2ec3af6a16a4f36d72faf9e7cb14e2bcc883fbf22fb31da5d69434cc53727e`，
image base `0x400000`（PE32，`cmvs32[ver.3.80]`，`ps3[ver.1.00]`）。
游戏当前处于「已装 R18 补丁」状态（`data/code` 86 份脚本、`data/pack/{stand,up,balloon}.cpz`、`data/image/update` 1701 张图均为 R18 补丁产物）。

## 1. 文件查找：引擎自带「外挂覆盖」槽位

`start.ps3` 在启动时把若干根目录/封包挂进若干**路径表**，每张表有固定槽位数；查找时**从槽 0 开始、首个命中即返回**（`sub_46CB80` 脚本用，`sub_43FEA0` / `sub_440270` 图片用）。表项结构为 `[2048 字节路径][4 字节 pack 对象指针]`（`sub_48A930`，`imul esi, eax, 804h`）：路径以 `\` 结尾即**目录**（直接开磁盘文件 `sub_419870`），否则是**封包**（走 pack 对象 `vtable+0x0C`）。

挂载命令在系统命令分发表 `sub_4729F0`（跳表 `jpt_472A01`，`case N` → 命令号 `0x2000+N`）：

| 命令 | 处理器 | 目标 |
|---|---|---|
| `0x2010` | `sub_47B710` | 脚本路径表 `engine+0xD08`（2 参数：路径、槽） |
| `0x2011` | `sub_47B200` | 图片管理器 `sub_440270`（10 槽） |
| `0x2012` | `sub_47B9B0` | 路径表 `engine+0xD0C` |
| `0x2013` | `sub_47B460` | 路径表 `engine+0xD10` |
| `0x2014` | `sub_47B880` | 路径表 `engine+0xD14` |
| `0x2019` | `sub_47B790` | 路径表（7 槽） |
| `0x201a` | `sub_47B330` | 路径表 |
| `0x2268`–`0x226e` | `sub_47B660/B150/B900/B3B0/B7D0/B4E0/B280` | 同上各表，6 参数版（额外 4 个 CPZ 密钥字） |

从 `start.ps3` 解出的实际挂载序（`resource/patch` 工具可复现：`tool/ps3.py` + 脚本反汇编）：

| 资源族 | 槽 0 | 槽 1 | 槽 2 … |
|---|---|---|---|
| 脚本 `0x2010` | **`data\update\`** | `data\code\` | — |
| 图片 `0x2011` | **`data\image\update\`** | `data\image\chip\` | `bg.cpz`(2)、`event\`(3)、`event2\`(4)、`stand.cpz`(5)、`up.cpz`(6)、`balloon.cpz`(7)、`event3\`(8) |
| 声音 `0x2014` | `data\image\update\` | `voice2.cpz` | `voice.cpz` |
| 音乐/视频/存档 | `data\music\`、`data\video\`、`save\` | — | 各自独立表 |

**结论（外挂机制）**：把 `*.ps3` 放进 `data/update/`、把 `*.pb3` 放进 `data/image/update/`，即可覆盖同名的 `data/code` 与各封包内容，**原生文件一个字节都不用改**。R18 官方补丁就是靠这两个目录做的覆盖（`data/image/update` 1701 个 `PB3B`）。

`data/image/{chip,event,update}` 下的图片是**扁平**文件名（`cg_bg.pb3`、`ev_ak01a.pb3`…），即 `data/image/update/cg_bg.pb3` 就能压过 `chip` 或 `bg.cpz` 里的同名片。

## 2. 脚本容器 PS2A（`.ps3`）

```
+0   "PS2A"
+4   u32[11]: 48, version_raw, key, label_count, code_size,
             unknown_size, text_size, entry_pc, compressed_size, decoded_size, reserved
+48  载荷：labels(label_count*4) | code | unknown | text
```
- 载荷先做字节变换：`plain = ror8(((enc-124)&0xFF) ^ xor, shift)`，`shift = (key>>20)%5+1`，`xor = ((key>>3)+(key>>24))&0xFF`（`sub_46CB80`）。
- `compressed_size != 0` 时再做 2048 环形窗口 LZSS（写指针从 `0x7DF` 起，flag 低位先，`1`=字面，引用 `offset = b1 | ((b2&0xE0)<<3)`、`length = (b2&0x1F)+2`）（`sub_46FEA0`）。
- **`compressed_size = 0` 时引擎完全跳过 LZSS**，补丁脚本可以不压缩（工具见 `tool/ps3.py`，已验证 85 份脚本 encode/decode 往返一致）。
- 字符串引用 = `text` 段内**字节偏移**，表达式形态 `[01 02 20 01][u32 offset][0f 02]`（另见 §5）。

## 3. 图片容器 PB3B（`.pb3`，type 1）

界面贴图是 PB3B 容器，头部 8..52 字节加密，之后是「flags 区」「data 区」两个独立区：

```
+0   "PB3B"
+8   u32 field08（保留原值即可）
+24  u32 分块边长（实测均为 16）
+28  u16 codec 类型（1 = 平面分离 + 分块标记 + LZSS）
+30  u16 宽 / +32 u16 高 / +34 u16 位深（24 或 32）
+44  u32 flags 区偏移 / +48 u32 data 区偏移
头部 8..52 共 44 字节：enc[i] = (plain[i] + raw[len-47+i]) ^ raw[len-3+(i%2)]
```

- 两个区都先放「每通道一个 u32 长度」表，再按 **B、G、R、(A)** 顺序连着放各通道块。
- flags 区每通道：`u32 分块标记字节数`、`u32 整块同值的块数`、`u32 字面像素数`，随后是分块标记（高位先，`1`=整块同值）、每块一个的常量值、LZSS 位流。
- data 区每通道：字面像素字节。位流 `1`=引用、`0`=字面，8 个 token 一个字节；整字节为 0 且正好剩满 8 个 token 时走「直接拷 8 字节」的快路径。
- 引用 16 位：`offset = w >> 5`（≤2047）、`length = (w & 31) + 3`（以 `cmvs-core/src/pb3.rs` 为准）。
- **字面像素是「分块优先」序**：`for y块 { for x块 { for 块内行 } }` 逐行取 `columns` 字节，不是整幅光栅序。编码器踩过一次，症状是首个分块之后的像素整体错位。
- 引擎不校验 checksum，也可以全走字面，所以最省事的编码器 = 「分块标记全 0 + 位流全 0 + 全量字面」，体积约为原图 1.8 倍，正确性优先。工具：`tool/pb3.py`；实测 5 份游戏原图解码成功，自造图与真实图往返**逐像素一致**。

### 位深：24 与 32 并存，替换时必须与原图一致

`+34` 的位深有两种，两种都常见（本作文档目录：3548 张图里 3174 张 32 位、364 张 24 位）：

| 位深 | 通道 | 分布（本作） | 典型用途 |
|---|---|---|---|
| 32 | B,G,R,**A** | 3174 张 | 界面贴图、需要透明叠加的图 |
| 24 | B,G,R | 364 张 | 背景、遮罩、特效、过场（本来就没有 alpha 语义） |

- **解码**：24 位图只有 3 个通道块，解码后需补 `alpha = 255` 才能当 RGBA 用。
- **编码**：必须按**原图的位深**输出。把 32 位数据放到原本 24 位的位置，会多写一个通道块，引擎按 24 位解析就通道错位——症状是画面偏色或出现竖条。反之亦然。
- **编码器的接口约定**：输入恒为 4 字节/像素的 RGBA，输出通道数由 `bpp` 决定（24 时丢弃 alpha）。这样调用方不必关心位深差异，转换只发生在编码器内部。

> `script/build_images.py` 的筛选条件只校「尺寸匹配」，位深交给编码器按原图决定。

## 4. 文本渲染：唯一的硬阻碍

- 字体创建只有 `CreateFontA`（3 个函数 4 个调用点：`sub_4618E0`/`sub_461960`×2/`sub_461A90`）。`iCharSet` 只有两档：`sub_419A50()`（= `initial.cfg` 的 `FONT_SHIFT_JIS`）非 0 → `0x80`(SHIFTJIS)，否则 `0x00`(ANSI)；`push 80h` 立即数在 `0x46191A / 0x4619F9 / 0x461A45 / 0x461AE0`。
- 字形来自 `GetGlyphOutlineA`（`sub_4613B0`）：引擎自己把字节合成 16 位码，再交给 GDI，**转码完全由 LOGFONT.charset 决定**（ctypes 实测：charset `0x86` + `0xC4E3` 与 `GetGlyphOutlineW(0x4F60)` 输出逐字节相同；charset `0x80` + `0xF040` = `W(0xE000)`）。
- exe 内**没有** `MultiByteToWideChar` / `AddFontResource*`；`SetWindowTextA` 等一律 ANSI。
- 双字节判定内联了 9 份（形状 `cmp X,0x81 / jb / cmp X,0x9F / jbe`，另一支用 `lea t,[X+0x20]; cmp t,0x1C` 判 `0xE0-0xFC`）。本作 9 处立即数字节：

  `0x4182F9 0x419D39 0x41A04B 0x41A089 0x41A0D6 0x41A146 0x41A1B9 0x41A2CB 0x41A3A9`

  （`3C 9F` 与 `80 F? 9F` 两种编码混排，必须按**立即数字节**打，不能按指令地址。）
- 因此 GBK 文本必须：① charset `0x80→0x86`（GB2312）；② 9 处 `0x9F→0xFE`。

**没有任何配置项或脚本命令能改变 charset**（`FONT_SHIFT_JIS` 只区分 0/非 0；`sub_419D70` 那个可被脚本命令 `sub_486C40` 切换的标志是「双字节排版模式」，与 charset 无关）。所以中文渲染**必须改代码**。

## 5. 生效通路：改 `cmvs32.exe`

中文所需的三处改动（charset、双字节判定、标点禁则）全在 `cmvs32.exe` 里，靠往 `data/` 放文件解决不了。

**改 exe 不影响 Steam。** 本作与 Steam 的接面只有两处，都与 exe 无关：

- exe 里**没有任何 Steam 相关导入**：`steam_api*.dll`、`SteamAPI_*`、`.bind` 节、`steam_appid.txt` 全部不存在（`pefile` 导入表 14 个 DLL，`strings` 扫 `steam` 零命中）。本作没有成就接口。
- 云存档的键是 **appid + 相对路径**（`userdata/<uid>/2741260/remotecache.vdf` 里是 `save/save000.dat` 这类条目），与 exe 文件名/内容无关；时长由 Steam 对「它拉起的进程」计时。

另外 exe **本来就没有有效签名**：`DataDirectory[4]` = `0x101400` / 7520 字节，而 `0x101400` 落在 `.rsrc` raw 尾部（内容是 XML manifest），真正的 `WIN_CERTIFICATE` 头在 `0x101600`。所以 `Get-AuthenticodeSignature` 现在报 `NotSigned`，改字节不会把「可信」变成「不可信」。

### 5.1 为什么是构建期静态改写

这个 exe 的三个性质让它适合静态改写：

- **固定基址**：无 `.reloc`、`DllCharacteristics = 0x8100`（不含 `DYNAMIC_BASE`）、`LoadConfig.GuardFlags = 0`、无 SEH 表 ⇒ 代码位置完全确定，链接期算好的绝对地址运行期不用重定位。
- **所有改动都是等长替换**：立即数字节、`imm32` 低 2 字节、`74 07`→`90 90`、`lea`(6 B)→`mov imm32`+`nop`(6 B)。所以 `.text` 长度、全部相对地址、节表布局都不动。
- **入口可以自己占**：`AddressOfEntryPoint` 指向新节，做完事再尾跳原生入口（`0x4AA19E`），CRT 初始化照旧。

因此运行期没有任何代码在改 exe：闸门全在构建期（整文件 SHA-256 + 101 处逐点断言），「一半中文一半乱码」在构建阶段就不可能产出。

代价：要再分发 1 MB 的主程序。仓库里不放 exe，发布包的 exe 由 `script/build_exe.py` 从玩家自己的副本产出。

### 5.2 全部补丁点（101 处，`script/build_exe.py`）

| 类 | 处数 | 打法 |
|---|---|---|
| 双字节判定 `0x9F→0xFE` | 9 | 立即数字节 `0x4182F9 0x419D39 0x41A04B 0x41A089 0x41A0D6 0x41A146 0x41A1B9 0x41A2CB 0x41A3A9` |
| 标点禁则 | **36**（9 组 ×4） | `mov r32,imm32` 改 imm 低 2 字节：`8141→A1A2`、`8142→A1A3`、`8176→A1B9`、`8178→A1BB` |
| `CreateFontA` charset | 4 | `74 07 68 80 00 00 00` → `90 90 68 86 00 00 00` |
| 字体列表 charset | 2 | `80 E1 80` → `B1 86 90`（`and cl,80h` → `mov cl,86h`）；`24 80` → `B0 86` |
| 默认字体串 | 5 | 见 §11.2 |
| 标题前缀 | 2 | `lea r32,[reg+120h]`（6 B）→ `mov r32,imm32` + `nop`，指向新节 GBK 串 |
| 标题分隔符 | 1 | `0x4D1DB4` 的 `81 40` → `A1 A1` |
| `.rdata` SJIS 字面量 | **42** | 原位覆写为 GBK，见 §5.5 |

两处打法上的约束：

- **charset：`74 07` 取 `90 90`（两个 nop），不能取 `EB 07`**。原形态是

  ```asm
  74 07        jz   +7          ; 配置为 0 时跳去 push 0
  68 80 00 00 00  push 80h
  ...
  6A 00        push 0           ; ← jz 的目标
  ```

  `EB 07` 是「无条件跳到 jz 的目标」，即跳进 `push 0` 分支拿到 charset 0，中文字形全丢；
  `90 90` 是把条件跳转抹平，恒走 `push 80h` 分支，再把立即数 `0x80` 换成 `0x86`。

- **完整性判定用全段扫描，不能按函数遍历**。`script/scan_patches.py` 直接在 `.text` 上按机器码特征找点，
  不依赖 IDA 的函数识别。这个 exe 里存在 IDA 未识别为函数的代码块（如 `0x464850`：有 3 处 xref、
  内部调 `GetDC`/`memset`/`sub_462AD0`，是活代码，但 `get_func` 返回空），按函数遍历会整块跳过。

### 5.3 `.cnpt` 节：运行期只剩字体注册

补丁点全部静态写死于构建期后，运行期唯一必须做的事是**注册随包字体**：exe 的 GDI32 只导入 20 个函数，**没有 `AddFontResource*`**，引擎自己也从不扫描字体文件——它只枚举 GDI 当前可见的字体。所以 `FR_PRIVATE` 私有注册是唯一手段（不写系统字体目录，卸载即消失）。

实现（`exe/section.c`，占据 `AddressOfEntryPoint`）：

1. 从 exe 自己的 IAT 固定槽位取 `GetModuleFileNameA`(0x4C70D0) / `FindFirstFileA`(0x4C70E8) / `FindNextFileA`(0x4C7214) / `FindClose`(0x4C70E4) / `LoadLibraryA`(0x4C70D8) / `GetProcAddress`(0x4C70D4)；
2. `LoadLibraryA("gdi32.dll")` + `GetProcAddress("AddFontResourceExA")`（exe 未导入它）；
3. 扫 `<exe目录>\font\*.ttf`，逐个 `AddFontResourceExA(path, FR_PRIVATE, 0)`；
4. 尾跳原生入口（`mov eax,0x4AA19E; jmp eax`），由它做 CRT 初始化。

因为入口早于 CRT 与引擎任何初始化，**字体在引擎建字体表之前必定就绪**，不需要任何延时或重复注册。

新节的三个硬性要求（踩过坑，见 `lessons-learned.md`）：

- **必须 `MEM_WRITE`**：static 缓冲（`g_dir`/`path`/`g_line`）在 `.bss`，运行时要写；只读页写入 = `0xC0000005`。
- **必须覆盖 `.bss` 的地址范围**：`.bss` 是 NOBITS，不计入载荷就会让变量落到映像外（实测漏掉 2880 字节）。
- `SizeOfImage` 要容纳到 `.bss` 末尾。

### 5.4 标题栏

标题串固定在 `data/code/start.ps3`（`data/update/` 正是它自己挂上去的，所以放进 `data/update/` 的 `start.ps3` 永远不会被读到），内容形如 `Aoi Tori[ver.1.03] R18` + SJIS 全角空格 `81 40` + `- 章节名 -`。GBK 模式下 `81 40` 解成「号」，历史截图里的 `R18号` 即由此而来。

三处改动：

- `sub_475920@0x476BB5` 与 `sub_48A1F0@0x48A21D` 用 `lea r32,[reg+120h]` 取标题前缀，改成 `mov r32,<新节 GBK 串>` + `nop`（6 字节等长）——两处，各对应一个标题来源。
- `0x4D1DB4` 的 `81 40` 换成 GBK 全角空格 `A1 A1`（等长）。

### 5.5 引擎内嵌的 ANSI(SJIS) 字面量

引擎有一段硬编码在 `.rdata` 的 **SJIS 字节串**，经 ANSI 通路显示给对方——
`MessageBoxA`（弹窗标题 + 正文）、`SetDlgItemTextA`（确认对话框 132/133/135 的静态文本）、
`SetWindowTextA`（对话框标题）。Windows 按系统 ANSI 代码页把字节转成 Unicode，
中文 Windows 的 ACP 是 GBK，SJIS 字节就被解成乱码。实测插拔耳机弹出的
`サウンド警告 / 再生デバイスが変更されました。` 在窗口里显示为
`僒僂儞僪寈崘` / `嵞惗僨僶僀僗偑曄峏偝傟傑偟偨丅`——是 SJIS 字节被按 GBK 解码的结果，
与双字节判定/charset 补丁无关：`orig.stock` 与补丁 exe 中这段代码与串逐字节相同，
原版在中文系统上同样乱码。

处理方式：**在 `.rdata` 原位覆写**（`script/build_exe.py` 的 `STRING_GBK` 表）。
GBK 译文（含 NUL）必须落在原 SJIS 槽内，剩余用 `00` 填满——不动代码与指针，
不增加补丁点寻址面。已覆盖 42 条：确认对话框 18 条（退出/回标题/存档覆盖/读档/设置/
系统信息/恢复功能/保存图片/声音品质/字体选择）+ 引擎告警弹窗 24 条
（`サウンド警告`、`内部異常`、`初期化異常`、`サウンドクラス初期化異常`、
`テクスチャー異常`、`内部ファイル未発見異常`、`ファイル異常`、`ルビ異常`、
`割り込み定義異常`、`パックファイル異常`、`異常` 等；`%s`/`%x8H` 等格式符原样保留）。

仍为 SJIS 未替换的两类（当前不在正常游玩路径上）：

- 系统信息文本（`info.txt` 与系统信息窗口，`0x4D25D4`～`0x4D338C` 约 18 条）——
  引擎写的 `info.txt` 因此仍是 SJIS 文件；
- 开发/配置工具与反篡改彩蛋（`テキストデバッグ`、`自動送りの設定`、`解析する悪い子は…` 等约 14 条）。

不要碰的两类：

- **全角字符转换表**（`0x4D01B8`～`0x4D0304`，10 张 32 字节表）——引擎当数据表用，
  改了破坏半角→全角转换；
- `.rsrc` 对话框/菜单文本是 **UTF-16**，不走 ACP，显示正常（只是日文原文未译）。

## 6. 汉化素材：CN_patch 已是完整中文脚本

`CN_patch/Longinus.dat`：`"Longinus\x01\x04\x00\x01" + u32 条目数 + {name_hash, size, offset}`，`name_hash = Σ(utf16le(name.upper())) h=h*131+b，取 &0x7FFFFFFF`。137 项 = 85 份 PS2A（**已解码的内存镜像**：头保留原 key/compressed_size，载荷是明文）+ 52 张 BGRA 原图。

- 85 份脚本覆盖除 `intcode.ps3` 外的全部脚本，文件名可用 `name_hash` 对 `data/code/*.ps3` 反查（零未映射）。其中 `start.ps3` 因自举顺序永远读不到（§5），实际交付 84 份。
- 译文是**整脚本替换**（不是往英文格里填字）：字符串条目数与英文版几乎一一对应（`sn101`：4795 vs 4810），开篇逐句对应，因此不存在「按英文行数硬塞」的问题；行数差异由脚本自身承载。
- 提取/校验：`script/extract_patch.py`（85/85 往返一致，报告 `resource/patch/report.json`）。
- 52 张图里 39 张能按脚本里出现的 `.pb3` 名字反查（其余 13 张多为 `eyecatch`/标题底图，需从封包成员名反查，见 §9）；已编码交付 38 张（`message_log2` 分辨率不符跳过）。

## 7. 交付形态与安装布局

只有**引擎会读**的东西才放 `data/`；补丁自身文件放游戏根的自有目录：

```
<游戏目录>/
  cmvs32.exe               原生 exe + 追加的 .cnpt 节 + 101 处静态补丁（唯一被改动的官方文件）
  font/*.ttf               随包字体（思源黑体 Medium/Bold；玩家可自行增减，只注册 .ttf）
  data/update/*.ps3        中文脚本 84 份（引擎脚本路径表槽 0；start.ps3 排除，见 §5）
  data/image/update/*.pb3  界面图 52 份（引擎图片表槽 0，PB3B type 1）
```

交付体积大头是界面贴图（当前全字面编码；接 LZSS 后可显著压缩）。实际数值随素材与编码策略变化，不在此记录。

**版本闸门**：`script/build_exe.py` 先比对原 exe 的整文件 SHA-256，不符就拒绝产出并提示重新适配；随后 101 处补丁点逐点校验期望字节，任一不符则整体中止。两者都通过才会写出 exe。
另有一个不依赖 IDA 函数识别的全段扫描（`script/scan_patches.py --check`），自动核对补丁表有没有漏改的点。

## 8. text 段结构与文本编辑约束

改脚本里的字符串，前提是弄清楚 text 段的结构与引用方式。

### 8.1 text 段是致密的 `串\0串\0...`

86 份原生脚本 + 85 份汉化脚本共 349965 条串，「到下一条串起点前的可用空间 − 实际长度」的分布只有 `{0: N}` 一个值 —— **零余量**。空串也是真实的 1 字节 `\0`（相邻空串 22650 对）。

### 8.2 头部没有「字符串数量」字段

11 个 u32 是 `48 / version_raw / key / label_count / code_size / unknown_size / text_size / entry_pc / compressed_size / decoded_size / reserved`。没有数量 ⇒ 引擎不可能遍历数串。

实测：172475 条串**全部**被 code 段的某个 u32 偏移引用，零例外。引擎只按偏移取串。

### 8.3 引用形态不止一种，不能按模式匹配改偏移

见过的形态：`01 02 20 01 <u32> 0f 02`（占 95%）、`0f 02 20 01 <u32> 70 01 0f 02`、`0f 02 20 01 <u32> 30 04` 等。单种帧判据覆盖不到 100%；而「u32 值等于某个串起点」也不可靠 —— 偏移从 0 密集增长，`0`/`4`/`8` 这类常量天然撞车。

### 8.4 因此编辑只能就地写入

新串写到原偏移，余下补 NUL。于是 code / unknown / 头部**一字不动**、`text_size` 不变、所有引用继续有效 —— 安全是**结构性质**，不依赖启发式。

硬约束：新串 GBK 字节数必须 ≤ 原串可用空间。超长会被拒绝并报错，不静默截断、不重排偏移。

副作用（无害）：补 NUL 会让 `strings()` 多切出空串，后续串的**下标**整体漂移，所以外部清单必须以**字节偏移**为键。补译后实测多出 396 个空串，全部无人引用。

工具与流程见 `README.md`、`resource/patch/README.md`。

## 9. 待办与风险

- **交付体积**：PB3B 目前「分块标记全 0 + 位流全 0 + 全量字面」，体积约为原图的 1.8 倍。接 LZSS 需要写匹配器
  （`offset = w >> 5` ≤ 2047、`length = (w & 31) + 3`），预期可回到接近原图体积。
- **13 张图片未定位**：需解析 `*.cpz`（CPZ7，密钥来自 `start.ps3` 的 `0x2268`–`0x226e` 参数）或与 `data/image/*` 已有文件名匹配。
- **`message_log2.pb3` 跳过**：汉化组裸图 1536×1024，游戏原图 1536×2048（疑似两页竖排），直接替换会错位。
- **`intcode.ps3` 不汉化**：汉化组的 85 份脚本 = 除它之外全部；它是纯 ASCII 的内部调试标签，无乱码可修（见 `lessons-learned.md` §10）。
- **全流程抽验**：逐章进度、存读档/回想/鉴赏、各结局分支，目前只抽验了标题画面与开场剧情。
- **`config02_chip.pb3` 素材缺口已补**：汉化组图集里 `自动读取` 与 `文字渐隐` 之间为空（原版为 `Next Voice`）。
  该格已人工补图，源文件与生成参数见 `resource/ui/README.md`。
- **禁则第 9 组需实机确认**：`0x464A64–0x464A8A` 那 4 处已打进补丁，但所在函数（`0x464850`，IDA 未识别为函数）
  的具体触发路径尚未实测。已验的是其余 8 组。若某处 `、。」』` 仍落行首，优先怀疑这条路径。

## 10. 验证记录（实机，Steam 直启）

运行期日志只剩字体注册（debug 构建才写 `aoitori_cn.log`）：

```
init		dir=<游戏目录> gdi32=ok
font-file	<游戏目录>\font\SourceHanSansCN-Bold.ttf
font-file	<游戏目录>\font\SourceHanSansCN-Medium.ttf
font-dir	registered 2 failed 0
```

格式：`<标签>\t<内容>`，GBK 编码，追加写；`<游戏目录>` 处为 `GetModuleFileNameA`
得到的 exe 所在目录（本机实测为 Steam 库路径，此处已替换为占位符）。

能写出这四行证明整条链路成立：入口在 CRT 之前执行 → IAT 槽位取到文件 API →
`LoadLibraryA+GetProcAddress` 拿到 `AddFontResourceExA`（`gdi32=ok`）→ 扫目录注册 2/2 成功。

实机现象：

- 剧情对白中文正常显示与换行：「正因为如此，我不会再舍弃任何人。」
- 标题栏：`青鸟【简体中文】 - 标题画面 -`、`青鸟【简体中文】 - 伊始的三天[1/3] -`
- 标题菜单全部中文贴图：开始游戏 / 明理篇 / 继续游戏 / 鉴赏模式 / 系统设定 / 结束游戏
- 设置页字体列表出现 `思源黑体`（`charset 134`，`fonttype=4`），字体框默认值即 `思源黑体`（无钩子，来自引擎默认串）
- 设置页整页中文：系统设定 / 其他设定 / 角色个人设定、声音回放速度 / 音量 / 原文表示速度 / 自动读取 / 未读·已读原文、结束游戏 / 返回

## 11. 随包字体：目录化注册 + 改默认值

### 11.1 字体目录（用户可自行扩展）

`font/` 下的 `.ttf` 会被 `.cnpt` 节在 PE 入口处用 `FindFirstFileA` 扫到并逐个
`AddFontResourceEx(path, FR_PRIVATE, 0)` 私有注册（日志 `font-dir registered N failed M`）。
注册**不需要知道族名** —— 字体一旦注册就出现在游戏设置页的字体列表里，选中动作由玩家完成，
所以这里不解析 sfnt 的 `name` 表。

**`.otf` 有意不注册**：它的 `fonttype` 是 `2`(DEVICE)，游戏列表只收 `4`(TRUETYPE)，
注册成功也不会出现在列表里（见 §11）。让 `.otf` 注册成功却不显示，只会误导用户。

玩家把自己的字体丢进 `font/`、重启游戏，就能在「系统设定 → 字体选择」里看到并选用。
族名中英文都可以：实测纯 ASCII 族名与缺 `0x804` 记录的中文族名都能被枚举、选中并正常渲染（见 §11）。

### 11.2 默认字体：改引擎里的默认串，而不是每次启动判断

引擎没有「默认配置文件」：`FONT` 项在 `cmvs.cfg` 里**本来不存在**（实测新装 `cmvs.cfg` 无
`[MESSAGE_INFO]`）。默认字体名是写死在 exe 里的几处数据，`sub_41D490` 里就是：

```asm
push offset byte_4D0BF8      ; lpDefault = "ＭＳ ゴシック"（SJIS 全角）
push offset aFont            ; "FONT"
push offset aMessageInfo     ; "MESSAGE_INFO"
call GetPrivateProfileStringA
```

`script/build_exe.py` 把这 5 处默认串**就地**改成 GBK「思源黑体」（构建期逐字节校验原值，不匹配即整体中止）：

| 地址 | 内容 | 作用 |
|---|---|---|
| `0x4D0BF8` | SJIS 全角 `ＭＳ ゴシック`（14 B + NUL） | **真正的 `lpDefault`**，默认项就从这里来 |
| `0x4E9298` | 同上 | `sub_419BF0` 把它 `lstrcpyA` 进字体对象（`sub_461840` 用） |
| `0x4E9670` | 同上 | FONT 设置全局的初值；`sub_461840` 某个分支会把 ASCII `"MS Gothic"` 覆盖进来 |
| `0x4D1AD4` | ASCII `"MS Gothic"` | 上面那个分支用的字面量（xref 仅 `0x461898`） |
| `0x4E97B0` | SJIS 全角 | 字体列表回调 `sub_491E90` 比对「当前选中项」用的副本 |

日志：`font-default patched 5/5 -> 思源黑体 (...)`。

**语义（实测两轮）**：

| `cmvs.cfg` 状态 | `CreateFontA` 的 face | 说明 |
|---|---|---|
| 无 `FONT` 项（新装） | `思源黑体` | 默认串生效 |
| `FONT=MS Gothic`（玩家自己选的） | `MS Gothic` | **原样透传，不劫持** |

所以不需要任何配置读取钩子，也没有禁用字体：玩家选了什么、配置里存了什么，引擎用的就是什么。

### 11.3 字体本身的构造

`script/build_font.py`：
- 源字体：思源黑体 CN Medium / Bold（OFL，可再分发），按 85 份中文脚本实际用字子集化 → 3320 字；
- **族名 `思源黑体`（GBK）**，`name` 表 `0x409` 与 `0x804` 同串；
- **轮廓转 glyf**：`Cu2QuPen` + `TTGlyphPen`，`sfntVersion` 改成 `\0\1\0\0`，补 `maxp`/`post`；
- `OS/2.ulCodePageRange1` 声明 GB2312(936)；
- 两个 face：Medium(500) + Bold(700)，对应引擎请求的 400 / 600（`cWeight @ 0x4D1AC0 = {0,200,400,600,600}`）；
- **垂直度量归一到 1em 行框**（见 §11.4）：`usWinAscent/usWinDescent` 与 `hhea`、`sTypo*` 统一取字体自身的 `sTypoAscender/sTypoDescender`（思源黑体 = `880/-120`，合计 = upem）；
- **清掉 cmap 未引用的字形**：子集化保留的绘图元件（源里 2~3 em 宽的长条）访问不到，却会污染 `hhea.advanceWidthMax` 与 GDI 的 `tmMaxCharWidth`；
- 产物 `patch/font/SourceHanSansCN-{Medium,Bold}.ttf`（文件名沿用官方命名，后缀跟内容走 = `.ttf`）。
- 运行期 `AddFontResourceExA(..., FR_PRIVATE, 0)`；在 PE 入口同步执行一次，早于引擎建字体表。

### 11.4 垂直度量必须是 1em（否则人名被误换行）

思源黑体原版是排版字体，垂直度量是宽行框：`hhea 1160/-288`、`OS/2 usWinAscent/usWinDescent = 1160/288`，
合计 **1.448 em**。子集化 + 转 glyf 后这套值原样留着，于是引擎请求 `-28` 时 GDI 报出：

| 度量 | 我们的字体 | MS Gothic / SimSun |
|---|---|---|
| `tmHeight` | **40** | 28 |
| `tmAscent` / `tmDescent` | **32 / 8** | 24 / 4 |
| `tmInternalLeading` | **12** | 0 |

引擎把这个结构当「一行多高」用（对话框按可用高度算能放几行），行框被报大 1.448 倍，
算出的行数就变少，**短串（对话框人名）被拆到下一行，压到正文上**。换成系统字体就正常，
所以症状表现为「换字体缓解」。

实测要点：
- GDI 的 `TEXTMETRIC.tmAscent/tmDescent` **只从 `OS/2.usWinAscent/usWinDescent` 取**。只改 `hhea` 完全无效，只改 `usWin` 立即生效（`tmp` 里做过 A/B：`hhea 850` + `win 1160` 仍报 `tmHeight 40`）。
- `sTypoLineGap` 非 0 会被算进 `tmInternalLeading`，行高超过 1em。
- 引擎只用 `tmHeight` 与 `tmAscent`（exe 内 `GetTextMetricsA` **仅 `0x614C5` 一处调用**，随后只读 `[ebp-0x7c]`=`tmAscent` 与 `[ebp-0x84]`=`tmAscent`）；排版主循环在 `sub_4381A0`，行高就是字体像素大小、与 `tmHeight` 无关（`0x385BD` 起的 `[esi+0x14]+[esi+0xc]-round(size)-letter_space`）。
- 取字体**自身**的 em 框（`sTypo 880/-120`）而不是抄系统字体的 `220/36`：该 em 框能装下全部 CJK 字形（字集内汉字最高 `yMax 868`、最低 `yMin -108`，见 `measure_ink_box` 的自检）。西文下伸（`g -247`、`y -230`）天然超出 descent，系统字体同理，不属于异常。
- 全角字符的 advance 必须 == 1em（汉字 3101 个、假名 21 个、全角标点 64 个实测都是 1000）；半角保持源字体的 proportional 宽度，引擎对半角字母数字有单独的按词回溯（`0x385E8`），不应拉成等宽。

自检（`script/build_font.py` 每次构建都打印）：`行框 880/-120 = 1.000em`、`全角 ink`、`清掉未映射字形 N`；
字集 ink 超出 em 框会打 `WARNING`。离线校验脚本可复跑这三个判据：枚举 `fonttype=4`、用字零缺字、`tmHeight == 请求字号 且 tmInternalLeading == 0`。

## 12. 随包字体的硬性要求（实测闭环）

要让"游戏内字体列表能看到、设置界面显示的名字与实际渲染一致"，字体必须同时满足：

| 要求 | 证据 / 原因 |
|---|---|
| **必须是 TrueType(glyf) 轮廓** | OTF(CFF) 字体在 `EnumFontFamiliesExA` 回调里 `fonttype=2`(DEVICE)；游戏列表只收 `fonttype=4`(TRUETYPE)，所以 OTF 永远不出现在列表里（`script/build_font.py` 用 `Cu2QuPen` + `TTGlyphPen` 转 glyf，并把 `sfntVersion` 改成 `\0\1\0\0`） |
| **配置显示名 = `CreateFontA` 用名** | 两者写成不同的串（曾出现"配置返回中文名、`CreateFontA` 换 ASCII 名"）时，GDI 匹配不到字族会退回西文字体，整个文本对象都变豆腐块 |
| **垂直度量必须是 1em 行框** | 否则 `tmHeight`/`tmAscent`/`tmInternalLeading` 与字号不符，引擎算错行数，人名行被拆行压到正文上（见 §11.4） |

族名用中文只是为了让下拉框里好看，不是硬性要求：实测纯 ASCII 族名（`AOTEST`）与缺 `0x804` 记录的中文族名都能正常枚举、选中、渲染。引擎自己绘制字体名的路径确实会在双字节模式下把 ASCII 名两两配对（`AAAA` → `侬傲…`），但那与「字体能不能被选中」是两条路径，不要混淆（详见 `lessons-learned.md` §2）。

字重方面：引擎只请求 `400`（正文）与 `600`（粗体），见 `.rdata` `0x4D1AC0` 的 `cWeight = {0,200,400,600,600}`。所以随包字体出 **Medium(500) + Bold(700)** 两个 face，让 GDI 分别就近命中，避免合成加粗发毛。
