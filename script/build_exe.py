"""从原生 cmvs32.exe 产出打过全量补丁的 exe。

构建期把全部字节补丁（代码等长改写 + .rdata 字面量原位覆写）写进 exe，再追加一个只做「字体注册」的 .cnpt 节。

做法：
  1. 逐点校验期望字节（任一不符即整体中止，绝不产出「一半中文一半乱码」的 exe）；
  2. 就地改写代码补丁点与 SJIS 字面量（见 STRING_GBK）；
  3. 追加 .cnpt 节（exe/build.sh 产出的机器码 + 末尾的 GBK 标题串），
     AddressOfEntryPoint 指向它；
  4. 清掉损坏的证书目录（见 drop_certificate）、重算 CheckSum。

为什么可以就地改而不用「重排」：所有补丁点都是等长替换
  - 立即数字节 0x9F→0xFE、imm32 的低 2 字节、and 掩码 0x80→0x86
  - 条件跳转 74 07 → 90 90（两个 nop，不改变控制流长度）
  - lea r32,[r32+120h]（6 B）→ mov r32,imm32（6 B）
所以 .text 长度、所有相对地址、节表布局全部不变。

用法：
    python script/build_exe.py --input <原生 cmvs32.exe> --report    # 只打印补丁点
    python script/build_exe.py --input <原生 cmvs32.exe> \\
        --payload tmp/build/exe_payload.bin --out patch/cmvs32.exe
"""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys

# 原生 exe 的 SHA-256：构建闸门。Steam 一旦更新游戏这个值就变，
# 与其产出可疑文件，不如直接拒绝并提示重新适配。
EXPECTED_SHA256 = "3a2ec3af6a16a4f36d72faf9e7cb14e2bcc883fbf22fb31da5d69434cc53727e"

IMAGE_BASE = 0x400000
PE32_MAGIC = 0x10B

GBK_FACE = bytes((0xCB, 0xBC, 0xD4, 0xB4, 0xBA, 0xDA, 0xCC, 0xE5))   # 思源黑体
TITLE_GBK = bytes((0xC7, 0xE0, 0xC4, 0xF1,      # 青 鸟
                   0xA1, 0xBE, 0xBC, 0xF2,      # 【 简
                   0xCC, 0xE5, 0xD6, 0xD0,      # 体 中
                   0xCE, 0xC4, 0xA1, 0xBF))     # 文 】

# ───────────────────────── 补丁表 ─────────────────────────
#
# 每项：(VA, 期望字节, 替换字节, 说明)。说明写「改什么 + 依据哪个函数」，
# 期望字节一律从文件里读出来再写进来，不凭印象手抄（lessons-learned §14）。

# charset：CreateFontA 的 iCharSet 只有 0x80(SJIS)/0x00 两档，来自 initial.cfg 的
# FONT_SHIFT_JIS。4 个调用点形状固定：
#     74 07    jz  +7        ; 配置为 0 时跳去 push 0
#     68 80 00 00 00         push 80h
#     ...
#     6A 00    push 0        ; ← jz 的目标
# 把 jz 换成两个 nop ⇒ 恒走 push 分支；再把立即数 0x80 换成 0x86(GB2312)。
# 实测不能改成 EB 07：那会跳进 else 拿到 charset 0，反而丢了中文字形。
CHARSET_CREATE = (
    (0x461917, b"\x74\x07\x68\x80\x00\x00\x00", b"\x90\x90\x68\x86\x00\x00\x00",
     "sub_4618E0：CreateFontA charset 0x80->0x86"),
    (0x4619F6, b"\x74\x07\x68\x80\x00\x00\x00", b"\x90\x90\x68\x86\x00\x00\x00",
     "sub_461960 第 1 处：CreateFontA charset 0x80->0x86"),
    (0x461A42, b"\x74\x07\x68\x80\x00\x00\x00", b"\x90\x90\x68\x86\x00\x00\x00",
     "sub_461960 第 2 处：CreateFontA charset 0x80->0x86"),
    (0x461ADD, b"\x74\x07\x68\x80\x00\x00\x00", b"\x90\x90\x68\x86\x00\x00\x00",
     "sub_461A90：CreateFontA charset 0x80->0x86"),
)

