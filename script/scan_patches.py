"""全段特征扫描：从原生 exe 独立推导补丁点，用于核对 script/build_exe.py 的补丁表。

为什么需要这个脚本：`script/build_exe.py` 的补丁表是「已知答案」，逐点校验只能证明
「表里写的都改对了」，证明不了「表里没漏」。历史上就这么漏过一次——禁则判定实际有
9 组（36 处），而按「逐个已知函数核对」的做法只找到 8 组（32 处），漏掉的那组在
`0x464850` 这个 **IDA 未识别为函数** 的代码块里（`0x464A64`）。

所以这里改用「不依赖任何上层分析结果」的判据：直接在 .text 上按机器码特征扫描。
IDA 是否把某段识别成函数、是否有 xref，都不影响结果。

判据（都是本作实测的固定编码形态）：
  双字节判定   cmp r/m8, 0x9F   ->  3C 9F | 80 F8..FF 9F
  标点禁则     mov r32, 0x8141/0x8142/0x8176/0x8178
  字体 charset push 0x80（CreateFontA 调用点前）+ and cl/al,0x80

用法：
    python script/scan_patches.py --input <原生 cmvs32.exe>
    python script/scan_patches.py --input <原生 cmvs32.exe> --check   # 与补丁表比对

`--check` 退出码非零表示补丁表与扫描结果不一致（漏或多了）。
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_build_module():
    path = os.path.join(ROOT, "script", "build_exe.py")
    spec = importlib.util.spec_from_file_location("build_exe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def section_bytes(image: bytes, name: str) -> tuple[int, bytes]:
    """返回 (节 RVA, 节原始字节)。"""
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    nsections = struct.unpack_from("<H", image, pe + 6)[0]
    optsize = struct.unpack_from("<H", image, pe + 20)[0]
    table = pe + 24 + optsize
    for index in range(nsections):
        off = table + index * 40
        raw_name = image[off:off + 8].rstrip(b"\x00").decode("latin1")
        if raw_name != name:
            continue
        vsize, vaddr, rsize, roff = struct.unpack_from("<IIII", image, off + 8)
        return vaddr, image[roff:roff + max(rsize, vsize)]
    raise SystemExit("找不到节 %s" % name)


def scan_lead_bytes(text_rva: int, text: bytes) -> list[int]:
    """cmp r/m8, 9Fh：`3C 9F`（al）或 `80 /7 ib`（F8..FF = eax..edi）。

    返回立即数的 RVA。注意 `8D 3C 9F` 是 `lea edi,[...]`，其第三字节也是 9F，
    会把 `3C 9F` 误认成 `cmp al,9Fh`——必须排除前一个字节是 8D 的情况。
    """
    hits = []
    for index in range(len(text) - 1):
        if text[index] == 0x3C and text[index + 1] == 0x9F:
            if index > 0 and text[index - 1] == 0x8D:
                continue                     # lea 的 ModRM，不是 cmp al,imm8
            hits.append(text_rva + index + 1)            # 立即数在指令 +1
        elif (text[index] == 0x80 and 0xF8 <= text[index + 1] <= 0xFF
              and index + 2 < len(text) and text[index + 2] == 0x9F):
            hits.append(text_rva + index + 2)            # 立即数在指令 +2
    return hits


# mov r32, imm32 的 opcode（B8..BF，寄存器依次 eax..edi）
MOV_R32 = {0xB8: "eax", 0xB9: "ecx", 0xBA: "edx", 0xBB: "ebx",
           0xBC: "esp", 0xBD: "ebp", 0xBE: "esi", 0xBF: "edi"}

PUNCT_IMAGES = (0x8141, 0x8142, 0x8176, 0x8178)


def scan_punctuation(text_rva: int, text: bytes) -> list[tuple[int, int, str]]:
    """mov r32, <SJIS 抽点码位>：返回 [(指令 VA, 原码位, 寄存器)]。"""
    hits = []
    for index in range(len(text) - 4):
        opcode = text[index]
        if opcode not in MOV_R32:
            continue
        value = struct.unpack_from("<I", text, index + 1)[0]
        if value in PUNCT_IMAGES:
            hits.append((text_rva + index, value, MOV_R32[opcode]))
    return hits


def scan_charset_enum(text_rva: int, text: bytes) -> list[int]:
    """字体列表的 lfCharSet：`and cl,80h`(80 E1 80) 与 `and al,80h`(24 80)。

    两者都必须紧跟在 `neg/sbb` 之后（`1A C9`=sbb cl,cl / `1A C0`=sbb al,al）：
    那是 `charset = shift_jis ? 0x80 : 0` 的固定实现。少了这个前提会把
    CRT 的 `__pow_default`（0x4B9DF1，`and cl,80h` 取 double 符号位）当成字体
    charset——它跟字体毫无关系。
    """
    hits = []
    for index in range(len(text) - 3):
        if (text[index] == 0x80 and text[index + 1] == 0xE1 and text[index + 2] == 0x80
                and index >= 2 and text[index - 2] == 0x1A and text[index - 1] == 0xC9):
            hits.append(text_rva + index + 2)            # 立即数
        elif (text[index] == 0x24 and text[index + 1] == 0x80
              and index >= 2 and text[index - 2] == 0x1A and text[index - 1] == 0xC0
              and index + 3 < len(text) and text[index + 2] == 0x88):
            hits.append(text_rva + index + 1)            # 立即数
    return hits


def scan_charset_push(text_rva: int, text: bytes) -> list[int]:
    """CreateFontA 的 iCharSet：`push 80h` 紧跟在 `jz +7` 之后（4 个调用点的固定形态）。

    形态：`74 07 68 80 00 00 00`（jz 跳过 push）+ 后来的 `6A 00`。
    只认这个 7 字节组合，避免把其它 `68 80 00 00 00` 当作 charset。
    """
    hits = []
    pattern = b"\x74\x07\x68\x80\x00\x00\x00"
    start = 0
    while True:
        index = text.find(pattern, start)
        if index < 0:
            break
        hits.append(text_rva + index + 3)                # 立即数（0x80 那字节）
        start = index + 1
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", required=True, help="原生 cmvs32.exe")
    parser.add_argument("--check", action="store_true",
                        help="与 script/build_exe.py 的补丁表比对，不一致则非零退出")
    args = parser.parse_args()

    image = open(args.input, "rb").read()
    text_rva, text = section_bytes(image, ".text")
    image_base = 0x400000
    failures = []

    lead = scan_lead_bytes(text_rva, text)
    punct = scan_punctuation(text_rva, text)
    enum = scan_charset_enum(text_rva, text)
    push = scan_charset_push(text_rva, text)

    print("=== 扫描结果（不依赖 IDA 函数识别）")
    print("双字节判定 cmp r/m8,9Fh : %d 处" % len(lead))
    for va in lead:
        print("    0x%06X" % (image_base + va))
    print("标点禁则 mov r32,SJIS   : %d 处" % len(punct))
    for va, value, reg in punct:
        print("    0x%06X  0x%04X  %s" % (image_base + va, value, reg))
    print("字体列表 and r8,80h     : %d 处  %s"
          % (len(enum), ["0x%06X" % (image_base + v) for v in enum]))
    print("CreateFontA push 80h    : %d 处  %s"
          % (len(push), ["0x%06X" % (image_base + v) for v in push]))

    if not args.check:
        return 0

    # ── 与补丁表比对 ──
    # 两边锚点不同：补丁表存的是「改写区间的起始地址」（可能是指令起始，
    # 比如 charset 的 `74 07 68 80..` 共 7 字节），扫描存的是「立即数字节的地址」。
    # 所以不能用地址相等来比，要用「扫描到的地址是否落在某个表项的改写区间内」。
    module = load_build_module()
    patches = module.build_patch_list(title_address=0)
    table = {address: (expect, note) for address, expect, _rep, note in patches}

    def compare(label, scanned_rva, picker):
        """scanned_rva 是 RVA 列表；picker(addr, entry) 判断表项属于哪一类。"""
        selected = {addr: entry for addr, entry in table.items() if picker(addr, entry)}
        covered = set()
        matched = 0
        for rva in scanned_rva:
            va = image_base + rva
            hit = None
            for addr, (expect, _note) in selected.items():
                if addr <= va < addr + len(expect):
                    hit = addr
                    break
            if hit is None:
                covered.add((va, None))          # 扫描发现、表里没有
            else:
                matched += 1
                covered.add((hit, hit))
        missing = [addr for addr in selected if (addr, addr) not in covered]
        extra = [va for va, hit in covered if hit is None]

        print("\n=== %s 比对" % label)
        print("  补丁表 %d 处 / 扫描 %d 处 / 命中 %d 处"
              % (len(selected), len(scanned_rva), matched))
        if extra:
            print("  表里漏掉（扫描发现的）:")
            for va in sorted(extra):
                print("    0x%06X  <== 缺" % va)
            failures.append("%s：补丁表漏 %d 处" % (label, len(extra)))
        if missing:
            print("  扫描未命中（表里多写的地址）:")
            for addr in sorted(missing):
                print("    0x%06X  %s" % (addr, selected[addr][1]))
            failures.append("%s：扫描未命中 %d 处" % (label, len(missing)))
        if not extra and not missing:
            print("  一致")

    # 双字节判定：补丁表里 1 字节、期望 9F
    compare("双字节判定", lead,
            lambda addr, entry: entry[0] == b"\x9f")
    # 标点禁则：5 字节 mov 形态，立即数低 2 字节落在 PUNCT_IMAGES
    def is_punct(addr, entry):
        expect = entry[0]
        if len(expect) != 5:
            return False
        return struct.unpack_from("<I", expect, 1)[0] in PUNCT_IMAGES
    compare("标点禁则", [va for va, _value, _reg in punct], is_punct)
    # 字体列表：`and cl,80h`(80 E1 80) 与 `and al,80h`(24 80)，表项可能带后续字节
    compare("字体列表 charset", enum,
            lambda addr, entry: entry[0].startswith(b"\x80\xe1\x80")
            or entry[0].startswith(b"\x24\x80"))
    # CreateFontA charset
    compare("CreateFontA charset", push,
            lambda addr, entry: entry[0].startswith(b"\x74\x07\x68\x80"))

    if failures:
        print("\n不一致 %d 项：" % len(failures), file=sys.stderr)
        for item in failures:
            print("  ✗ " + item, file=sys.stderr)
        return 1
    print("\n补丁表与全段扫描完全一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
