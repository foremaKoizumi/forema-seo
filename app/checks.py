"""Claude の出力の検査（週次・下書き・調査で共通）。"""
from __future__ import annotations

import re

NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
ALLOWED_KIN = ["酪酸産生菌", "乳酸菌", "ビフィズス菌", "酪酸菌", "腸球菌", "善玉菌", "悪玉菌", "日和見菌",
               "らせん菌", "大腸菌", "納豆菌", "酵母菌", "麹菌", "芽胞菌", "フェカリス菌",
               "真菌", "抗菌", "殺菌", "除菌", "滅菌", "無菌", "雑菌", "菌活", "細菌",
               "ウェルシュ菌", "ディフィシル菌", "ピロリ菌", "常在菌", "病原菌", "原因菌"]
# 効能をうたう表現（ペット用サプリ・食品の表示で避ける）。警告にとどめ、人が判断する
CLAIM_WORDS = ["治る", "治す", "治ります", "効く", "効きます", "効果がある", "予防できる", "予防します",
               "改善します", "改善できる", "完治", "根治", "副作用なし", "副作用がない"]


def numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in NUM_RE.findall(text)}


def unknown_numbers(text: str, known: set[str]) -> list[str]:
    """known（元データの数値）に無い数値。31以下の整数（日数・順位など）は許す。"""
    return [n for n in numbers(text) if n not in known and not (n.isdigit() and int(n) <= 31)]


def notation_problems(texts: list[str], quoted_ok: bool = True) -> list[str]:
    """「菌」単独の表記違反。引用（「」“”""``）と決まった言い方は除く。"""
    out = []
    for s in texts:
        s2 = re.sub(r"「[^」]*」|“[^”]*”|\"[^\"]*\"|`[^`]*`", "", s) if quoted_ok else s
        for a in sorted(ALLOWED_KIN, key=len, reverse=True):
            s2 = s2.replace(a, "")
        if "菌" in s2:
            i = s.find("菌")
            out.append(f"表記ルール違反（細菌は「細菌」と書く）: …{s[max(0, i - 8): i + 4]}…")
    return out


def claim_warnings(texts: list[str]) -> list[str]:
    hits = sorted({w for s in texts for w in CLAIM_WORDS if w in s})
    return [f"効能をうたう表現の可能性: {'、'.join(hits)}"] if hits else []