# 字体选择列表：lfCharSet 由 `neg/sbb/and` 现算（cl = sub_419A50() ? 0x80 : 0），
# 改掩码只能得到 0x86 之外的 0；改成 mov cl,0x86 才是无条件 GB2312。
# and cl,80h = 80 E1 80 (3 B) → mov cl,86h = B1 86 (2 B) + nop (1 B)。
CHARSET_ENUM = (
    (0x419C47, b"\x80\xe1\x80", b"\xb1\x86\x90",
     "sub_419C10：字体列表 lfCharSet 强制 0x86"),
    (0x491FAE, b"\x24\x80\x88\x45\xd7", b"\xb0\x86\x88\x45\xd7",
     "sub_491F80：字体列表 lfCharSet 强制 0x86"),
)

# 双字节判定：`cmp X,81h / jb / cmp X,9Fh / jbe`（另一支 `lea t,[X+20h]; cmp t,1Ch`）。
# GBK 首字节可到 0xFE，且常用汉字引导字节 0xB0-0xDF 落在 SJIS 半角片假名区被排除，
# 表现为「一个字按半格算、正文框缩窄一半」。
LEAD_BYTE = (
    (0x4182F9, "sub_418150 `cmp dl,9Fh` 的立即数"),
    (0x419D39, "sub_419D30 `cmp cl,9Fh` 的立即数"),
    (0x41A04B, "sub_41A040 `cmp al,9Fh` 的立即数"),
    (0x41A089, "`cmp cl,9Fh` 的立即数"),
    (0x41A0D6, "`cmp al,9Fh` 的立即数"),
    (0x41A146, "`cmp al,9Fh` 的立即数"),
    (0x41A1B9, "`cmp bl,9Fh` 的立即数"),
    (0x41A2CB, "`cmp dl,9Fh` 的立即数"),
    (0x41A3A9, "`cmp cl,9Fh` 的立即数"),
)

# 标点禁则（行首禁则）：换行判定里硬编码「、。」』不落行首」的 SJIS 码位，
# 形状统一为 `mov r32,imm32`（5 字节），只改立即数低 2 字节。
#   SJIS 0x8141 '、' -> GBK 0xA1A2
#   SJIS 0x8142 '。' -> GBK 0xA1A3
#   SJIS 0x8176 '」' -> GBK 0xA1B9
#   SJIS 0x8178 '』' -> GBK 0xA1BB
# imm32 是小端，故「低字节在低地址」：0xA1A2 → 字节 A2 A1。
# 9 组 ×4 码位 = 36 处。第 9 组（0x464A64）在 IDA 未识别为函数的代码块里，
# 完整性由 script/scan_patches.py 的全段扫描保证。
PUNCT_GROUPS = (
    (0x8141, 0xA1A2, "、",
     (0x437EE0, 0x439AD5, 0x43A836, 0x46336D, 0x46390E,
      0x463FC5, 0x464A64, 0x465874, 0x465AC7)),
    (0x8142, 0xA1A3, "。",
     (0x437EEE, 0x439ADF, 0x43A844, 0x463377, 0x463918,
      0x463FCF, 0x464A6E, 0x46587E, 0x465AD1)),
    (0x8176, 0xA1B9, "」",
     (0x437EFC, 0x439AE9, 0x43A852, 0x463381, 0x463922,
      0x463FD9, 0x464A78, 0x465888, 0x465ADB)),
    (0x8178, 0xA1BB, "』",
     (0x437F0A, 0x439AF3, 0x43A860, 0x46338B, 0x46392C,
      0x463FE3, 0x464A82, 0x465892, 0x465AE5)),
)

# 用 `mov edx,imm32`（BA）而不是 `mov eax,imm32`（B8）的站点
PUNCT_EDX_SITES = frozenset((0x437EE0, 0x437EEE, 0x437EFC, 0x437F0A))

SJIS_GOTHIC = bytes((0x82, 0x6C, 0x82, 0x72, 0x20, 0x83, 0x53, 0x83,
                     0x56, 0x83, 0x62, 0x83, 0x4E, 0x00))
ASCII_GOTHIC = b"MS Gothic\x00"

