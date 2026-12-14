#!/usr/bin/env python3
"""极简 QR 码生成器（纯标准库，无第三方依赖）。

只支持 Byte 模式、版本 1-6，足够编码局域网 URL。输出 SVG 字符串。
算法参照 ISO/IEC 18004，实现参照 Nayuki 的参考写法。
"""

# ---- GF(256) 有限域，本原多项式 0x11D ----
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _poly_mul(p, q):
    r = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        if a:
            for j, b in enumerate(q):
                r[i + j] ^= _mul(a, b)
    return r


def _gen_poly(nsym):
    g = [1]
    for i in range(nsym):
        g = _poly_mul(g, [1, _EXP[i]])
    return g


def _rs_ecc(data, nsym):
    gen = _gen_poly(nsym)
    res = list(data) + [0] * nsym
    for i in range(len(data)):
        coef = res[i]
        if coef:
            for j, g in enumerate(gen):
                res[i + j] ^= _mul(g, coef)
    return res[len(data):]


# 版本 -> 级别 -> (每块纠错码字数, [(块数, 每块数据码字数), ...])
EC_TABLE = {
    1: {"L": (7, [(1, 19)]), "M": (10, [(1, 16)]), "Q": (13, [(1, 13)]), "H": (17, [(1, 9)])},
    2: {"L": (10, [(1, 34)]), "M": (16, [(1, 28)]), "Q": (22, [(1, 22)]), "H": (28, [(1, 16)])},
    3: {"L": (15, [(1, 55)]), "M": (26, [(1, 44)]), "Q": (18, [(2, 17)]), "H": (22, [(2, 13)])},
    4: {"L": (20, [(1, 80)]), "M": (18, [(2, 32)]), "Q": (26, [(2, 24)]), "H": (16, [(4, 9)])},
    5: {"L": (26, [(1, 108)]), "M": (24, [(2, 43)]), "Q": (18, [(2, 15), (2, 16)]), "H": (22, [(2, 11), (2, 12)])},
    6: {"L": (18, [(2, 68)]), "M": (16, [(4, 27)]), "Q": (24, [(4, 19)]), "H": (28, [(4, 15)])},
}

ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34]}

EC_BITS = {"L": 1, "M": 0, "Q": 3, "H": 2}


