# -*- coding: utf-8 -*-
"""排序：按修改時間、大小、命中數、文件名排的是全部命中（不只是先覆核到的一頁）；反向；
沒有檢索詞時按文件名與檢索結果同一種次序；幾個詞挨得近的排前面。
python3 tests/test_sort.py"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import tj_core  # noqa: E402

FILL = "之乎者也"
YEAR = 365 * 86400
FILES = {
    # (內容, 修改時間〔年，從 1990 起〕)
    "a/老.txt": ("萬曆。" * 50, 1),
    "c/新.txt": ("萬曆" + FILL * 5000, 30),        # 最新、最大、命中最少，bm25 卻排在最後
    "d/多.txt": ("萬曆，" * 5000, 5),
    "d/少.txt": ("萬曆。" * 4000, 6),
    "e/第10章.txt": ("章回 十", 10),
    "e/第2章.txt": ("章回 二", 11),
    "e/第1章.txt": ("章回 一", 12),
    "f/遠.txt": (("史可法" + FILL * 80 + "揚州" + FILL * 80) * 3, 13),
    "f/近.txt": ("史可法督師揚州" + FILL * 480, 14),
}
for k in range(25):
    FILES["b/f%02d.txt" % k] = ("萬曆，" * 20 + "第%d" % k, 2 + k % 20)
_LIB = []


def lib():
    if not _LIB:
        d = tempfile.mkdtemp(prefix="tjtest-")
        root = os.path.join(d, "庫")
        for rel, (text, yr) in FILES.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            t = 631152000 + yr * YEAR
            os.utime(path, (t, t))
        L = tj_core.Library(os.path.join(d, "t.db"), os.path.join(HERE, "..", "app", "data", "variants.json"),
                            None, log=lambda *a: None)
        L.enqueue = lambda *a, **k: None
        L.set_setting("merge_dups", "0")
        L.add_root(root)
        L._scan(None)
        _LIB.extend([L, d, root])
    return _LIB[0]


def names(q, **kw):
    p = {"q": q, "mode": "full", "scope": "content"}
    p.update(kw)
    r = lib().search(p)
    return [it["name"] for it in r["items"]], r


def test_mtime_covers_all_matches():
    got, r = names("萬曆", sort="mtime", limit="3")
    assert got[0] == "新.txt", got
    got, _ = names("萬曆", sort="mtime", rev="1", limit="3")
    assert got[0] == "老.txt", got
    got, _ = names("萬曆", sort="mtime_asc", limit="3")        # 舊寫法
    assert got[0] == "老.txt", got


def test_size_covers_all_matches():
    got, _ = names("萬曆", sort="size", limit="2")
    assert got == ["新.txt", "多.txt"], got
    got, _ = names("萬曆", sort="size", rev="1", limit="2")
    assert "新.txt" not in got and "多.txt" not in got, got


def test_hits_exact_and_reverse():
    got, r = names("萬曆", sort="hits", limit="2")
    assert got == ["多.txt", "少.txt"], got
    a, b = r["items"]
    assert a["hits"] == 5000 and not a["capped"] and b["hits"] == 4000, (a["hits"], b["hits"])
    assert a.get("snippets") and "_later" not in a
    got, r = names("萬曆", sort="hits", rev="1", limit="1")
    assert got == ["新.txt"] and r["items"][0]["hits"] == 1 and r["items"][0].get("snippets"), got


def test_name_natural_order_same_in_browse_and_search():
    L = lib()
    d = os.path.join(os.path.realpath(_LIB[2]), "e")
    want = ["第1章.txt", "第2章.txt", "第10章.txt"]
    got, _ = names("章回", sort="name")
    assert got == want, got
    got, _ = names("章回", sort="name", rev="1")
    assert got == want[::-1], got
    r = L.search({"q": "", "dir": d, "sort": "name"})
    assert [it["name"] for it in r["items"]] == want, r["items"]
    r = L.search({"q": "", "dir": d, "sort": "name", "rev": "1", "limit": "2"})
    assert [it["name"] for it in r["items"]] == want[::-1][:2] and r["total"] == 3 and r["truncated"], r


def test_browse_reverse():
    L = lib()
    r = L.search({"q": "", "sort": "mtime", "rev": "1", "limit": "1"})
    assert r["items"][0]["name"] == "老.txt", r["items"]
    r = L.search({"q": "", "sort": "size", "limit": "1"})
    assert r["items"][0]["name"] == "新.txt", r["items"]


def test_near_first():
    got, _ = names("史可法 揚州")
    assert got == ["近.txt", "遠.txt"], got
    got, _ = names("揚州 史可法")
    assert got == ["近.txt", "遠.txt"], got


def test_min_window():
    mw = tj_core.min_window
    assert mw([[5]]) == 0
    assert mw([[0, 100], [90, 300]]) == 10
    assert mw([[0, 50, 400], [20, 410], [30, 405]]) == 10
    assert mw([[7], [7]]) == 0


if __name__ == "__main__":
    try:
        for k, v in sorted(globals().items()):
            if k.startswith("test_") and callable(v):
                v()
                print("PASS", k)
    finally:
        if _LIB:
            shutil.rmtree(_LIB[1], ignore_errors=True)