DEFAULT_FACE = (
    (0x4D0BF8, SJIS_GOTHIC, "真正的 lpDefault（sub_41D490 的 GetPrivateProfileStringA 参数）"),
    (0x4E9298, SJIS_GOTHIC, "sub_419BF0 lstrcpyA 进字体对象"),
    (0x4D1AD4, ASCII_GOTHIC, "ASCII 字面量（sub_461840 某分支）"),
    (0x4E9670, SJIS_GOTHIC, "FONT 设置全局初值"),
    (0x4E97B0, SJIS_GOTHIC, "字体列表比对当前选中项用的副本"),
)

# 标题：sub_475920@0x476BB5 与 sub_48A1F0@0x48A21D 用 `lea r32,[reg+120h]` 取标题前缀，
# 改成 `mov r32,imm32` 指向新节里的 GBK 串（6 字节等长）。
# 寄存器按原指令走：476BB5 是 eax，48A21D 是 ecx。
TITLE_LEA_SITES = (
    (0x476BB5, b"\x8d\x87\x20\x01\x00\x00", 0xB8, "sub_475920 标题前缀"),
    (0x48A21D, b"\x8d\x8f\x20\x01\x00\x00", 0xB9, "sub_48A1F0 标题前缀"),
)

TITLE_SEPARATOR = (0x4D1DB4, b"\x81\x40", b"\xa1\xa1",
                   "标题分隔符：SJIS 全角空格 -> GBK 全角空格")

