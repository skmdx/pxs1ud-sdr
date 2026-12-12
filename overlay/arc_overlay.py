# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Two-pass assembler for the ARCompact forms used by the receiver overlay."""
import ast
from collections import defaultdict
from functools import cache
import operator
import re
import struct


OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: operator.floordiv, ast.Eq: operator.eq, ast.LtE: operator.le,
       ast.GtE: operator.ge}


@cache
def expression(text):
    return ast.parse(text.strip(), mode="eval").body


def value(node, names):
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.Name):
        return names[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -value(node.operand, names)
    if isinstance(node, ast.BinOp):
        return OPS[type(node.op)](value(node.left, names), value(node.right, names))
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        return OPS[type(node.ops[0])](value(node.left, names), value(node.comparators[0], names))
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return all(value(term, names) for term in node.values)
    raise ValueError("unsupported overlay expression")


def expand(source, profiles):
    macros = {}
    def walk(lines):
        lines = iter(lines)
        for line in lines:
            op, _, args = line.partition(" ")
            if op == ".include" and args == '"profiles.inc"':
                yield from walk(profiles.splitlines())
            elif op in (".macro", ".irp", ".if"):
                end = {".macro": ".endm", ".irp": ".endr", ".if": ".endif"}[op]
                body = []
                for member in lines:
                    if member == end:
                        break
                    body.append(member)
                else:
                    raise ValueError(f"missing {end}")
                if op == ".macro":
                    name, params = args.split()
                    macros[name] = params.split(","), body
                elif op == ".if":
                    if int(args):
                        yield from walk(body)
                else:
                    name, *items = args.split(",")
                    for item in items:
                        yield from walk(substitute(body, {name: item}))
            elif op in macros:
                params, body = macros[op]
                yield from walk(substitute(body, dict(zip(params, args.split(","), strict=True))))
            else:
                yield line
    def substitute(body, args):
        return (re.sub(r"\\(\w+)", lambda m: args[m[1]].strip(), row) for row in body)
    clean = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return walk(line.strip() for line in clean.splitlines() if line.strip())


REG = {f"r{i}": i for i in range(32)}
REG.update(sp=28, blink=31, lp_count=60)
ALU = dict(add=0, adc=1, sub=2, **{"and": 4, "or": 5}, bic=6, xor=7,
           max=8, min=9, mov=10, tst=11, cmp=12, rsub=14, bclr=16, add1=20, add2=21,
           asl=0x800, lsr=0x801, ror=0x803, asls=0x80a)
COND = dict(eq=1, z=1, nz=2, ne=2, mi=4, lo=5, hs=6, hi=13)


def word(n):
    """ARCompact instructions and long immediates put the high halfword first."""
    return struct.pack("<HH", (n >> 16) & 65535, n & 65535)


def breg(r):
    return (r & 7) << 24 | (r & 56) << 9


def signed12(n):
    return (n & 63) << 6 | ((n >> 6) & 63)


def short(r):
    if r not in (0, 1, 2, 3, 12, 13, 14, 15):
        raise ValueError(f"invalid short register {r}")
    return r & 7


def instruction(line, pc, names, absolute, layout):
    mnemonic, _, operands = line.partition(" ")
    op, *mods = mnemonic.split(".")
    args = [a.strip() for a in re.split(r",\s*(?![^\[]*\])", operands)]
    def imm(s):
        return value(expression(s), names)
    def small(s):
        # GNU as chooses long immediates for forward references, even when
        # the final value would fit a six-bit or twelve-bit instruction field.
        try:
            return value(expression(s), absolute)
        except KeyError:
            return None
    def long(s):
        return word(0 if layout else imm(s))
    def delta(s, bits, align=2):
        d = 0 if layout else imm(s) - (pc & ~3)
        if not -(1 << (bits-1)) <= d < 1 << (bits-1) or d % align:
            raise ValueError(f"branch displacement {d} at {pc:#x}")
        return d
    if op == "lr" and args[1] == "[status32]":
        return word(0x206a0280 | breg(REG[args[0]]))
    if op == "flag":
        return word(0x20290000 | REG[args[0]] << 6)
    if op == "jl":
        return word(0x20220f80) + long(args[0])
    if op in ("b", "bl") or op.startswith("b") and op[1:] in COND:
        unconditional = op in ("b", "bl")
        d = delta(args[0], 25 if unconditional else 21, 4 if op == "bl" else 2)
        base = (0x08020000 if op == "bl" else 0x10000) if unconditional else COND[op[1:]]
        return word(base | ((d & (0x7fc if op == "bl" else 0x7fe)) << 16)
                    | ((d >> 11) & 1023) << 6 | (((d >> 21) & 15) if unconditional else 0))
    if op in ("breq", "brne", "brlo"):
        a, b, target = args
        d = delta(target, 9)
        flags = {"breq": 0, "brne": 1, "brlo": 4}[op]
        extra = b""
        if b in REG:
            c = REG[b]
        elif small(b) in range(64):
            c, flags = imm(b), flags | 16
        else:
            c, extra = 62, long(b)
        return word(0x08010000 | breg(REG[a]) | c << 6 | flags |
                    (d & 254) << 16 | (d & 256) << 7) + extra
    if op == "lp":
        return word(0x20a80000 | signed12(delta(args[0], 13) // 2))
    if op in ("push", "pop"):
        line = f"st.aw {args[0]},[sp,-4]" if op == "push" else f"ld.ab {args[0]},[sp,4]"
        return instruction(line, pc, names, absolute, layout)
    if op in ("push_s", "pop_s", "j_s", "nop_s", "mov_s", "ld_s", "st_s"):
        extra = b""
        if op in ("push_s", "pop_s"):
            n = (0xc0e1 if op == "push_s" else 0xc0c1)
            n |= 16 if args[0] == "blink" else short(REG[args[0]]) << 8
        elif op == "j_s" and args == ["[blink]"]:
            n = 0x7ee0
        elif op == "nop_s":
            n = 0x78e0
        elif op == "mov_s":
            a, b = args
            if small(b) in range(256):
                n = 0xd800 | imm(b)
            else:
                n, extra = 0x70cf, long(b)
            n |= short(REG[a]) << 8
        elif op in ("ld_s", "st_s"):
            base, _, off = args[1][1:-1].partition(",")
            n = ((0x8000 if op == "ld_s" else 0xa000) | short(REG[base]) << 8 |
                 short(REG[args[0]]) << 5 | imm(off or "0") // 4)
        else:
            raise ValueError(line)
        return struct.pack("<H", n) + extra
    if op in ("ld", "ldw", "ldb", "st", "stw"):
        dest, address = args
        base, _, off = address[1:-1].partition(",")
        b = REG.get(base, 62)
        tail = long(base) if b == 62 else b""
        if off in REG:
            flags = (int("ab" in mods) << 23 | int("di" in mods) << 15 |
                     int(op == "ldb") << 17)
            return word(0x20300000 | flags | breg(b) | REG[off] << 6 | REG[dest])
        offset = imm(off or "0")
        if not -256 <= offset <= 255:
            raise ValueError(line)
        fields = breg(b) | (offset & 255) << 16 | (offset & 256) << 7
        if op.startswith("ld"):
            flags = int("di" in mods) << 11 | int("ab" in mods) << 10
            flags |= int(op == "ldw") << 8 | int(op == "ldb") << 7 | int("x" in mods) << 6
            return word(0x10000000 | fields | flags | REG[dest]) + tail
        flags = int("di" in mods) << 5 | int("ab" in mods) << 4 | int("aw" in mods) << 3
        return word(0x18000000 | fields | flags | int(op == "stw") << 2 | REG[dest] << 6) + tail
    opcode = ALU[op]
    a, b = (0, REG[args[0]]) if len(args) == 2 else (REG[args[0]], REG[args[1]])
    operand = args[-1]
    flags = int("f" in mods or op in ("tst", "cmp")) << 15
    condition = next((COND[m] for m in mods if m in COND), 0)
    number = small(operand) if operand not in REG else None
    tail = b""
    if condition:
        fields = 0xc00000 | condition
        if number in range(64):
            fields |= 32 | imm(operand) << 6
        elif operand in REG:
            fields |= REG[operand] << 6
        else:
            fields |= 62 << 6
            tail = long(operand)
    elif operand in REG:
        fields = REG[operand] << 6 | a
    elif number in range(64):
        fields = 0x400000 | imm(operand) << 6 | a
    elif number in range(-2048, 2048) and (a == b or len(args) == 2):
        fields = 0x800000 | signed12(imm(operand))
    else:
        fields, tail = 62 << 6 | a, long(operand)
    return word(0x20000000 | opcode << 16 | breg(b) | flags | fields) + tail


def assemble_overlay(source, linker, profiles):
    """Return load bytes and run-address symbols without intermediate object files."""
    linker = re.sub(r"/\*.*?\*/", "", linker, flags=re.S)
    sections = {}
    assignments = {}
    checks = []
    statements = re.findall(r'[ \t]*ASSERT\(.*?"\)|[^\n]+', linker, re.S)
    for text in statements:
        text = text.strip()
        if not text or text in ("SECTIONS {", "}"):
            continue
        if m := re.fullmatch(r'(\.\w+)\s+(\w+)\s*:\s*AT\((\d+)\)\s*\{\s*\*\(\1\)\s*\}', text):
            sections[m[1]] = (int(m[2], 0), int(m[3]))
        elif m := re.fullmatch(r'(\w+)\s*=\s*(.+);', text):
            assignments[m[1]] = m[2]
        elif m := re.fullmatch(r'ASSERT\((.+),\s*"([^"]+)"\)', text, re.S):
            checks.append((m[1], m[2]))
        else:
            raise ValueError(f"unsupported linker statement: {text}")
    names = {}
    sizes = defaultdict(int)
    absolute = {}
    rows = []
    section = ""
    for line in expand(source, profiles):
        op, _, args = line.partition(" ")
        if op == ".section":
            section = args.split(",")[0]
            continue
        if op in (".global", ".cpu"):
            continue
        if op == ".equ":
            name, expr = args.split(",", 1)
            absolute[name] = names[name] = value(expression(expr), names)
            continue
        start, load = sections[section]
        pc = start + sizes[section]
        if line.endswith(":"):
            names[line[:-1]] = pc
            continue
        if op == ".balign":
            n = -pc % int(args)
            data = bytes(n % 2) + struct.pack("<H", 0x78e0) * (n // 2)
        elif op in (".byte", ".long"):
            width = 1 if op == ".byte" else 4
            data = b"".join(value(expression(x), names).to_bytes(width, "little") for x in args.split(","))
        else:
            data = instruction(line, pc, names, absolute, True)
        rows.append((load + sizes[section], pc, line, data, len(absolute)))
        sizes[section] += len(data)
    for name, expr in assignments.items():
        names[name] = value(expression(expr), names)
    end = max(start + sizes[s] for s, (start, _) in sections.items())
    for expr, message in checks:
        expr = re.sub(r'SIZEOF\((\.\w+)\)', lambda m: str(sizes[m[1]]), expr)
        expr = re.sub(r'(?<!\w)\.(?!\w)', str(end), expr)
        if not value(expression(" ".join(expr.replace("&&", " and ").split())), names):
            raise ValueError(message)
    image = bytearray()
    constants = list(absolute.items())
    scopes = {}
    for offset, pc, line, data, scope in rows:
        if offset != len(image):
            raise ValueError(f"overlapping or discontinuous load sections at {offset}")
        if not line.startswith("."):
            if scope not in scopes:
                scopes[scope] = dict(constants[:scope])
            encoded = instruction(line, pc, names, scopes[scope], False)
            if len(encoded) != len(data):
                raise ValueError(f"instruction width changed at {pc:#x}")
            data = encoded
        image.extend(data)
    return bytes(image), names


def main():
    import argparse
    from pathlib import Path
    from pxs1ud_sdr.firmware import assembler_profiles

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assembly", type=Path)
    parser.add_argument("linker", type=Path)
    parser.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args()
    overlay, _ = assemble_overlay(args.assembly.read_text(), args.linker.read_text(), assembler_profiles())
    args.output.write_bytes(overlay)


if __name__ == "__main__":
    main()
