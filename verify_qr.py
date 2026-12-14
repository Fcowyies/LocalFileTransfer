#!/usr/bin/env python3
"""校验 qrgen 生成的二维码能被标准解码器正确识别。"""
import numpy as np
import cv2
import qrgen

CASES = [
    "http://10.199.54.16:8000",
    "http://192.168.137.1:8000",
    "http://10.199.54.16:8000/",
    "http://172.20.10.5:8080",
    "A",
    "http://10.199.54.16:8000/?x=" + "a" * 40,
    "http://10.199.54.16:8000/" + "y" * 90,
]

det = cv2.QRCodeDetector()
fails = 0
for text in CASES:
    for level in ("L", "M", "Q", "H"):
        mod, ver, mask = qrgen.make_matrix(text, level)
        size = len(mod)
        scale, border = 10, 4
        dim = (size + border * 2) * scale
        img = np.full((dim, dim), 255, dtype=np.uint8)
        for y in range(size):
            for x in range(size):
                if mod[y][x]:
                    img[(y + border) * scale:(y + border + 1) * scale,
                        (x + border) * scale:(x + border + 1) * scale] = 0
        data, pts, _ = det.detectAndDecode(img)
        ok = data == text
        if not ok:
            fails += 1
            print(f"FAIL v{ver} {level} mask{mask} len={len(text)} -> {data!r}")
        else:
            print(f"OK   v{ver} {level} mask{mask} len={len(text):3d}")
print(f"\n{'全部通过' if fails == 0 else f'{fails} 个失败'}")