# .rdata 里的 ANSI(SJIS) 字面量：引擎用 MessageBoxA / SetDlgItemTextA /
# SetWindowTextA 这些 ACP 通路显示它们，中文 Windows（ACP=GBK）下全是乱码
# （`再生デバイスが変更されました。` → `再生...` 的 SJIS 字节被按 GBK 解）。
# 做法：原位覆写，GBK 字节必须（连同 NUL）落在原 SJIS 串的槽内，剩余补 0x00；
# 不动任何代码与指针，所以不增加补丁点寻址面。
# 每项：(VA, SJIS 原文, GBK 译文, 分类说明)。SJIS 原文必须与文件里逐字节一致。
STRING_GBK = (
    # ── A. 确认对话框：正常游玩必然出现（DialogBoxParamA + SetDlgItemTextA）──
    (0x4D1008, "ゲーム終了の確認", "退出确认", "退出确认标题"),
    (0x4D101C, "ゲームを終了させますか？", "要退出游戏吗？", "退出确认正文"),
    (0x4D1038, "タイトルへ戻る確認", "返回标题确认", "返回标题确认标题"),
    (0x4D104C, "タイトルに戻っても宜しいですか？", "要返回标题画面吗？", "返回标题确认正文"),
    (0x4D1D54, "セーブの確認", "存档确认", "存档确认标题"),
    (0x4D1D64, "上記のデータに上書きしますか？", "要覆盖上述数据吗？", "存档覆盖确认"),
    (0x4D1D84, "ロードの確認", "读档确认", "读档确认标题"),
    (0x4D1D94, "上記のデータをロードしますか？", "要读取上述数据吗？", "读档确认正文"),
    (0x4D110C, "設定を変更しますか？", "要更改设置吗？", "设置更改确认"),
    (0x4D1070, "システム情報", "系统信息", "系统信息标题"),
    (0x4D1080, "復元機能", "恢复功能", "恢复功能标题"),
    (0x4D108C, "直前のセーブ動作を無効にしますか？", "要禁用上一次的存档操作吗？",
     "恢复功能确认"),
    (0x4D10B0, "ロードする前の状態に戻しますか？", "要回到读取之前的状态吗？",
     "回滚确认"),
    (0x4D10D4, "画像の保存", "保存图片", "保存 CG 标题"),
    (0x4D1150, "サウンド品質の変更[設定は次回起動時から有効]",
     "声音品质更改[设置将在下次启动时生效]", "声音品质更改标题"),
    (0x4D1180, "サウンドの品質を『標準』に設定しますか？",
     "要把声音品质设为『标准』吗？", "声音品质→标准确认"),
    (0x4D11AC, "サウンドの品質を『高音質』に設定しますか？",
     "要把声音品质设为『高音质』吗？", "声音品质→高音质确认"),
    (0x4D1CCC, "フォントの選択", "选择字体", "字体选择标题"),
    # ── B. 引擎告警 / 错误弹窗（MessageBoxA，inline 字面量）──
    (0x4D0FB0, "サウンド警告", "声音警告", "弹窗标题：音频设备变化"),
    (0x4D0FC0, "再生デバイスが変更されました。", "播放设备已更改。",
     "弹窗正文：音频设备变化"),
    (0x4D0FE0, "内部異常　CODE=%x8H", "内部异常　CODE=%x8H",
     "弹窗标题：内部异常（含全角空格，保留 %x8H 格式符）"),
    (0x4D0FF4, "内部スクリプト異常", "内部脚本异常", "弹窗正文：内部异常"),
    (0x4D09C8, "初期化異常", "初始化异常", "弹窗标题：设备初始化失败"),
    (0x4D09D4, "デバイスの初期化に失敗しました。", "设备初始化失败。",
     "弹窗正文：设备初始化失败"),
    (0x4D0A40, "サウンドクラス初期化異常", "音频类初始化异常",
     "弹窗标题：音频类创建失败"),
    (0x4D0A5C, "サウンドクラスの生成に失敗しました。", "音频类创建失败。",
     "弹窗正文：音频类创建失败"),
    (0x4D13AC, "テクスチャー異常", "纹理异常", "弹窗标题：纹理失败"),
    (0x4D13C0, "テクスチャーの生成に失敗しました。", "纹理生成失败。",
     "弹窗正文：纹理生成失败"),
    (0x4D1424, "空テクスチャー生成に失敗しました。", "空纹理生成失败。",
     "弹窗正文：空纹理生成失败"),
    (0x4D13E4, "内部ファイル未発見異常", "内部文件未找到异常",
     "弹窗标题：内部文件缺失"),
    (0x4D13FC, "指定した名前が見つかりませんでした。", "未找到指定的名称。",
     "弹窗正文：内部文件缺失"),
    (0x4D12E4, "ファイル[%s]をオープンできませんでした。", "无法打开文件[%s]。",
     "弹窗正文：文件打开失败（保留 %s 格式符）"),
    (0x4D1310, "ファイル異常", "文件异常", "弹窗标题：文件打开失败"),
    (0x4D1AE0, "ルビ異常", "注音异常", "弹窗标题：注音超量"),
    (0x4D1AEC, "ルビ文字の総数オーバー", "注音文字总数超限",
     "弹窗正文：注音超量"),
    (0x4D1DBC, "割り込み定義異常", "中断定义异常", "弹窗标题：中断注册失败"),
    (0x4D1DD0, "割り込みの登録に失敗しました。", "中断的注册失败。",
     "弹窗正文：中断注册失败"),
    (0x4C756C, "パックファイル異常", "资源包异常", "弹窗标题：资源包异常"),
    (0x4C7580, "パックファイルの形式が異常です。", "资源包格式异常。",
     "弹窗正文：资源包格式异常"),
    (0x4C75A4, "パックファイルが破損しているので終了します。",
     "资源包已损坏，游戏将退出。", "弹窗正文：资源包损坏"),
    (0x4C74C0, "異常", "异常", "弹窗标题：数据展开失败"),
    (0x4C74C8, "データの展開に失敗しました。", "数据展开失败。",
     "弹窗正文：数据展开失败"),
)


def string_patch(va: int, sjis: str, gbk: str, note: str):
    """构造单条字面量原位覆写补丁。GBK 超出原槽长直接抛异常（需另找空间）。"""
    expect = sjis.encode("cp932") + b"\x00"
    replacement = gbk.encode("gbk") + b"\x00"
    if len(replacement) > len(expect):
        raise ValueError("0x%06X 译文 %d 字节超出原槽 %d 字节（%s）"
                         % (va, len(replacement), len(expect), note))
    replacement = replacement + b"\x00" * (len(expect) - len(replacement))
    return (va, expect, replacement, "字面量 GBK：%s" % note)


