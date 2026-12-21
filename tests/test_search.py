# -*- coding: utf-8 -*-
"""幾個詞的檢索：每個詞在文件名、所在文件夾名、全文任一處即可；排除詞；打錯字時自動模糊。
python3 tests/test_search.py"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import tj_core  # noqa: E402

FILES = {
    "2025年秋/签证事务/预约管理 · Customer Self-Service.txt": "美国国务院 签证 SHANGHAI 上海",
    "2025年秋/签证事务/打印/预约管理 · Customer Self-Service.txt": "美国国务院 签证 SHANGHAI 上海 打印本",
    "明史/卷一.txt": "萬曆十年，張居正卒。",
    "弘光/南渡錄.txt": "史可法督師揚州。",
    "雜/note.txt": "nothing here",
}
_LIB = []


def lib():
    if not _LIB:
        d = tempfile.mkdtemp(prefix="tjtest-")
        root = os.path.join(d, "庫")
        for rel, text in FILES.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        L = tj_core.Library(os.path.join(d, "t.db"), os.path.join(HERE, "..", "app", "data", "variants.json"),
                            None, log=lambda *a: None)
        L.enqueue = lambda *a, **k: None
        L.add_root(root)
        L._scan(None)
        _LIB.extend([L, d])
    return _LIB[0]


def names(q, **kw):
    p = {"q": q, "mode": "full", "scope": "all"}
    p.update(kw)
    r = lib().search(p)
    return [("[夾]" if it.get("folder") else "") + it["name"] for it in r["items"]], r


def test_folder_and_name():
    got, _ = names("签证事务 Customer", scope="name")
    assert got and all("Customer" in x for x in got), got
    got, _ = names("Customer 2025年秋")
    assert any("Customer" in x for x in got), got
    got, _ = names("簽證事務 customer self")         # 繁體、小寫、三個詞
    assert any("Customer" in x for x in got), got


def test_folders_only_by_folder_names():
    got, _ = names("2025年秋 签证事务")
    assert "[夾]签证事务" in got, got
    assert not any(x.endswith(".txt") for x in got), got   # 文件不因只有文件夾名命中而列出


def test_folder_and_content():
    got, _ = names("明史 萬曆")
    assert "卷一.txt" in got, got
    got, _ = names("明史 萬曆", scope="name")
    assert "卷一.txt" not in got, got


def test_name_and_content():
    got, r = names("南渡錄 史可法")
    assert got == ["南渡錄.txt"], got
    assert r["items"][0]["hits"] >= 1 and r["items"][0].get("snippets")
    got, _ = names("南渡錄 史可法", scope="name")
    assert got == [], got


def test_strict_first():
    got, _ = names("预约 customer")
    assert got and "Customer" in got[0], got


def test_negative_everywhere():
    _, r = names("預約 -打印")
    dirs = [it["dir"] for it in r["items"] if not it.get("folder")]
    assert dirs and not any(d.endswith("打印") for d in dirs), dirs
    got, _ = names("签证 -customer")                       # 全文有「签证」，文件名含排除詞
    assert not any("Customer" in x for x in got), got


def test_typo_falls_back_to_fuzzy():
    got, r = names("預約 costomer")
    assert r.get("fuzzy_fallback") and any("Customer" in x for x in got), (got, r.get("fuzzy"))
    got, r = names("签证事务 zzzzqqq")
    assert got == [] and not r.get("fuzzy_fallback"), got
    got, r = names("預約 costomer", no_fallback="1")
    assert got == [], got


def test_only_files_includes_content():
    L = lib()
    fid = [it["id"] for it in L.search({"q": "", "limit": "50"})["items"] if it["name"] == "南渡錄.txt"][0]
    got, r = names("史可法", scope="name", ids=str(fid))       # 範圍只有文件：「僅文件名」也查全文
    assert got == ["南渡錄.txt"] and r.get("scope_auto") == "all", got
    got, r = names("史可法", scope="name")                      # 沒有限定文件時照舊只比名稱
    assert got == [] and not r.get("scope_auto"), got
    d = os.path.dirname(L.search({"q": "", "ids": str(fid)})["items"][0]["dir"])
    got, r = names("史可法", scope="name", ids=str(fid), dirs='["%s"]' % d)   # 範圍裡有文件夾：照舊
    assert not r.get("scope_auto"), got


if __name__ == "__main__":
    try:
        for k, v in sorted(globals().items()):
            if k.startswith("test_") and callable(v):
                v()
                print("PASS", k)
    finally:
        if _LIB:
            shutil.rmtree(_LIB[1], ignore_errors=True)