def _format_bits(level, mask):
    """15 位格式信息：BCH(15,5) + 掩码 0x5412。"""
    data = (EC_BITS[level] << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _mask_bit(mask, x, y):
    if mask == 0:
        return (x + y) % 2 == 0
    if mask == 1:
        return y % 2 == 0
    if mask == 2:
        return x % 3 == 0
    if mask == 3:
        return (x + y) % 3 == 0
    if mask == 4:
        return (x // 3 + y // 2) % 2 == 0
    if mask == 5:
        return (x * y) % 2 + (x * y) % 3 == 0
    if mask == 6:
        return ((x * y) % 2 + (x * y) % 3) % 2 == 0
    return ((x + y) % 2 + (x * y) % 3) % 2 == 0


def _pick_version(nbytes, level):
    for v in range(1, 7):
        cap = sum(cnt * dcw for cnt, dcw in EC_TABLE[v][level][1])
        if nbytes <= cap - 2:
            return v
    raise ValueError(f"内容过长（{nbytes} 字节），最大支持版本 6")


def _codewords(data, version, level):
    ec_per_block, groups = EC_TABLE[version][level]
    cap = sum(cnt * dcw for cnt, dcw in groups)

    # 数据位流：模式 0100 + 8 位长度 + 内容
    bits = []

    def put(val, n):
        for i in range(n - 1, -1, -1):
            bits.append((val >> i) & 1)

    put(0b0100, 4)
    put(len(data), 8)
    for b in data:
        put(b, 8)

    total_bits = cap * 8
    bits.extend([0] * min(4, total_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)

    cws = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    k = 0
    while len(cws) < cap:
        cws.append(pad[k % 2])
        k += 1

    # 分块 + 纠错，然后交织
    blocks, idx = [], 0
    for cnt, dcw in groups:
        for _ in range(cnt):
            blocks.append(cws[idx:idx + dcw])
            idx += dcw
    eccs = [_rs_ecc(b, ec_per_block) for b in blocks]

    out = []
    maxlen = max(len(b) for b in blocks)
    for i in range(maxlen):
        for b in blocks:
            if i < len(b):
                out.append(b[i])
    for i in range(ec_per_block):
        for e in eccs:
            out.append(e[i])
    return out


def _build_matrix(version, level, data_codewords, mask):
    size = 17 + 4 * version
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]  # 是否功能区

    def setf(x, y, dark):
        if 0 <= x < size and 0 <= y < size:
            mod[y][x] = dark
            fn[y][x] = True

    # 定位图形 + 分隔符
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if not (0 <= x < size and 0 <= y < size):
                    continue
                d = max(abs(dx), abs(dy))
                setf(x, y, d != 2 and d != 4)

    # 定时图形
    for i in range(8, size - 8):
        if not fn[6][i]:
            setf(i, 6, i % 2 == 0)
        if not fn[i][6]:
            setf(6, i, i % 2 == 0)

    # 校正图形
    centers = ALIGN[version]
    for cy in centers:
        for cx in centers:
            if (cx == 6 and cy == 6) or (cx == 6 and cy == size - 7) or (cx == size - 7 and cy == 6):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    # 预留格式信息区（先占位，稍后写入）
    # 注意：第 6 行/列是定时图形，不属于格式信息区，必须跳过
    for i in range(9):
        if i != 6:
            setf(8, i, False)
            setf(i, 8, False)
    for i in range(8):
        setf(size - 1 - i, 8, False)
        setf(8, size - 1 - i, False)
    setf(8, size - 8, True)  # 固定黑点

    # 数据比特放置（右下角起 Z 字形）
    i = 0
    total = len(data_codewords) * 8
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        upward = ((right + 1) & 2) == 0
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = (size - 1 - vert) if upward else vert
                if not fn[y][x] and i < total:
                    bit = (data_codewords[i >> 3] >> (7 - (i & 7))) & 1
                    mod[y][x] = bit == 1
                    i += 1
        right -= 2

    # 应用掩码（仅数据区）
    for y in range(size):
        for x in range(size):
            if not fn[y][x] and _mask_bit(mask, x, y):
                mod[y][x] = not mod[y][x]

    # 写入格式信息（两份）
    fmt = _format_bits(level, mask)

    def bit(n):
        return (fmt >> n) & 1 == 1

    for k in range(6):
        setf(8, k, bit(k))
    setf(8, 7, bit(6))
    setf(8, 8, bit(7))
    setf(7, 8, bit(8))
    for k in range(9, 15):
        setf(14 - k, 8, bit(k))

    for k in range(8):
        setf(size - 1 - k, 8, bit(k))
    for k in range(8, 15):
        setf(8, size - 15 + k, bit(k))
    setf(8, size - 8, True)

    return mod, fn


def _penalty(mod):
    size = len(mod)
    score = 0

    # 规则 1：连续同色 5 个以上
    for lines in (mod, [list(col) for col in zip(*mod)]):
        for line in lines:
            run = 1
            for k in range(1, size):
                if line[k] == line[k - 1]:
                    run += 1
                    if run == 5:
                        score += 3
                    elif run > 5:
                        score += 1
                else:
                    run = 1

    # 规则 2：2x2 同色块
    for y in range(size - 1):
        for x in range(size - 1):
            if mod[y][x] == mod[y][x + 1] == mod[y + 1][x] == mod[y + 1][x + 1]:
                score += 3

    # 规则 3：类似定位图形的 1:1:3:1:1 序列
    p1 = [True, False, True, True, True, False, True, False, False, False, False]
    p2 = p1[::-1]
    for lines in (mod, [list(col) for col in zip(*mod)]):
        for line in lines:
            for k in range(size - 10):
                seg = line[k:k + 11]
                if seg == p1 or seg == p2:
                    score += 40

    # 规则 4：深浅比例偏离
    dark = sum(sum(row) for row in mod)
    pct = dark * 100 / (size * size)
    score += int(abs(pct - 50) / 5) * 10
    return score


def make_matrix(text, level="M"):
    data = text.encode("utf-8")
    version = _pick_version(len(data), level)
    cws = _codewords(data, version, level)

    best, best_score, best_mask = None, None, 0
    for mask in range(8):
        mod, _ = _build_matrix(version, level, cws, mask)
        s = _penalty(mod)
        if best_score is None or s < best_score:
            best, best_score, best_mask = mod, s, mask
    return best, version, best_mask


def to_svg(text, scale=8, border=4, level="M", dark="#111", light="#fff"):
    mod, version, mask = make_matrix(text, level)
    size = len(mod)
    dim = (size + border * 2) * scale
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{dim}" height="{dim}" '
        f'viewBox="0 0 {dim} {dim}" shape-rendering="crispEdges">',
        f'<rect width="{dim}" height="{dim}" fill="{light}"/>',
        f'<path fill="{dark}" d="',
    ]
    seg = []
    for y in range(size):
        x = 0
        while x < size:
            if mod[y][x]:
                run = 1
                while x + run < size and mod[y][x + run]:
                    run += 1
                seg.append(f"M{(x + border) * scale} {(y + border) * scale}h{run * scale}v{scale}h-{run * scale}z")
                x += run
            else:
                x += 1
    parts.append("".join(seg))
    parts.append(f'"/></svg>')
    return "".join(parts), version, mask


if __name__ == "__main__":
    # 结构自检：格式信息应与公开表格一致
    known = {
        ("L", 0): 0b111011111000100,
        ("M", 0): 0b101010000010010,
        ("Q", 0): 0b011010101011111,
        ("H", 0): 0b001011010001001,
    }
    for (lv, mk), expect in known.items():
        got = _format_bits(lv, mk)
        print(f"format {lv}/{mk}: {got:015b} expect {expect:015b} {'OK' if got == expect else 'FAIL'}")

    svg, ver, mask = to_svg("http://10.199.54.16:8000", scale=8)
    print(f"version={ver} mask={mask} svg_len={len(svg)}")
    m, v, mk = make_matrix("http://10.199.54.16:8000")
    print(f"matrix {len(m)}x{len(m)}, 暗模块 {sum(sum(r) for r in m)}")