def pad_to(data: bytes, size: int) -> bytes:
    if len(data) > size:
        raise ValueError("新串 %d 字节超过原空间 %d" % (len(data), size))
    return data + b"\x00" * (size - len(data))


def build_patch_list(title_address: int | None = None):
    """返回 [(VA, expected, replacement, note), ...]。

    title_address 为 None 时标题补丁用占位地址（供 --report 预览），
    实际应用时必须给出新节里标题串的 VA。
    """
    patches = []
    patches.extend(CHARSET_CREATE)
    patches.extend(CHARSET_ENUM)

    for address, note in LEAD_BYTE:
        patches.append((address, b"\x9f", b"\xfe", note))

    for sjis, gbk, name, sites in PUNCT_GROUPS:
        low, high = sjis & 0xFF, sjis >> 8
        new_low, new_high = gbk & 0xFF, gbk >> 8
        for address in sites:
            opcode = 0xBA if address in PUNCT_EDX_SITES else 0xB8
            expect = bytes((opcode, low, high, 0x00, 0x00))
            replace = bytes((opcode, new_low, new_high, 0x00, 0x00))
            patches.append((address, expect, replace,
                            "禁则 '%s' 0x%04X->0x%04X" % (name, sjis, gbk)))

    for address, expect, note in DEFAULT_FACE:
        patches.append((address, expect, pad_to(GBK_FACE, len(expect)),
                        "默认字体 %s" % note))

    for address, expect, opcode, note in TITLE_LEA_SITES:
        target = title_address if title_address is not None else 0
        # mov r32,imm32 = 5 字节，原 lea 是 6 字节：补一个 nop 保持长度
        replace = bytes((opcode,)) + struct.pack("<I", target) + b"\x90"
        patches.append((address, expect, replace,
                        "%s lea->mov（指向新节 GBK 串）" % note))

    for address, sjis, gbk, note in STRING_GBK:
        patches.append(string_patch(address, sjis, gbk, note))

    address, expect, replace, note = TITLE_SEPARATOR
    patches.append((address, expect, replace, note))
    return patches


def rva_to_offset(image: bytes, rva: int) -> int:
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    nsections = struct.unpack_from("<H", image, pe + 6)[0]
    optsize = struct.unpack_from("<H", image, pe + 20)[0]
    table = pe + 24 + optsize
    for index in range(nsections):
        off = table + index * 40
        vsize, vaddr, rsize, roff = struct.unpack_from("<IIII", image, off + 8)
        span = max(vsize, rsize)
        if vaddr <= rva < vaddr + span:
            return roff + (rva - vaddr)
    raise ValueError("RVA 0x%X 不在任何节内" % rva)


def verify(image: bytes, patches) -> None:
    """逐点校验期望字节。任一不符即抛异常，不产出可疑文件。"""
    problems = []
    for address, expect, replace, note in patches:
        if len(expect) != len(replace):
            problems.append("0x%06X 长度不一致 %d vs %d（%s）"
                            % (address, len(expect), len(replace), note))
            continue
        try:
            offset = rva_to_offset(image, address - IMAGE_BASE)
        except ValueError as error:
            problems.append("0x%06X %s" % (address, error))
            continue
        actual = image[offset:offset + len(expect)]
        if actual != expect:
            problems.append("0x%06X 期望 %s 实际 %s（%s）"
                            % (address, expect.hex(" "), actual.hex(" "), note))
    if problems:
        raise SystemExit("补丁点校验失败 %d 处：\n  %s"
                         % (len(problems), "\n  ".join(problems)))


def apply(image: bytearray, patches) -> None:
    for address, _expect, replace, _note in patches:
        offset = rva_to_offset(image, address - IMAGE_BASE)
        image[offset:offset + len(replace)] = replace


def patch_checksum(image: bytearray) -> None:
    """按 PE 规范重算 OptionalHeader.CheckSum。"""
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    opt = pe + 24
    struct.pack_into("<I", image, opt + 64, 0)
    total = 0
    length = len(image)
    for index in range(0, length - (length % 2), 2):
        total += struct.unpack_from("<H", image, index)[0]
        total = (total & 0xFFFF) + (total >> 16)
    if length % 2:
        total += image[length - 1]
        total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    struct.pack_into("<I", image, opt + 64, (total + length) & 0xFFFFFFFF)


