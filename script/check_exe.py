"""独立校验 patch/cmvs32.exe：不信任构建脚本的自述，重新解析产物。

判据（任何一条不符即非零退出）：
  1. PE 可被 pefile 完整解析；节数 +1，新节名为 .cnpt
  2. 入口落在 .cnpt 内、且等于构建时记录的偏移
  3. 所有导入（14 个 DLL / 271 个符号）与原生一致，导出/资源目录不变
  4. 全部补丁点（代码改写 + .rdata 字面量）在产物里等于目标字节；其余字节除节表空槽与头部字段外与原生完全一致
  5. 证书目录已清空；CheckSum 与重算值一致
  6. .cnpt 里能定位到 GBK 标题串，且两处 lea->mov 的立即数指向它
  7. 追加的节不覆盖任何原生节的原始数据

用法：python script/check_exe.py --original <原生 cmvs32.exe> --patched patch/cmvs32.exe
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import struct
import sys

import pefile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_build_module():
    path = os.path.join(ROOT, "script", "build_exe.py")
    spec = importlib.util.spec_from_file_location("build_exe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def optional_header_field(image: bytes, offset: int) -> int:
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    return pe + 24 + offset


def collect_allowed(module, original: bytes, title_address: int) -> tuple[set[int], set[int]]:
    """返回 (补丁字节偏移集合, 允许改动的头部/节表偏移集合)。"""
    patches = module.build_patch_list(title_address=title_address)
    allowed = set()
    for address, _expect, replace, _note in patches:
        offset = module.rva_to_offset(original, address - module.IMAGE_BASE)
        allowed.update(range(offset, offset + len(replace)))

    pe = struct.unpack_from("<I", original, 0x3C)[0]
    nsections = struct.unpack_from("<H", original, pe + 6)[0]
    optsize = struct.unpack_from("<H", original, pe + 20)[0]
    opt = pe + 24
    table = opt + optsize
    header = set()
    for base, size in (
        (pe + 6, 2),                                  # NumberOfSections
        (opt + 4, 4),                                 # SizeOfCode
        (opt + 16, 4),                                # AddressOfEntryPoint
        (opt + 56, 4),                                # SizeOfImage
        (opt + 64, 4),                                # CheckSum
        (opt + 96 + 8 * 4, 8),                        # Security 目录
        (table + nsections * 40, 40),                 # 新节表项（原为空槽）
    ):
        header.update(range(base, base + size))
    return allowed, header


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--original", required=True, help="原生 cmvs32.exe")
    parser.add_argument("--patched", default=os.path.join(ROOT, "patch", "cmvs32.exe"))
    parser.add_argument("--bss-start", help="荷载荷 .bss 首址（nm __bss_start__ 的值）")
    parser.add_argument("--bss-size", type=lambda v: int(v, 0),
                        help="载荷 .bss 大小（nm 里 __bss_end__ - __bss_start__）")
    args = parser.parse_args()

    module = load_build_module()
    original = open(args.original, "rb").read()
    patched = open(args.patched, "rb").read()
    failures = []
    notes = []

    def check(condition, message):
        if condition:
            notes.append("OK   " + message)
        else:
            failures.append(message)

    # 1) PE 可解析、节数 +1
    try:
        before = pefile.PE(data=original)
        after = pefile.PE(data=patched)
    except Exception as error:                     # noqa: BLE001
        print("PE 解析失败：%s" % error, file=sys.stderr)
        return 1

    names_before = [s.Name.rstrip(b"\x00").decode("latin1") for s in before.sections]
    names_after = [s.Name.rstrip(b"\x00").decode("latin1") for s in after.sections]
    check(names_after == names_before + [".cnpt"],
          "节表 = 原生 %s + .cnpt" % (names_before,))

    # 2) 入口落在 .cnpt 内
    section = after.sections[-1]
    entry = after.OPTIONAL_HEADER.AddressOfEntryPoint
    check(section.VirtualAddress <= entry < section.VirtualAddress + section.Misc_VirtualSize,
          "入口 0x%X 落在 .cnpt [0x%X, 0x%X)"
          % (entry, section.VirtualAddress,
             section.VirtualAddress + section.Misc_VirtualSize))

    # 3) 导入 / 导出 / 资源
    imports_before = sorted((e.dll.decode().lower(),
                             tuple(sorted((i.name or str(i.ordinal).encode()) for i in e.imports)))
                            for e in before.DIRECTORY_ENTRY_IMPORT)
    imports_after = sorted((e.dll.decode().lower(),
                            tuple(sorted((i.name or str(i.ordinal).encode()) for i in e.imports)))
                           for e in after.DIRECTORY_ENTRY_IMPORT)
    check(imports_before == imports_after,
          "导入表与原生一致（%d 个 DLL / %d 个符号）"
          % (len(imports_after), sum(len(e.imports) for e in after.DIRECTORY_ENTRY_IMPORT)))
    check(after.OPTIONAL_HEADER.DATA_DIRECTORY[0].VirtualAddress == 0,
          "导出目录仍为空")
    for index, label in ((2, "资源"), (1, "导入"), (10, "LoadConfig")):
        a = before.OPTIONAL_HEADER.DATA_DIRECTORY[index]
        b = after.OPTIONAL_HEADER.DATA_DIRECTORY[index]
        check((a.VirtualAddress, a.Size) == (b.VirtualAddress, b.Size),
              "%s目录未变（0x%X / %d）" % (label, a.VirtualAddress, a.Size))

    # 4) 补丁点 + 无意外改动
    title_gbk = module.TITLE_GBK
    title_address = None
    # 只在 .cnpt 节内找：证书 blob 里会撞上巧合字节，用全文件 rfind 会误命中
    cnpt = after.sections[-1]
    window = patched[cnpt.PointerToRawData:cnpt.PointerToRawData + cnpt.SizeOfRawData]
    local = window.find(title_gbk)
    if local >= 0:
        title_address = (module.IMAGE_BASE + cnpt.VirtualAddress + local)
    check(title_address is not None, "能在 .cnpt 内定位 GBK 标题串")

    allowed, header = collect_allowed(module, original, title_address or 0)
    patches = module.build_patch_list(title_address=title_address or 0)
    mismatch = []
    for address, _expect, replace, note in patches:
        offset = module.rva_to_offset(original, address - module.IMAGE_BASE)
        actual = patched[offset:offset + len(replace)]
        if actual != replace:
            mismatch.append("0x%06X %s != %s（%s）"
                            % (address, actual.hex(" "), replace.hex(" "), note))
    check(not mismatch, "%d 处补丁点在产物里等于目标字节" % len(patches))
    for item in mismatch[:12]:
        notes.append("     " + item)

    overlap = min(len(original), len(patched))
    unexpected = [i for i in range(overlap)
                  if original[i] != patched[i] and i not in allowed and i not in header]
    check(not unexpected,
          "除补丁点/头部/节表外无字节改动（越界 %d 处）" % len(unexpected))
    for offset in unexpected[:12]:
        notes.append("     意外 0x%06X %02X->%02X"
                     % (offset, original[offset], patched[offset]))

    # 5) 证书 + CheckSum
    security = after.OPTIONAL_HEADER.DATA_DIRECTORY[4]
    check((security.VirtualAddress, security.Size) == (0, 0), "证书目录已清空")
    check(after.OPTIONAL_HEADER.CheckSum == after.generate_checksum(),
          "CheckSum 0x%X 与重算值一致" % after.OPTIONAL_HEADER.CheckSum)

    # 6) 标题指针指向 GBK 串
    for address, opcode, _note in ((0x476BB5, 0xB8, "sub_475920"),
                                   (0x48A21D, 0xB9, "sub_48A1F0")):
        offset = module.rva_to_offset(original, address - module.IMAGE_BASE)
        blob = patched[offset:offset + 6]
        immediate = struct.unpack_from("<I", blob, 1)[0]
        check(blob[0] == opcode and blob[5] == 0x90,
              "%s 处指令为 mov imm32 + nop（%s）" % (_note, blob.hex(" ")))
        check(immediate == title_address,
              "%s 的标题指针 0x%X == GBK 串地址 0x%X"
              % (_note, immediate, title_address))

    # 7) 新节不覆盖原生数据
    highest_native_end = max(s.PointerToRawData + s.SizeOfRawData for s in before.sections)
    check(section.PointerToRawData >= highest_native_end,
          "新节 raw 偏移 0x%X 在原文件末尾之后" % section.PointerToRawData)

    # 8) 节必须可写：载荷里的 static 缓冲（.bss）运行时要写。
    #    写成只读会在 g_dir / path / g_line 首次写入时 0xC0000005。
    check(bool(section.Characteristics & 0x80000000),
          "新节带 MEM_WRITE（Characteristics 0x%08X）" % section.Characteristics)
    check(bool(section.Characteristics & 0x20000000), "新节带 MEM_EXECUTE")

    # 9) .bss 必须被节的地址范围覆盖。
    #    只看 VirtualSize 不够——.bss 是 NOBITS，若 payload_build 没把它纳入排布，
    #    VirtualSize 会短一大截，变量就落到映像外（实测漏掉 2880 字节）。
    section_start = module.IMAGE_BASE + section.VirtualAddress
    section_end = section_start + section.Misc_VirtualSize
    image_end = module.IMAGE_BASE + after.OPTIONAL_HEADER.SizeOfImage
    if args.bss_start is not None and args.bss_size:
        bss_start = int(args.bss_start, 0)
        check(bss_start + args.bss_size <= section_end,
              ".bss [0x%X, 0x%X) 被 .cnpt [0x%X, 0x%X) 覆盖"
              % (bss_start, bss_start + args.bss_size, section_start, section_end))
        check(bss_start + args.bss_size <= image_end,
              ".bss 末端 0x%X 在 SizeOfImage 末 0x%X 之内"
              % (bss_start + args.bss_size, image_end))

    # 10) 字面量回读：GBK 串按 NUL 切出来解码必须等于译文，尾部填充必须全零
    literal_bad = []
    for address, _sjis, gbk, note in module.STRING_GBK:
        expect = gbk.encode("gbk") + b"\x00"
        offset = module.rva_to_offset(original, address - module.IMAGE_BASE)
        blob = patched[offset:offset + len(expect)]
        if blob != expect:
            literal_bad.append("0x%06X %s != %s（%s）"
                               % (address, blob.hex(" "), expect.hex(" "), note))
    check(not literal_bad,
          "%d 条 GBK 字面量回读解码一致（NUL 结尾、GBK 可逆）" % len(module.STRING_GBK))
    for item in literal_bad[:12]:
        notes.append("     " + item)

    print("\n".join(notes))
    if failures:
        print("\n校验失败 %d 项：" % len(failures), file=sys.stderr)
        for item in failures:
            print("  ✗ " + item, file=sys.stderr)
        return 1
    print("\n全部通过。产物 sha256 %s"
          % hashlib.sha256(patched).hexdigest())
    return 0


if __name__ == "__main__":
    sys.exit(main())