def drop_certificate(image: bytearray) -> int:
    """清掉损坏的证书目录，返回清掉的项数。

    原生 exe 的 DataDirectory[4] = 0x101400 / 7520 字节，但 0x101400 落在 .rsrc raw
    尾部（内容是 XML manifest），真正的 WIN_CERTIFICATE 头在 0x101600，长度也是 7520。
    也就是这个目录本来就指向错位的数据 —— 所以现在 Get-AuthenticodeSignature 报
    NotSigned。改字节之后即便保留目录，签名也不可能再通过，因此直接把目录清零，
    让工具如实报 NotSigned，而不是报一个更吓人的 CORRUPT。

    不裁掉文件末尾的证书 blob：裁与不裁对结果没有区别，少动字节。
    """
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    opt = pe + 24
    security = opt + 96 + 8 * 4
    va, size = struct.unpack_from("<II", image, security)
    if not va and not size:
        return 0
    struct.pack_into("<II", image, security, 0, 0)
    return 1


def probe_section_rva(image: bytes) -> int:
    """算出新节将占用的 RVA（exe/build.sh 用它决定链接基址）。"""
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    nsections = struct.unpack_from("<H", image, pe + 6)[0]
    optsize = struct.unpack_from("<H", image, pe + 20)[0]
    opt = pe + 24
    section_align = struct.unpack_from("<I", image, opt + 32)[0]
    table = opt + optsize
    last = table + (nsections - 1) * 40
    last_vsize, last_vaddr, last_rawsize = struct.unpack_from("<III", image, last + 8)
    span = last_vaddr + max(last_vsize, last_rawsize)
    return (span + section_align - 1) // section_align * section_align


def append_section(image: bytearray, payload: bytes, name: bytes = b".cnpt",
                   entry_offset: int = 0) -> int:
    """追加载荷为新节，返回新节 RVA。"""
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    if struct.unpack_from("<H", image, pe + 24)[0] != PE32_MAGIC:
        raise ValueError("只支持 PE32")
    nsections = struct.unpack_from("<H", image, pe + 6)[0]
    optsize = struct.unpack_from("<H", image, pe + 20)[0]
    opt = pe + 24
    size_of_image = struct.unpack_from("<I", image, opt + 56)[0]
    size_of_headers = struct.unpack_from("<I", image, opt + 60)[0]
    section_align, file_align = struct.unpack_from("<II", image, opt + 32)
    table = opt + optsize
    if table + nsections * 40 + 40 > size_of_headers:
        raise ValueError("节表空间不足")

    def align_up(value, alignment):
        return (value + alignment - 1) // alignment * alignment

    new_vaddr = probe_section_rva(bytes(image))
    new_rawoff = align_up(len(image), file_align)
    new_rawsize = align_up(len(payload), file_align)

    image.extend(b"\x00" * (new_rawoff - len(image)))
    image.extend(payload)
    image.extend(b"\x00" * (new_rawsize - len(payload)))

    # 节必须可写：载荷里的 static 缓冲（g_dir / path / g_line…）都是 .bss，
    # 运行时要写入。若省掉 MEM_WRITE，写这些变量就是「向只读页写入」→ 0xC0000005。
    flags = 0x00000020 | 0x20000000 | 0x40000000 | 0x80000000   # CODE|EXEC|READ|WRITE
    struct.pack_into("<8sIIIIIIHHI", image, table + nsections * 40,
                     name.ljust(8, b"\x00"), len(payload), new_vaddr, new_rawsize,
                     new_rawoff, 0, 0, 0, 0, flags)
    struct.pack_into("<H", image, pe + 6, nsections + 1)
    struct.pack_into("<I", image, opt + 56,
                     max(size_of_image, align_up(new_vaddr + len(payload), section_align)))
    struct.pack_into("<I", image, opt + 4,
                     struct.unpack_from("<I", image, opt + 4)[0] + new_rawsize)
    struct.pack_into("<I", image, opt + 16, new_vaddr + entry_offset)   # AddressOfEntryPoint
    return new_vaddr


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", required=True, help="原生 cmvs32.exe")
    parser.add_argument("--payload", help=".cnpt 节机器码（exe/build.sh 产物）")
    parser.add_argument("--out", help="输出 exe")
    parser.add_argument("--report", action="store_true", help="只打印补丁点")
    parser.add_argument("--probe", action="store_true", help="只打印新节 RVA")
    parser.add_argument("--force", action="store_true", help="跳过 SHA-256 闸门")
    args = parser.parse_args()

    with open(args.input, "rb") as stream:
        original = stream.read()

    if args.probe:
        print("probe 0x%x" % probe_section_rva(original))
        return 0

    digest = hashlib.sha256(original).hexdigest()
    if digest != EXPECTED_SHA256 and not args.force:
        print("原生 exe 的 SHA-256 与适配基准不符：\n  期望 %s\n  实际 %s\n"
              "游戏可能已更新，补丁点需要重新核对。确认无误可加 --force。"
              % (EXPECTED_SHA256, digest), file=sys.stderr)
        return 1

    if args.report:
        patches = build_patch_list(title_address=0)
        for address, expect, replace, note in patches:
            print("0x%06X  %-17s -> %-17s  %s"
                  % (address, expect.hex(" "), replace.hex(" "), note))
        print("共 %d 处" % len(patches))
        return 0

    if not args.payload or not args.out:
        print("需要 --payload 与 --out（或 --report / --probe）", file=sys.stderr)
        return 2

    with open(args.payload, "rb") as stream:
        payload = stream.read()
    if not payload:
        print("payload 为空", file=sys.stderr)
        return 1

    # 标题串接在载荷末尾：位置由这里决定，不依赖 C 代码布局。
    title_in_payload = len(payload)
    payload = payload + TITLE_GBK + b"\x00"
    new_rva = probe_section_rva(original)
    title_address = IMAGE_BASE + new_rva + title_in_payload

    # 入口偏移与 .bss 边界只能由 exe/build.sh 产出（它从 nm 取符号）
    sidecar = args.payload + ".info"
    if not os.path.isfile(sidecar):
        print("缺少链接信息：请先跑 exe/build.sh（它会生成 %s）" % sidecar,
              file=sys.stderr)
        return 1
    with open(sidecar, encoding="utf-8") as stream:
        info = __import__("json").load(stream)
    entry_offset = info["entry_offset"]
    payload_code_size = info["payload_size"]
    if info.get("bss_size"):
        # 确认 .bss 真的被 payload_build 纳入排布（它必须 >= .bss 末址 - 载荷首址）
        bss_end_rel = info["bss_start"] + info["bss_size"]
        if bss_end_rel > IMAGE_BASE + new_rva + payload_code_size:
            print("payload 未覆盖 .bss：.bss 末 0x%X > 载荷末 0x%X\n"
                  "请检查 script/payload_build.py 是否包含 .bss"
                  % (bss_end_rel, IMAGE_BASE + new_rva + payload_code_size),
                  file=sys.stderr)
            return 1
    if not 0 <= entry_offset < payload_code_size:
        print("入口偏移 %d 越界（载荷 %d 字节）" % (entry_offset, payload_code_size),
              file=sys.stderr)
        return 1

    patches = build_patch_list(title_address=title_address)
    verify(original, patches)

    image = bytearray(original)
    apply(image, patches)
    cleaned = drop_certificate(image)
    appended = append_section(image, payload, entry_offset=entry_offset)
    if appended != new_rva:
        raise SystemExit("新节 RVA 与探测值不一致：0x%X vs 0x%X" % (appended, new_rva))
    patch_checksum(image)

    with open(args.out, "wb") as stream:
        stream.write(bytes(image))

    print("原生 %d 字节 -> 补丁 %d 字节" % (len(original), len(image)))
    print("补丁点 %d 处；新节 RVA 0x%X（%d 字节）；入口 +0x%X；标题串 @0x%X"
          % (len(patches), new_rva, len(payload), entry_offset, title_address))
    print("清证书目录 %d 项；CheckSum 已重算" % cleaned)
    print("输出 %s\nsha256 %s"
          % (args.out, hashlib.sha256(bytes(image)).hexdigest()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
