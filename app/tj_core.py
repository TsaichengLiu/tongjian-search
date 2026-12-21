# -*- coding: utf-8 -*-
"""資料庫、索引線程與檢索。"""
import bisect
import fnmatch
import hashlib
import heapq
import json
import os
import queue
import re
import shutil
import sqlite3
import stat as statmod
import subprocess
import threading
import time
import traceback
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib
import mimetypes
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor

from tj_extract import CODE_EXTS, EXTRACTOR_VERSION, INDEXABLE, REEXTRACT, Extractor, kind_of
import tj_doc
import tj_docx
from tj_fuzzy import FuzzyTerm, pieces as fz_pieces
from tj_norm import CJK_RE_CLASS, Normalizer, is_cjk
from tj_sort import Collator, system_collation

SCHEMA = """
CREATE TABLE IF NOT EXISTS roots(id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL,
  added REAL, last_scan REAL, missing INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY, root_id INTEGER, path TEXT UNIQUE NOT NULL, dir TEXT, name TEXT,
  ext TEXT, kind TEXT, size INTEGER, mtime REAL, status INTEGER DEFAULT 0, err TEXT,
  chars INTEGER DEFAULT 0, pages INTEGER DEFAULT 0, xver INTEGER DEFAULT 0, indexed REAL,
  starred INTEGER DEFAULT 0, note TEXT DEFAULT '', added REAL);
CREATE INDEX IF NOT EXISTS files_root ON files(root_id);
CREATE INDEX IF NOT EXISTS files_dir ON files(dir);
CREATE INDEX IF NOT EXISTS files_kind ON files(kind);
CREATE INDEX IF NOT EXISTS files_mtime ON files(mtime);
CREATE TABLE IF NOT EXISTS content(id INTEGER PRIMARY KEY, z BLOB);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(body, content='', contentless_delete=1,
  tokenize='unicode61 remove_diacritics 0');
CREATE TABLE IF NOT EXISTS tags(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, color TEXT);
CREATE TABLE IF NOT EXISTS file_tags(file_id INTEGER, tag_id INTEGER, PRIMARY KEY(file_id, tag_id));
CREATE INDEX IF NOT EXISTS file_tags_tag ON file_tags(tag_id);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS searches(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT, q TEXT,
  params TEXT, ts REAL, uses INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS searches_kind ON searches(kind, ts);
"""

DEFAULT_EXCLUDES = ["node_modules", "__pycache__", "venv", "site-packages", "Pods", "DerivedData",
                    "*.app", "*.photoslibrary", "*.fcpbundle", "*.musiclibrary", "*.tvlibrary",
                    "*.imovielibrary", "$RECYCLE.BIN", "System Volume Information", "*.lrdata",
                    "*.lrcat-data"]
DEFAULT_SETTINGS = {
    "custom_variants": "",
    "excludes": "\n".join(DEFAULT_EXCLUDES),
    "cross_punct": "0",
    "rescan_minutes": "10",
    "watch": "1",
    "skip_projects": "1",
    "code_fulltext": "0",
    "mode": "full",
    "scope": "name",
    "fuzzy": "0",
    "fuzzy_sim": "0.7",
    "find_fuzzy": "0",
    "find_sim": "0.7",
    "history_on": "1",
    "regex": "0",
    "merge_dups": "1",
}
# 含這些文件的文件夾視為代碼項目，整個跳過
PROJECT_MARKERS = {"package.json", "pyproject.toml", "setup.py", "requirements.txt", "Cargo.toml",
                   "go.mod", "pom.xml", "build.gradle", "Gemfile", "composer.json", "Package.swift",
                   "CMakeLists.txt"}
PROJECT_DIR_SUFFIXES = (".xcodeproj", ".xcworkspace")
# FSEvents 標誌位
FS_MUST_SCAN = 0x1 | 0x2 | 0x4
FS_ROOT_CHANGED = 0x20
FS_CREATED, FS_REMOVED, FS_RENAMED = 0x100, 0x200, 0x800
MAINT_INTERVAL = 24 * 3600                 # 空閒時每天整理一次數據庫與緩存
THUMB_CACHE_MAX = 300 * 1024 * 1024        # 縮略圖緩存上限
WS_DELETE = dict.fromkeys(map(ord, " \t\r\n\f\v\u3000"), None)
ASTRAL_RE = re.compile("[\U00010000-\U0010FFFF]")
# 「幾乎無文字層」的 PDF：至少 20 頁、平均每頁不到 20 個字符（多為掃描件，只有封面、版權頁等有幾個字）
NEAR_EMPTY_SQL = "(f.status=2 OR (f.status=1 AND f.pages>=20 AND f.chars < f.pages*20))"
TAG_COLORS = ["#c2412d", "#d98a1c", "#3f8f4f", "#2f7fb3", "#7a55b5", "#b04a85", "#6b6b6b"]


class UserError(Exception):
    pass


# ======================================================================= 查詢解析
def parse_query(q):
    """空格=且，-詞或 !詞=排除，"…"=短語，| 或 OR=或。返回 [{'neg':bool,'alts':[str]}]；
    引號裡的詞另記在 'lit'，其中的 * ? 按字面匹配，不當通配符。"""
    toks = re.findall(r'-?"[^"]*"?|\S+', q)
    groups, pend_or = [], False
    for tok in toks:
        if tok in ("|", "OR", "或"):
            pend_or = True
            continue
        neg = tok[:1] in ("-", "!") and len(tok) > 1
        if neg:
            tok = tok[1:]
        lit = tok.startswith('"')
        if lit:
            alts = [tok.strip('"')]
        else:
            alts = [a for a in tok.split("|")]
        alts = [a for a in alts if a.strip()]
        if not alts:
            continue
        if pend_or and groups and not neg and not groups[-1]["neg"]:
            g = groups[-1]
            g["alts"] += alts
        else:
            g = {"neg": neg, "alts": alts}
            groups.append(g)
        if lit:
            g.setdefault("lit", []).extend(alts)
        pend_or = False
    return groups


def is_wild(g, a):
    """Everything 式通配符：* 任意幾個字（不跨句），? 一個字。引號裡的不算。"""
    return ("*" in a or "?" in a) and a not in g.get("lit", ())


# ---------------------------------------------------------------- 高級檢索：Everything 式的篩選詞
# 寫在檢索式裡，與檢索詞並用（都要滿足）；只寫篩選、不寫詞，就按條件列出文件。
#   ext:pdf;docx   -ext:json      size:>10mb  size:<500kb  size:1mb..20mb
#   dm:2024  dm:2024-03  dm:2024-03-01..2024-06-30  dm:>2023  dm:today|yesterday|thisweek|lastweek|thismonth|
#      lastmonth|thisyear|lastyear  dm:30d（最近 30 天）
#   path:明史（完整路徑裡含這幾個字，簡繁異體互通）   -path:Codex
QF_RE = re.compile(r'(?:(?<=\s)|^)([-!]?)(ext|size|dm|path):("[^"]*"|\S+)', re.I)
_UNITS = {"": 1, "b": 1, "k": 1024, "kb": 1024, "m": 1024 ** 2, "mb": 1024 ** 2, "g": 1024 ** 3, "gb": 1024 ** 3}


def _size_val(s):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmg]?b?)\s*", s, re.I)
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()]) if m else None


def _size_range(v):
    """返回 [下限, 上限)（字節）；寫錯時 None。單寫一個大小 = 至少這麼大"""
    if ".." in v:
        a, b = v.split("..", 1)
        lo, hi = _size_val(a) if a else 0, _size_val(b) if b else None
        return None if (a and lo is None) or (b and hi is None) else (lo, hi + 1 if hi is not None else None)
    m = re.fullmatch(r"(>=|<=|>|<|=)?(.+)", v)
    op, x = m.group(1) or ">=", _size_val(m.group(2))
    if x is None:
        return None
    return {">": (x + 1, None), ">=": (x, None), "<": (0, x), "<=": (0, x + 1), "=": (x, x + 1)}[op]


_DM_ZH = {"today": "今天", "yesterday": "昨天", "thisweek": "本週", "lastweek": "上週", "thismonth": "本月",
          "lastmonth": "上月", "thisyear": "今年", "lastyear": "去年"}
_DM_ALIAS = dict([(v, k) for k, v in _DM_ZH.items()] + [("本周", "thisweek"), ("上周", "lastweek")])


def _period(s, now=None):
    """一個時間段 → [起, 止)（本地時間的時間戳）；不認得時 None。"""
    import datetime as dt
    s = s.strip().lower()
    s = _DM_ALIAS.get(s, s)
    today = dt.date.fromtimestamp(now or time.time())
    ts = lambda d: time.mktime(d.timetuple())
    mon = today - dt.timedelta(days=today.weekday())
    first = today.replace(day=1)
    prev_m = (first - dt.timedelta(days=1)).replace(day=1)
    next_m = (first + dt.timedelta(days=32)).replace(day=1)
    kw = {"today": (today, today + dt.timedelta(1)), "yesterday": (today - dt.timedelta(1), today),
          "thisweek": (mon, mon + dt.timedelta(7)), "lastweek": (mon - dt.timedelta(7), mon),
          "thismonth": (first, next_m), "lastmonth": (prev_m, first),
          "thisyear": (dt.date(today.year, 1, 1), dt.date(today.year + 1, 1, 1)),
          "lastyear": (dt.date(today.year - 1, 1, 1), dt.date(today.year, 1, 1))}
    if s in kw:
        a, b = kw[s]
        return ts(a), ts(b)
    m = re.fullmatch(r"(\d+)d", s)
    if m:
        return ts(today - dt.timedelta(int(m.group(1)) - 1)), ts(today + dt.timedelta(1))
    m = re.fullmatch(r"(\d{4})(?:[-/.](\d{1,2})(?:[-/.](\d{1,2}))?)?", s)
    if not m:
        return None
    try:
        y, mo, d = int(m.group(1)), m.group(2), m.group(3)
        if d:
            a = dt.date(y, int(mo), int(d))
            return ts(a), ts(a + dt.timedelta(1))
        if mo:
            a = dt.date(y, int(mo), 1)
            return ts(a), ts((a + dt.timedelta(32)).replace(day=1))
        return ts(dt.date(y, 1, 1)), ts(dt.date(y + 1, 1, 1))
    except ValueError:
        return None


def _date_range(v):
    if ".." in v:
        a, b = v.split("..", 1)
        pa, pb = _period(a) if a else (0, None), _period(b) if b else (None, None)
        return None if pa is None or pb is None else (pa[0], pb[1])
    m = re.fullmatch(r"(>=|<=|>|<)?(.+)", v)
    op, per = m.group(1), _period(m.group(2))
    if per is None:
        return None
    return {None: per, ">": (per[1], None), ">=": (per[0], None), "<": (0, per[0]), "<=": (0, per[1])}[op]


def split_filters(q):
    """從檢索式裡取出篩選詞 → (其餘的檢索式, 篩選參數, 寫錯的篩選詞列表)。篩選參數的 _desc 是給人看的說明。"""
    f, bad, desc = {}, [], []

    def take(m):
        neg, key, val = m.group(1) in ("-", "!"), m.group(2).lower(), m.group(3).strip('"')
        if not val:
            bad.append(m.group(0).strip())
            return " "
        if key == "ext":
            xs = [x.strip().lstrip(".").lower() for x in re.split(r"[;,|]", val) if x.strip()]
            f.setdefault("q_noexts" if neg else "q_exts", []).extend("" if x == "-" else x for x in xs)
            desc.append(("不含 " if neg else "類型 ") + "、".join(x if x != "-" else "無擴展名" for x in xs))
        elif key == "path":
            f.setdefault("path_out" if neg else "path_in", []).append(val)
            desc.append("路徑%s「%s」" % ("不含" if neg else "含", val))
        else:
            r = _size_range(val) if key == "size" else _date_range(val)
            if r is None:
                bad.append(m.group(0).strip())
            else:
                v = re.sub(r"[^<>=.]+", lambda x: _DM_ZH.get(x.group(0).lower(), x.group(0)), val) if key == "dm" else val
                desc.append(("大小 " if key == "size" else "修改於 ") + v.replace("..", " – ")
                            .replace(">=", "≥ ").replace("<=", "≤ ").replace(">", "> ").replace("<", "< "))
                k0, k1 = ("size_min", "size_max") if key == "size" else ("mt_min", "mt_max")
                if r[0]:
                    f[k0] = max(f.get(k0, 0), r[0])
                if r[1] is not None:
                    f[k1] = min(f.get(k1, r[1]), r[1])
        return " "
    rest = QF_RE.sub(take, q)
    if desc:
        f["_desc"] = desc
    rest = re.sub(r"(?:(?<=\s)|^)[-!]?(?:ext|size|dm|path):(?=\s|$)", " ", rest, flags=re.I)   # 還沒寫完的篩選詞
    return re.sub(r"\s+", " ", rest).strip(), f, bad


_RE_ERR_ZH = [("unterminated character set", "方括號 [ 沒有閉合"), ("missing ), unterminated subpattern", "圓括號 ( 沒有閉合"),
              ("unbalanced parenthesis", "多了一個 )"), ("nothing to repeat", "重複符號（* + ? {}）前面沒有可重複的字"),
              ("multiple repeat", "重複符號連用了"), ("bad escape", "反斜杠 \\ 後面的寫法不認得"),
              ("bad character range", "方括號裡的範圍寫反了"), ("unexpected end of pattern", "檢索式沒寫完"),
              ("unknown extension", "(? 後面的寫法不認得"), ("look-behind requires fixed-width pattern", "後顧斷言要定長")]


def _regex_error_zh(e):
    msg = str(getattr(e, "msg", "") or e)
    zh = next((z for en, z in _RE_ERR_ZH if msg.startswith(en)), msg)
    pos = getattr(e, "pos", None)
    return zh + ("（第 %d 個字附近）" % (pos + 1) if pos is not None else "")


class _AllChars(object):
    """正則的命中一律按普通命中高亮（不標異體）"""
    def __contains__(self, x):
        return True


try:                                              # 正則的語法樹：取出必須出現的漢字，用全文索引預篩
    from re import _parser as _sre_parse
except ImportError:                               # Python 3.10 及以前
    import sre_parse as _sre_parse


def regex_required_runs(pattern):
    """正則裡一定要出現的連續字面字符（如「萬曆.{0,4}年」→ 萬曆、年）；解析不了時 None。"""
    P = _sre_parse

    def runs(seq):
        out, cur = [], []

        def flush():
            if cur:
                out.append("".join(cur))
                del cur[:]
        for op, av in seq:
            if op == P.LITERAL:
                cur.append(chr(av))
            elif op == P.SUBPATTERN:
                flush()
                out.extend(runs(av[-1]))
            elif op in (P.MAX_REPEAT, P.MIN_REPEAT):
                flush()
                if av[0] >= 1:
                    out.extend(runs(av[2]))
            else:
                flush()
        flush()
        return out
    try:
        return runs(P.parse(pattern))
    except Exception:  # noqa
        return None


def regex_nested_repeat(pattern):
    """重複套重複（如 (a+)+、(.*,){10}）：Python 的正則沒有超時，遇上不匹配的長文本會回溯到天荒地老，預先擋掉。
    外層可重複不止一次、而裡面有無上限的重複時，返回 True（寧可多擋，改成 {1,20} 這樣有上限的即可）。"""
    P = _sre_parse
    BIG = 2

    def unbounded(seq):
        for op, av in seq:
            if op in (P.MAX_REPEAT, P.MIN_REPEAT):
                if av[1] == P.MAXREPEAT or unbounded(av[2]):
                    return True
            elif op == P.SUBPATTERN:
                if unbounded(av[-1]):
                    return True
            elif op == P.BRANCH:
                if any(unbounded(b) for b in av[1]):
                    return True
        return False

    def bad(seq):
        for op, av in seq:
            if op in (P.MAX_REPEAT, P.MIN_REPEAT):
                if (av[1] == P.MAXREPEAT or av[1] >= BIG) and unbounded(av[2]):
                    return True
                if bad(av[2]):
                    return True
            elif op == P.SUBPATTERN:
                if bad(av[-1]):
                    return True
            elif op == P.BRANCH:
                if any(bad(b) for b in av[1]):
                    return True
            elif op in (P.ASSERT, P.ASSERT_NOT):
                if bad(av[1]):
                    return True
        return False
    try:
        return bad(P.parse(pattern))
    except Exception:  # noqa
        return False


def align_boxes(seg, s, b):
    """輔助工具給的逐字位置（按 UTF-16 單位，對應 PDFKit 的頁面文字 s）→ 全文本頁 seg 逐字（按碼位）。
    抽取時只做過「頁內 \\f→\\n、去掉 \\x00」，這裡照做一遍；萬一對不上，用最長公共片段對齊，對不上的字不標。"""
    chars, boxes, u = [], [], 0
    for c in s:
        box = b[u] if u < len(b) else 0
        u += 2 if ord(c) > 0xFFFF else 1
        if c == "\x00":
            continue
        chars.append("\n" if c == "\f" else c)
        boxes.append(box)
    text = "".join(chars)
    if text == seg:
        return boxes
    import difflib
    out = [0] * len(seg)
    sm = difflib.SequenceMatcher(None, seg, text, autojunk=False)
    for a, j, size in sm.get_matching_blocks():
        out[a:a + size] = boxes[j:j + size]
    return out


def fuzzy_param(p):
    """請求參數 → 模糊檢索的相似度下限；未開啟時返回 None。"""
    if p.get("fuzzy") not in ("1", 1, True, "true"):
        return None
    try:
        v = float(p.get("sim") or 0.7)
    except ValueError:
        v = 0.7
    return max(0.4, min(0.95, v))


def u16_mapper(text):
    """Python 按碼位計的下標 → 瀏覽器（UTF-16）下標；文本沒有擴展區字時返回 None。"""
    ast = [m.start() for m in ASTRAL_RE.finditer(text)]
    if not ast:
        return None
    return lambda i: i + bisect.bisect_left(ast, i)


class Query(object):
    """編譯好的檢索式：正向組（每組若干匹配器：正則或模糊詞）、排除組、高亮用的字集。"""
    __slots__ = ("groups", "level", "fz", "pos", "neg", "fuzzy", "qset", "qlev", "lmap", "pgroups")


class LRU(object):
    def __init__(self, budget):
        self.d, self.size, self.budget, self.lock = OrderedDict(), 0, budget, threading.Lock()

    def get(self, k):
        with self.lock:
            v = self.d.get(k)
            if v is not None:
                self.d.move_to_end(k)
            return v

    def put(self, k, v, cost):
        with self.lock:
            if k in self.d:
                self.size -= self.d.pop(k)[1]
            self.d[k] = (v, cost)
            self.size += cost
            while self.size > self.budget and len(self.d) > 1:
                _, (_, c) = self.d.popitem(last=False)
                self.size -= c

    def drop(self, k):
        with self.lock:
            if k in self.d:
                self.size -= self.d.pop(k)[1]

    def clear(self):
        with self.lock:
            self.d.clear()
            self.size = 0


def _now():
    return time.time()


# macOS 的內存分配器會留著已釋放的大塊內存備用；空閒時請它歸還給系統
try:
    import ctypes
    _relief = ctypes.CDLL("/usr/lib/libSystem.B.dylib").malloc_zone_pressure_relief
    _relief.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    _relief.restype = ctypes.c_size_t
except Exception:  # noqa
    _relief = None


def release_memory():
    return _relief(None, 0) if _relief else 0


def _under(p, d):
    return p == d or p.startswith(d + "/")


class NameIndex(object):
    """常駐內存的文件名／文件夾名表：歸一化後拼成一個長字符串，用 str.find 定位候選，再用正則覆核。"""

    def __init__(self, lib):
        self.lib = lib
        self.lock = threading.Lock()
        self.version = 1
        self.built = 0
        self.f_blob, self.f_starts, self.f_ids = "\n", [], []
        self.f_dirs, self.f_dirset = [], frozenset()      # 與 f_ids 對應的所在文件夾（字符串共用）
        self.d_blob, self.d_starts, self.d_paths = "\n", [], []
        self.z_fblob, self.z_fstarts, self.z_dblob, self.z_dstarts = "\n", [], "\n", []
        self.z_built = 0
        self.keytab = {}

    def mark(self):
        self.version += 1

    @staticmethod
    def _join(parts):
        starts, pos = [], 0
        for s in parts:
            starts.append(pos)
            pos += len(s) + 1
        return "\n".join(parts) + "\n", starts

    def ensure(self):
        if self.built == self.version:
            return
        with self.lock:
            v = self.version
            if self.built == v:
                return
            tab = dict(self.lib.norm.tables["full"])
            tab.update(WS_DELETE)
            c = self.lib.open_db()
            ids, parts, fdirs, dirs = [], [], [], {}
            for fid, name, d in c.execute("SELECT id, name, dir FROM files"):
                ids.append(fid)
                parts.append(name.translate(tab))
                fdirs.append(dirs.setdefault(d, d))
            rootset = set(r[0] for r in c.execute("SELECT path FROM roots"))
            c.close()
            alld = set()
            for d in dirs:
                p = d
                while p and p not in alld and p not in rootset:
                    alld.add(p)
                    np = os.path.dirname(p)
                    if np == p:
                        break
                    p = np
            dpaths = sorted(alld)
            self.f_blob, self.f_starts = self._join(parts)
            self.f_ids = ids
            self.f_dirs, self.f_dirset = fdirs, frozenset(dirs)
            self.d_blob, self.d_starts = self._join([os.path.basename(p).translate(tab) for p in dpaths])
            self.d_paths = dpaths
            self.keytab = tab
            self.built = v
            self._drop_fuzzy()

    def _drop_fuzzy(self):
        self.z_built = 0
        self.z_fblob, self.z_fstarts, self.z_dblob, self.z_dstarts = "\n", [], "\n", []

    def drop_fuzzy(self):
        with self.lock:
            self._drop_fuzzy()

    def ensure_fuzzy(self):
        """模糊檢索用的去標點名稱表（約 2–3 MB）：第一次模糊檢索文件名時才建，空閒時隨全文緩存一起釋放。"""
        self.ensure()
        with self.lock:
            if self.z_built == self.built:
                return self.z_fblob, self.z_fstarts, self.z_dblob, self.z_dstarts
            ztab = self.lib.norm.content_map("full")
            pos = dict((fid, k) for k, fid in enumerate(self.f_ids))
            zparts = [""] * len(self.f_ids)
            c = self.lib.open_db()
            for fid, name in c.execute("SELECT id, name FROM files"):
                k = pos.get(fid)
                if k is not None:
                    zparts[k] = name.translate(ztab)
            c.close()
            self.z_fblob, self.z_fstarts = self._join(zparts)
            self.z_dblob, self.z_dstarts = self._join([os.path.basename(p).translate(ztab) for p in self.d_paths])
            self.z_built = self.built
            return self.z_fblob, self.z_fstarts, self.z_dblob, self.z_dstarts

    @staticmethod
    def _find(blob, starts, key):
        out, n = [], len(starts)
        i = blob.find(key)
        while i != -1:
            k = bisect.bisect_right(starts, i) - 1
            out.append(k)
            nxt = starts[k + 1] if k + 1 < n else len(blob)
            i = blob.find(key, nxt)
        return out

    def snapshot(self):
        """(文件 id 列表, 對應的所在文件夾列表, 有文件的文件夾集合)：同一次構建的一份快照。"""
        self.ensure()
        with self.lock:
            return self.f_ids, self.f_dirs, self.f_dirset

    def candidates(self, groups, fuzzy=None):
        """返回 (文件 id 集合, 文件夾路徑集合)：名稱裡含全部正向組的候選；無法預篩時返回 None（退回逐條匹配）。"""
        r = self.group_candidates([g for g in groups if not g["neg"]], fuzzy)
        if r is None:
            return None
        per, ids = r[0], r[1]
        fs = ds = None
        for fks, dps in per:
            fs = fks if fs is None else fs & fks
            ds = dps if ds is None else ds & dps
        return (None if fs is None else set(ids[k] for k in fs)), ds

    def group_candidates(self, groups, fuzzy=None):
        """各組分別預篩：([(文件下標集合, 文件夾路徑集合)]（與 groups 一一對應）, 文件 id 列表, 所在文件夾列表)；
        下標是後兩個列表裡的位置。檢索詞無法預篩時返回 None（退回逐條匹配）。
        fuzzy：{檢索詞: FuzzyTerm}，這些詞按鴿巢原理取「任一段原樣出現」的名稱為候選。"""
        self.ensure()
        zblobs = None
        if fuzzy and any(a in fuzzy for g in groups for a in g["alts"]):
            zblobs = self.ensure_fuzzy()           # 取一份快照：空閒釋放不影響正在進行的檢索
        with self.lock:
            fb, fst, db, dst = self.f_blob, self.f_starts, self.d_blob, self.d_starts
            ids, fdirs, dpaths, keytab = self.f_ids, self.f_dirs, self.d_paths, self.keytab
        out = []
        for g in groups:
            fks, dps = set(), set()
            for a in g["alts"]:
                ft = fuzzy.get(a) if fuzzy else None
                if is_wild(g, a):
                    runs = re.findall(r"[^\W_]+", re.sub(r"[*?]", " ", a))
                    if not runs:
                        return None
                    keys = [max(runs, key=len).translate(keytab)]     # 最長的一段一定原樣出現在名稱裡
                    blobs = (fb, fst, db, dst)
                elif ft is not None:
                    keys = [pc for _, pc in fz_pieces(ft.q.translate(self.lib.norm.content_map("full")), ft.maxd)]
                    blobs = zblobs
                else:
                    if re.search(r"[0-9A-Za-z][\s\W_]+[0-9A-Za-z]", a.strip()):
                        # 含空格／標點的西文短語（如 Self-Service）：正則允許間隔，取最長的一段字母數字預篩
                        keys = [max(re.findall(r"[^\W_]+", a), key=len).translate(keytab)]
                    else:
                        keys = [a.translate(keytab)]
                    blobs = (fb, fst, db, dst)
                for key in keys:
                    if not key:
                        return None
                    fks.update(self._find(blobs[0], blobs[1], key))
                    dps.update(dpaths[k] for k in self._find(blobs[2], blobs[3], key))
            out.append((fks, dps))
        return out, ids, fdirs


class Watcher(object):
    """tjhelper watch（FSEvents）子進程：實時接收資料庫目錄裡的變化。"""

    def __init__(self, helper, on_event, log):
        self.helper, self.on_event, self.log = helper, on_event, log
        self.proc, self.paths, self.lock = None, [], threading.Lock()

    @property
    def active(self):
        return self.proc is not None and self.proc.poll() is None

    def set_paths(self, paths):
        with self.lock:
            paths = sorted(p for p in paths if os.path.isdir(p))
            if paths == self.paths and self.active:
                return
            self._stop()
            self.paths = paths
            if not self.helper or not paths:
                return
            try:
                self.proc = subprocess.Popen([self.helper, "watch"] + paths, stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as e:
                self.log("watcher failed: %s" % e)
                self.proc = None
                return
            threading.Thread(target=self._read, args=(self.proc,), name="fsevents", daemon=True).start()

    def stop(self):
        with self.lock:
            self._stop()
            self.paths = []

    def _stop(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.stdin.close()
                p.terminate()
            except Exception:  # noqa
                pass

    def _read(self, proc):
        buf, fd = b"", proc.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            *recs, buf = buf.split(b"\0")
            for rec in recs:
                fl, _, path = rec.partition(b"\t")
                try:
                    self.on_event(path.decode("utf-8"), int(fl))
                except Exception:  # noqa
                    pass


def min_window(groups):
    """幾個詞各取一處命中時，能把它們都框住的最短跨度（字符數，按起點算）。groups：各詞命中起點，已排序。"""
    if len(groups) < 2:
        return 0
    h = [(g[0], j, 0) for j, g in enumerate(groups)]
    hi = max(x[0] for x in h)
    heapq.heapify(h)
    best = hi - h[0][0]
    while best:
        a, j, t = heapq.heappop(h)
        best = min(best, hi - a)
        t += 1
        if t >= len(groups[j]):
            break
        b = groups[j][t]
        hi = max(hi, b)
        heapq.heappush(h, (b, j, t))
    return best


class Library(object):
    def __init__(self, db_path, variants_path, helper=None, log=print, readonly=False):
        """readonly：只讀打開已有的資料庫（給 MCP 服務等用）——不建表、不掃描、不監聽、不起索引線程。"""
        self.db_path = db_path
        self.variants_path = variants_path
        self.helper = helper if helper and os.path.exists(helper) else None
        self.log = log
        self.readonly = readonly
        self._anchor = None
        self.local = threading.local()
        if readonly:
            if not os.path.exists(db_path):
                raise UserError("找不到通檢的資料庫：%s（請先打開通檢，添加文件夾）" % db_path)
        else:
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            c = self.conn()
            c.executescript(SCHEMA)
            c.commit()
        self.norm = Normalizer(variants_path, self.setting("custom_variants"))
        self.extractor = Extractor(self.helper)
        # 全文緩存：中文字符串每字 2–4 字節，故上限取 2000 萬字；超長文本不緩存（只讀模式用得少，取 500 萬）
        self.text_cache = LRU((5 if readonly else 20) * 1000 * 1000)
        self.big_sem = threading.Semaphore(1)     # 大文件逐個抽取，避免多個 PDFKit 進程同時佔用大量內存
        self.thumb_sem = threading.Semaphore(3)
        self.page_sem = threading.Semaphore(2)    # 大 PDF 逐頁渲染：同時至多兩個輔助進程
        self.page_cache = LRU(12 * 1000 * 1000)  # 最近渲染的頁（JPEG，約一二十頁），空閒時清空
        self.box_cache = LRU(6 * 1000 * 1000)    # 原件標註用的逐字位置（輔助工具輸出的 JSON），空閒時清空
        # 按數據庫分開存放：清理時只會刪本數據庫已不存在的文件的縮略圖
        self.thumb_dir = os.path.join(os.path.expanduser("~/Library/Caches/TongJian"), "thumbs-" +
                                      hashlib.sha1(os.path.realpath(db_path).encode("utf-8")).hexdigest()[:10])
        self.regex_cache = {}
        self._dup_cache = OrderedDict()    # 重複文件的內容指紋（按文件 id、修改時間、大小），只在內存裡
        self.search_gen = ""               # 最近一次檢索請求的編號：舊的、還在跑的檢索見到新編號就提前收工
        self.ver = 1                       # 數據版本：統計結果按版本緩存
        self._cache = {}
        self.names = NameIndex(self)
        self.coll = Collator(self.setting("collation") or system_collation())
        self.projects = set()              # 自動跳過的代碼項目
        self.fs_lock = threading.Lock()
        self.fs_pending, self.fs_first, self.fs_last = {}, 0, 0
        self.watcher = Watcher(self.helper, self.on_fs_event, log)
        self._cfg()
        self.last_job = _now()
        self.last_relief = 0
        self.last_use = _now()
        try:
            self.last_maint = float(self.setting("last_maint") or 0)
        except ValueError:
            self.last_maint = 0
        self.status_lock = threading.Lock()
        self.status = {"busy": False, "phase": "", "detail": "", "done": 0, "todo": 0,
                       "scanned": 0, "errors": 0, "last": 0, "message": ""}
        self.jobs = queue.Queue()
        self.pending = set()
        self.pending_lock = threading.Lock()
        self.last_scan_all = 0
        if readonly:
            return
        self.worker = threading.Thread(target=self._worker, name="indexer", daemon=True)
        self.worker.start()
        if self.setting("fts_sig") != self.norm_sig():
            self.enqueue(("rebuild_fts",))
        self.update_watcher()                # 先開始監聽，再做啟動掃描，期間的變化不會漏
        self.enqueue(("scan", None))

    # ------------------------------------------------------------------ 連接與設置
    def open_db(self):
        """新開一個連接（不設 row_factory）。只讀模式下以 mode=ro 打開，寫入會被 SQLite 拒絕。"""
        if not self.readonly:
            return sqlite3.connect(self.db_path, timeout=30)
        uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(self.db_path))
        try:
            c = sqlite3.connect(uri, uri=True, timeout=30, check_same_thread=False)
            c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return c
        except sqlite3.OperationalError:
            # WAL 模式的旁文件（-wal/-shm）不在時只讀打不開：先普通打開一下讓 SQLite 建好旁文件（不寫數據），
            # 並一直開著，再只讀打開
            if self._anchor is None:
                self._anchor = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
                self._anchor.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            c = sqlite3.connect(uri, uri=True, timeout=30, check_same_thread=False)
            c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return c

    def conn(self):
        c = getattr(self.local, "c", None)
        if c is None and self.readonly:
            c = self.open_db()
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=30000")
            self.local.c = c
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA journal_size_limit=33554432")   # WAL 檢查點後截回 32 MB 以內
            c.execute("PRAGMA foreign_keys=OFF")
            self.local.c = c
        if not getattr(self.local, "fn", False):
            c.create_function("tjn", 1, lambda s: self.norm.norm(s or "", "full").lower(), deterministic=True)
            self.local.fn = True
        return c

    def setting(self, key):
        r = self.conn().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else DEFAULT_SETTINGS.get(key, "")

    def set_setting(self, key, value):
        c = self.conn()
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))
        c.commit()
        self._cfg()

    def _cfg(self):
        self._skip_projects = self.setting("skip_projects") != "0"
        self._code_ft = self.setting("code_fulltext") == "1"

    def indexable(self, ext):
        return ext in INDEXABLE and (self._code_ft or ext not in CODE_EXTS)

    def touch(self, names=False):
        self.ver += 1
        if names:
            self.names.mark()

    def cached(self, key, fn):
        hit = self._cache.get(key)
        if hit and hit[0] == self.ver:
            return hit[1]
        val = fn()
        self._cache[key] = (self.ver, val)
        return val

    def norm_sig(self):
        h = hashlib.sha1()
        with open(self.variants_path, "rb") as f:
            h.update(f.read())
        h.update(self.setting("custom_variants").encode("utf-8"))
        return h.hexdigest()

    def rules(self):
        """排除規則：(名稱通配列表, 路徑列表)。以 / 或 ~ 開頭的行是文件夾路徑。"""
        names, paths = [], []
        for x in self.setting("excludes").splitlines():
            x = x.strip()
            if not x or x.startswith("#"):
                continue
            if x.startswith("/") or x.startswith("~"):
                paths.append(os.path.realpath(os.path.expanduser(x)).rstrip("/"))
            else:
                names.append(x)
        return names, paths

    def update_watcher(self):
        if self.setting("watch") == "1" and self.helper:
            self.watcher.set_paths([r[0] for r in self.conn().execute("SELECT path FROM roots")])
        else:
            self.watcher.stop()

    def on_fs_event(self, path, flags):
        with self.fs_lock:
            self.fs_pending[path] = self.fs_pending.get(path, 0) | flags
            self.fs_last = _now()
            if not self.fs_first:
                self.fs_first = self.fs_last

    # ------------------------------------------------------------------ 狀態
    def set_status(self, **kw):
        with self.status_lock:
            self.status.update(kw)

    def get_status(self):
        with self.status_lock:
            s = dict(self.status)
        s["queued"] = self.jobs.qsize()
        s["watching"] = self.watcher.active
        return s

    # ------------------------------------------------------------------ 任務隊列
    def enqueue(self, job):
        key = job[:2] if len(job) > 1 else job
        with self.pending_lock:
            if key in self.pending:
                return
            self.pending.add(key)
        self.jobs.put(job)

    def _worker(self):
        while True:
            try:
                job = self.jobs.get(timeout=1.0)
            except queue.Empty:
                now = _now()
                if now - self.last_relief > 60:
                    self.last_relief = now
                    if now - self.last_use > 300:
                        self.text_cache.clear()     # 5 分鐘沒有檢索：清空全文緩存
                        self.page_cache.clear()
                        self.box_cache.clear()
                        self._dup_cache.clear()     # 查重的內容指紋（再查時重算，一兩秒）
                        self.norm.drop_content_maps()   # 以及模糊檢索的字表、名稱表（用時幾毫秒重建）
                        self.names.drop_fuzzy()
                    release_memory()
                with self.fs_lock:
                    ready = bool(self.fs_pending) and (now - self.fs_last > 1.0 or now - self.fs_first > 5.0)
                if ready:
                    self.enqueue(("events",))
                elif self.last_scan_all and now - self.last_maint > MAINT_INTERVAL and now - self.last_job > 30:
                    self.enqueue(("maintain",))
                elif not self.watcher.active and now - self.last_scan_all > 60:
                    mins = float(self.setting("rescan_minutes") or 0)
                    if mins > 0 and now - self.last_scan_all > mins * 60:
                        self.enqueue(("scan", None))
                continue
            key = job[:2] if len(job) > 1 else job
            with self.pending_lock:
                self.pending.discard(key)
            try:
                if job[0] == "scan":
                    self._scan(job[1])
                elif job[0] == "rebuild_fts":
                    self._rebuild_fts()
                elif job[0] == "file":
                    self._index_paths([job[1]])
                elif job[0] == "events":
                    self._apply_events()
                elif job[0] == "maintain":
                    self._maintain()
            except Exception as e:  # noqa
                self.log("job failed: %r\n%s" % (job, traceback.format_exc()))
                self.set_status(message="出錯：%s" % e)
            finally:
                self.last_job = _now()
                if self.jobs.qsize() == 0:
                    self.set_status(busy=False, phase="", detail="", last=_now())

    # ------------------------------------------------------------------ 掃描
    def _skip(self, name, excl):
        if name.startswith(".") or name.startswith("~$") or name in ("Icon\r",):
            return True
        for pat in excl:
            if fnmatch.fnmatch(name, pat):
                return True
        return False

    def _excluded(self, p, rpath, names, paths):
        """路徑 p（位於根目錄 rpath 之下）是否被排除：名稱規則、路徑規則或代碼項目。"""
        if p != rpath:
            for comp in p[len(rpath) + 1:].split("/"):
                if self._skip(comp, names):
                    return True
        for x in paths:
            if _under(p, x):
                return True
        for x in list(self.projects):
            if _under(p, x):
                return True
        return False

    def projects_list(self):
        return sorted(self.projects)

    def _walk(self, top, rpath, names, paths, found, progress=False):
        """遍歷 top，把 (路徑 → stat) 填入 found；跳過排除項與代碼項目。"""
        last_t = _now()
        for dirpath, dirnames, filenames in os.walk(top):
            if any(_under(dirpath, x) for x in paths):
                dirnames[:] = []
                continue
            if self._skip_projects and dirpath != rpath and (
                    PROJECT_MARKERS.intersection(filenames) or
                    any(d.endswith(PROJECT_DIR_SUFFIXES) for d in dirnames)):
                self.projects.add(dirpath)
                dirnames[:] = []
                continue
            dirnames[:] = sorted(d for d in dirnames if not self._skip(d, names))
            for fn in filenames:
                if self._skip(fn, names):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if not statmod.S_ISREG(st.st_mode):
                    continue
                found[p] = st
                if progress and _now() - last_t > 0.3:
                    self.set_status(scanned=len(found))
                    last_t = _now()

    def _scan(self, root_id):
        c = self.conn()
        if root_id is None:
            roots = c.execute("SELECT id, path FROM roots ORDER BY id").fetchall()
            self.last_scan_all = _now()
        else:
            roots = c.execute("SELECT id, path FROM roots WHERE id=?", (root_id,)).fetchall()
        for r in roots:
            self._scan_root(r["id"], r["path"])
        self.update_watcher()

    def _scan_root(self, rid, rpath):
        c = self.conn()
        if not os.path.isdir(rpath):
            # 外接硬盤未掛載等：保留索引，不刪除
            c.execute("UPDATE roots SET missing=1 WHERE id=?", (rid,))
            c.commit()
            self.touch()
            return
        c.execute("UPDATE roots SET missing=0 WHERE id=?", (rid,))
        self._cfg()
        names, paths = self.rules()
        self.set_status(busy=True, phase="掃描", detail=rpath, scanned=0, done=0, todo=0, errors=0)
        existing = dict((row[1], tuple(row)) for row in c.execute(
            "SELECT id, path, size, mtime, status, xver, ext FROM files WHERE root_id=?", (rid,)))
        self.projects = set(x for x in self.projects if not _under(x, rpath))
        found = {}
        self._walk(rpath, rpath, names, paths, found, progress=True)
        self.set_status(scanned=len(found))
        self._reconcile(rid, existing, found)
        c.execute("UPDATE roots SET last_scan=? WHERE id=?", (_now(), rid))
        c.commit()

    def _reconcile(self, rid, existing, found):
        """比對範圍內的舊記錄 existing {路徑: 行} 與磁盤上的文件 found {路徑: stat}：
        新增、更新、刪除，並按（大小、修改時間、擴展名）識別改名／移動，保留收藏標籤備註。"""
        c = self.conn()
        new, changed, seen = [], [], set()
        for p, st in found.items():
            rec = existing.get(p)
            if rec is None:
                new.append((None, p, st))
                continue
            seen.add(p)
            ext = rec[6]
            same = rec[2] == st.st_size and abs((rec[3] or 0) - st.st_mtime) < 0.001
            ix = self.indexable(ext)
            stale = ix and (rec[4] == 0 or (rec[4] == 3 and rec[5] != EXTRACTOR_VERSION) or
                            (rec[4] == 1 and (rec[5] or 0) < REEXTRACT.get(ext, 0)))
            dropped = not ix and rec[4] == 1          # 不再收全文的格式
            if same and not stale and not dropped:
                continue
            changed.append((rec[0], p, st))
        missing = [v for k, v in existing.items() if k not in seen]
        moved = 0
        if missing and new:
            sig = {}
            for m in missing:
                sig.setdefault((m[2], round(m[3] or 0, 3), m[6]), []).append(m)
            keep_new, moved_ids = [], set()
            for item in new:
                p, st = item[1], item[2]
                ext = os.path.splitext(p)[1][1:].lower()
                cand = sig.get((st.st_size, round(st.st_mtime, 3), ext))
                if cand and len(cand) == 1 and st.st_size > 0 and cand[0][0] not in moved_ids:
                    fid = cand[0][0]
                    moved_ids.add(fid)
                    c.execute("UPDATE files SET path=?, dir=?, name=?, root_id=? WHERE id=?",
                              (p, os.path.dirname(p), os.path.basename(p), rid, fid))
                else:
                    keep_new.append(item)
            new = keep_new
            moved = len(moved_ids)
            missing = [m for m in missing if m[0] not in moved_ids]
        if missing:
            self._delete_ids(c, [m[0] for m in missing])
        c.commit()
        if moved or missing or new or changed:
            self.touch(True)
        todo = changed + new
        if todo:
            self._index_items(rid, todo)

    def _apply_events(self):
        """處理一批 FSEvents：只重新檢查變化涉及的文件和文件夾。"""
        with self.fs_lock:
            ev, self.fs_pending, self.fs_first = self.fs_pending, {}, 0
        if not ev:
            return
        self._cfg()
        c = self.conn()
        roots = [(r[0], r[1]) for r in c.execute("SELECT id, path FROM roots")]
        rmap = dict(roots)
        names, paths = self.rules()
        scopes, full = {}, set()
        for p, fl in ev.items():
            rid = self.root_for(p, roots)
            if rid is None:
                continue
            rpath = rmap[rid]
            if not os.path.isdir(rpath):
                continue                      # 根目錄不在（外接盤拔出）：不動索引
            if fl & FS_ROOT_CHANGED or (p == rpath and fl & FS_MUST_SCAN):
                full.add(rid)
                continue
            files, gone, trees = scopes.setdefault(rid, (set(), set(), set()))
            if fl & FS_MUST_SCAN:
                d = p if os.path.isdir(p) else os.path.dirname(p)
                if not self._excluded(d, rpath, names, paths):
                    trees.add(d)
                continue
            if self._excluded(p, rpath, names, paths):
                continue
            base, d = os.path.basename(p), os.path.dirname(p)
            if self._skip_projects and base in PROJECT_MARKERS and d != rpath:
                if os.path.isfile(p):
                    self.projects.add(d)
                    gone.add(d)               # 變成代碼項目：整個移出索引
                else:
                    self.projects.discard(d)
                    trees.add(d)
                continue
            if os.path.isdir(p):
                if fl & (FS_CREATED | FS_REMOVED | FS_RENAMED):
                    trees.add(p)
            elif os.path.isfile(p):
                files.add(p)
            elif not os.path.lexists(p):
                gone.add(p)
        for rid in full:
            self._scan_root(rid, rmap[rid])
        q = "SELECT id, path, size, mtime, status, xver, ext FROM files WHERE "
        for rid, (files, gone, trees) in scopes.items():
            if rid in full:
                continue
            existing = {}
            for p in files | gone:
                for row in c.execute(q + "path=?", (p,)):
                    existing[row[1]] = tuple(row)
            for d in trees | gone:
                for row in c.execute(q + "path>=? AND path<?", (d + "/", d + "0")):
                    existing[row[1]] = tuple(row)
            found = {}
            for p in files:
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if statmod.S_ISREG(st.st_mode):
                    found[p] = st
            for d in trees:
                if os.path.isdir(d):
                    self._walk(d, rmap[rid], names, paths, found)
            self._reconcile(rid, existing, found)

    def _index_paths(self, paths):
        c = self.conn()
        roots = c.execute("SELECT id, path FROM roots").fetchall()
        items = {}
        for p in paths:
            rid = self.root_for(p, roots)
            if rid is None or not os.path.isfile(p):
                continue
            row = c.execute("SELECT id FROM files WHERE path=?", (p,)).fetchone()
            items.setdefault(rid, []).append((row[0] if row else None, p, os.stat(p)))
        for rid, its in items.items():
            self._index_items(rid, its)

    def _index_items(self, rid, items):
        c = self.conn()
        # 先寫入元數據（文件名可立即檢索），再抽取全文
        rows = []
        for fid, p, st in items:
            ext = os.path.splitext(p)[1][1:].lower()
            meta = (rid, p, os.path.dirname(p), os.path.basename(p), ext, kind_of(ext),
                    st.st_size, st.st_mtime)
            if fid is None:
                cur = c.execute("INSERT INTO files(root_id,path,dir,name,ext,kind,size,mtime,status,added)"
                                " VALUES(?,?,?,?,?,?,?,?,0,?)", meta + (_now(),))
                fid = cur.lastrowid
            else:
                c.execute("UPDATE files SET root_id=?,path=?,dir=?,name=?,ext=?,kind=?,size=?,mtime=?"
                          " WHERE id=?", meta + (fid,))
            if self.indexable(ext):
                rows.append((fid, p, ext, st.st_size))
            else:
                self._store(c, fid, 0, "", None)
        c.commit()
        if not rows:
            return
        # 小文件先做，盡快可檢索
        rows.sort(key=lambda r: r[3])
        self.set_status(busy=True, phase="抽取全文", todo=len(rows), done=0)
        done = errors = 0
        last_commit = _now()
        workers = max(2, min(5, (os.cpu_count() or 4) - 1))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            it = iter(rows)
            futs = OrderedDict()

            def submit_more():
                while len(futs) < workers + 2:
                    try:
                        r = next(it)
                    except StopIteration:
                        return
                    futs[pool.submit(self._extract_one, r)] = r
            submit_more()
            while futs:
                fut, r = futs.popitem(last=False)
                fid, p = r[0], r[1]
                try:
                    status, text = fut.result()
                except Exception as e:  # noqa
                    status, text = 3, str(e)
                submit_more()
                # 逐字切分放在寫入線程做，不讓切分後的長字符串堆積在隊列裡
                idx = self.norm.index_text(text) if status == 1 else None
                self._store(c, fid, status, text, idx)
                text = idx = None
                done += 1
                if status == 3:
                    errors += 1
                self.set_status(done=done, errors=errors, detail=os.path.basename(p))
                if _now() - last_commit > 1.0:
                    c.commit()
                    last_commit = _now()
        c.commit()

    def _extract_one(self, r):
        fid, p, ext, size = r
        if size > (80 if ext == "pdf" else 30) * 1024 * 1024:
            with self.big_sem:
                return self.extractor.extract(p, ext, size)
        return self.extractor.extract(p, ext, size)

    def _store(self, c, fid, status, text, idx):
        self.text_cache.drop(fid)
        self.ver += 1
        c.execute("DELETE FROM fts WHERE rowid=?", (fid,))
        if status == 1:
            z = zlib.compress(text.encode("utf-8"), 6)
            c.execute("INSERT OR REPLACE INTO content(id, z) VALUES(?,?)", (fid, z))
            c.execute("INSERT INTO fts(rowid, body) VALUES(?,?)", (fid, idx))
            pages = text.count("\f") + 1 if "\f" in text else 0
            c.execute("UPDATE files SET status=1, err=NULL, chars=?, pages=?, xver=?, indexed=? WHERE id=?",
                      (len(text), pages, EXTRACTOR_VERSION, _now(), fid))
        else:
            c.execute("DELETE FROM content WHERE id=?", (fid,))
            pages = text.count("\f") + 1 if status == 2 and text and "\f" in text else 0
            c.execute("UPDATE files SET status=?, err=?, chars=0, pages=?, xver=?, indexed=? WHERE id=?",
                      (status, text if status == 3 else None, pages, EXTRACTOR_VERSION, _now(), fid))

    def _delete_ids(self, c, ids):
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            qs = ",".join("?" * len(chunk))
            c.execute("DELETE FROM fts WHERE rowid IN (%s)" % qs, chunk)
            c.execute("DELETE FROM content WHERE id IN (%s)" % qs, chunk)
            c.execute("DELETE FROM file_tags WHERE file_id IN (%s)" % qs, chunk)
            c.execute("DELETE FROM files WHERE id IN (%s)" % qs, chunk)
        for i in ids:
            self.text_cache.drop(i)
        self.touch(True)

    def _delete_under(self, c, path):
        ids = [r[0] for r in c.execute("SELECT id FROM files WHERE path>=? AND path<?", (path + "/", path + "0"))]
        if ids:
            self._delete_ids(c, ids)
        return len(ids)

    def exclude_path(self, path):
        """把文件夾加入排除列表，並立即把其中的文件移出索引。"""
        path = os.path.realpath(os.path.expanduser(path)).rstrip("/")
        c = self.conn()
        roots = c.execute("SELECT id, path FROM roots").fetchall()
        if any(path == r[1] for r in roots):
            raise UserError("這是資料庫的根文件夾，請在側欄右鍵「移出資料庫」")
        if self.root_for(path, roots) is None:
            raise UserError("文件夾不在資料庫中")
        lines = self.setting("excludes").splitlines()
        if path not in [x.strip() for x in lines]:
            lines.append(path)
            self.set_setting("excludes", "\n".join(lines))
        n = self._delete_under(c, path)
        c.commit()
        return n

    def _rebuild_fts(self):
        c = self.conn()
        total = c.execute("SELECT COUNT(*) FROM content").fetchone()[0]
        self.set_status(busy=True, phase="重建索引", detail="字表已更新", todo=total, done=0)
        c.execute("INSERT INTO fts(fts) VALUES('delete-all')")
        done = 0
        rc = sqlite3.connect(self.db_path, timeout=30)
        last = _now()
        for fid, z in rc.execute("SELECT id, z FROM content"):
            text = zlib.decompress(z).decode("utf-8")
            c.execute("INSERT INTO fts(rowid, body) VALUES(?,?)", (fid, self.norm.index_text(text)))
            done += 1
            if _now() - last > 1.0:
                c.commit()
                self.set_status(done=done)
                last = _now()
        rc.close()
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('fts_sig',?)", (self.norm_sig(),))
        c.commit()
        self.set_status(done=done)

    def reload_normalizer(self):
        self.norm = Normalizer(self.variants_path, self.setting("custom_variants"))
        self.regex_cache.clear()
        self.touch(True)
        if self.setting("fts_sig") != self.norm_sig():
            self.enqueue(("rebuild_fts",))

    # ------------------------------------------------------------------ 資料庫（根目錄）
    @staticmethod
    def root_for(path, roots):
        best, blen = None, -1
        for r in roots:
            rp = r["path"] if not isinstance(r, tuple) else r[1]
            rid = r["id"] if not isinstance(r, tuple) else r[0]
            if (path == rp or path.startswith(rp.rstrip("/") + "/")) and len(rp) > blen:
                best, blen = rid, len(rp)
        return best

    def roots(self):
        return self.cached("roots", self._roots)

    def _roots(self):
        c = self.conn()
        out = []
        for r in c.execute("SELECT * FROM roots ORDER BY path"):
            st = c.execute("SELECT COUNT(*), SUM(status=1), SUM(size) FROM files WHERE root_id=?",
                           (r["id"],)).fetchone()
            out.append({"id": r["id"], "path": r["path"], "name": os.path.basename(r["path"]) or r["path"],
                        "files": st[0] or 0, "texts": st[1] or 0, "bytes": st[2] or 0,
                        "last_scan": r["last_scan"], "missing": bool(r["missing"])})
        return out

    def add_root(self, path):
        path = os.path.realpath(os.path.expanduser(path.strip()))
        if not os.path.isdir(path):
            raise UserError("找不到文件夾：%s" % path)
        if path == "/":
            raise UserError("不能把整個磁盤加入資料庫")
        c = self.conn()
        roots = c.execute("SELECT id, path FROM roots").fetchall()
        for r in roots:
            if path == r["path"] or path.startswith(r["path"].rstrip("/") + "/"):
                raise UserError("「%s」已包含在資料庫「%s」中" % (os.path.basename(path), r["path"]))
        cur = c.execute("INSERT INTO roots(path, added) VALUES(?,?)", (path, _now()))
        rid = cur.lastrowid
        # 新目錄包含舊目錄：併入
        for r in roots:
            if r["path"].startswith(path.rstrip("/") + "/"):
                c.execute("UPDATE files SET root_id=? WHERE root_id=?", (rid, r["id"]))
                c.execute("DELETE FROM roots WHERE id=?", (r["id"],))
        c.commit()
        self.touch(True)
        self.enqueue(("scan", rid))
        return rid

    def remove_root(self, rid):
        c = self.conn()
        ids = [r[0] for r in c.execute("SELECT id FROM files WHERE root_id=?", (rid,))]
        self._delete_ids(c, ids)
        c.execute("DELETE FROM roots WHERE id=?", (rid,))
        c.commit()
        self.touch(True)
        self.update_watcher()

    # ------------------------------------------------------------------ 文本
    def get_text(self, fid):
        t = self.text_cache.get(fid)
        if t is not None:
            return t[0]
        r = self.conn().execute("SELECT z FROM content WHERE id=?", (fid,)).fetchone()
        if not r:
            return None
        text = zlib.decompress(r[0]).decode("utf-8")
        if len(text) <= 5 * 1000 * 1000:
            self.text_cache.put(fid, text, len(text))
        return text

    # ------------------------------------------------------------------ 檢索
    def char_class(self, ch, level):
        mem = self.norm.members(ch, level)
        if len(mem) == 1:
            return re.escape(ch)
        return "[" + "".join(re.escape(m) for m in sorted(mem)) + "]"

    def term_regex(self, term, level, cross):
        key = (term, level, cross)
        rx = self.regex_cache.get(key)
        if rx is not None:
            return rx
        gap_cjk = r"[\W_]*" if cross else r"[\s　]*"
        out, prev, space = [], None, False
        for ch in term:
            if ch.isspace():
                space = prev is not None
                continue
            if prev is not None:
                if is_cjk(ch) or is_cjk(prev):
                    out.append(gap_cjk)
                elif space:
                    out.append(r"[\W_]+")
            out.append(self.char_class(ch, level))
            prev, space = ch, False
        rx = re.compile("".join(out)) if out else None
        if len(self.regex_cache) > 500:
            self.regex_cache.clear()
        self.regex_cache[key] = rx
        return rx

    def wild_regex(self, a, level, cross):
        """通配詞 → 正則。字面部分與普通檢索詞一樣（異體互通、容許換行斷開）；
        * 是任意幾個字，但不越過句末標點（。！？；）、至多 120 字，免得一配就是一整段；? 是一個字（換行、空白不算）。"""
        key = ("wild", a, level, cross)
        rx = self.regex_cache.get(key)
        if rx is not None or key in self.regex_cache:
            return rx
        out, lit, prev = [], False, None
        for part in re.split(r"([*?])", a):
            if not part:
                continue
            if part == "*":
                out.append(r"[^。！？；!?;]{0,120}?")     # 有上限：幾個 * 連用時回溯不至於失控
            elif part == "?":
                out.append(r"[\s　]*[^\s　]")
            else:
                t = self.term_regex(part, level, cross)
                if t is None:
                    continue
                if prev == "?":
                    out.append(r"[\s　]*")
                out.append(t.pattern)
                lit = True
            prev = part
        rx = re.compile("".join(out)) if lit or "?" in a else None
        self.regex_cache[key] = rx
        return rx

    def fts_phrase(self, term):
        if not re.search(r"\w", term):
            return None
        idx = self.norm.index_text(term).strip()
        ph = '"%s"' % idx.replace('"', '""')
        if re.search(r"[A-Za-z0-9]$", term.strip()):
            ph += " *"
        return ph

    def fts_fuzzy(self, ft):
        """模糊詞的全文預篩 → [(FTS 短語列表, 至少要含幾個)]，候選文件須同時滿足每一條（都是必要條件，不會漏）。
        按詞元（漢字逐字、西文逐詞）分成 n 段，每處差異至多破壞一段，近似出現處至少有 n − 錯字數 段原樣保留：
        ① 盡量兩個一段（檢索詞長時最嚴）；② 分成「錯字數 + 2」段、至少含兩段（檢索詞短時最嚴）。"""
        t = self.norm.norm(ft.term, "full")
        units = re.findall(r"[%s]|[^\W_%s]+" % (CJK_RE_CLASS, CJK_RE_CLASS), t)
        u, d = len(units), ft.maxd

        def phrases(n):
            return [self.fts_phrase(" ".join(units[i * u // n:(i + 1) * u // n])) for i in range(n)]
        if not u:
            return []
        if u < d + 1:
            # 詞元太少（如一兩個西文單詞），差異可能落在每個詞元上，無法保證：退而取「含任一詞元」
            phs = [x for x in phrases(u) if x]
            return [(phs, 1)] if phs else []
        rules = []
        for n in sorted(set([max(d + 1, u // 2), min(u, d + 2)])):
            phs = phrases(n)
            need = n - d - sum(1 for x in phs if x is None)
            phs = [x for x in phs if x]
            if phs and need >= 1:
                rules.append((phs, need))
        return rules

    def _fuzzy_candidates(self, c, Q, cols, where, args, limit=20000):
        """模糊檢索的全文候選：每組算出各文件含檢索詞多少段（在 SQLite 裡計數），各組取交集，
        按所含比例排序（含得越多越可能相似，先覆核）。沒有一組能預篩時返回 None。"""
        score = None
        for g in Q.groups:
            if g["neg"]:
                continue
            gs, ok = {}, True
            for a in g["alts"]:
                if a in Q.fuzzy:
                    rules = self.fts_fuzzy(Q.fuzzy[a])
                    if not rules:
                        ok = False
                        break
                    sc = None
                    for phs, need in rules:
                        sub = " UNION ALL ".join(["SELECT rowid AS id FROM fts WHERE fts MATCH ?"] * len(phs))
                        rows = c.execute("SELECT id, COUNT(*) FROM (%s) GROUP BY id HAVING COUNT(*) >= ?" % sub,
                                         phs + [need])
                        cur = dict((fid, float(k) / len(phs)) for fid, k in rows)
                        sc = cur if sc is None else dict((k, max(v, sc[k])) for k, v in cur.items() if k in sc)
                    for fid, v in sc.items():
                        if v > gs.get(fid, 0):
                            gs[fid] = v
                else:
                    ph = self.fts_phrase(a)
                    if ph is None:
                        ok = False
                        break
                    for (fid,) in c.execute("SELECT rowid FROM fts WHERE fts MATCH ?", (ph,)):
                        gs[fid] = 1.0
            if not ok:
                continue                       # 這組無法預篩（如純標點），交由覆核
            score = gs if score is None else dict((k, v + score[k]) for k, v in gs.items() if k in score)
        if score is None:
            return None
        ids = sorted(score, key=lambda k: -score[k])[:limit]
        rows = []
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            rows += c.execute("SELECT %s FROM files f WHERE f.id IN (%s)%s" % (
                cols, ",".join("?" * len(chunk)), (" AND " + " AND ".join(where)) if where else ""),
                chunk + args).fetchall()
        rows.sort(key=lambda r: -score[r["id"]])
        return rows

    @staticmethod
    def scope_set(p):
        """自選檢索範圍：ids=文件 id（逗號分隔），dirs=文件夾路徑（JSON 數組）。"""
        ids = []
        for x in (p.get("ids") or "").split(","):
            x = x.strip()
            if x.lstrip("-").isdigit() and int(x) > 0:
                ids.append(int(x))
        dirs = []
        if p.get("dirs"):
            try:
                v = json.loads(p["dirs"])
            except ValueError:
                v = []
            dirs = [d.rstrip("/") for d in v if isinstance(d, str) and d.strip("/")]
        return ids[:5000], dirs[:200]

    def _filters(self, p):
        where, args = [], []
        ids, sdirs = self.scope_set(p)
        if ids or sdirs:
            conds = []
            if ids:
                conds.append("f.id IN (%s)" % ",".join("?" * len(ids)))
                args += ids
            for d in sdirs:
                conds.append("(f.dir=? OR (f.dir>=? AND f.dir<?))")
                args += [d, d + "/", d + "0"]
            where.append("(" + " OR ".join(conds) + ")")
        if p.get("root"):
            where.append("f.root_id=?")
            args.append(int(p["root"]))
        if p.get("dir"):
            d = p["dir"].rstrip("/")
            where.append("(f.dir=? OR (f.dir>=? AND f.dir<?))")
            args += [d, d + "/", d + "0"]
        # 類型：整類（kinds）與單個擴展名（exts）取並集
        exts = [x.strip().lstrip(".").lower() for x in (p.get("exts") or "").split(",")]
        exts = [("" if x == "-" else x) for x in exts if x][:120]
        kinds = [k for k in (p.get("kinds") or "").split(",") if k.isalpha()][:20]
        if "folder" in kinds:                 # 「文件夾」不是文件類型：只選了它，就一個文件也不要
            kinds = [k for k in kinds if k != "folder"]
            if not kinds and not exts:
                where.append("0")
        ors = []
        if kinds:
            ors.append("f.kind IN (%s)" % ",".join("?" * len(kinds)))
            args += kinds
        if exts:
            ors.append("f.ext IN (%s)" % ",".join("?" * len(exts)))
            args += exts
        if ors:
            where.append("(" + " OR ".join(ors) + ")")
        k = p.get("kind")
        if k == "notext":
            where.append(NEAR_EMPTY_SQL + " AND f.kind='pdf'")
        elif k:
            where.append("f.kind=?")
            args.append(k)
        if p.get("tag"):
            where.append("EXISTS(SELECT 1 FROM file_tags t WHERE t.file_id=f.id AND t.tag_id=?)")
            args.append(int(p["tag"]))
        if p.get("starred") in ("1", 1, True, "true"):
            where.append("f.starred=1")
        # 檢索式裡的篩選詞（split_filters）
        if p.get("q_exts"):
            where.append("f.ext IN (%s)" % ",".join("?" * len(p["q_exts"])))
            args += p["q_exts"]
        if p.get("q_noexts"):
            where.append("f.ext NOT IN (%s)" % ",".join("?" * len(p["q_noexts"])))
            args += p["q_noexts"]
        for k, sql in (("size_min", "f.size>=?"), ("size_max", "f.size<?"), ("mt_min", "f.mtime>=?"), ("mt_max", "f.mtime<?")):
            if p.get(k) is not None and p.get(k) != "":
                where.append(sql)
                args.append(p[k])
        for k, sql in (("path_in", "instr(tjn(f.path), ?)>0"), ("path_out", "instr(tjn(f.path), ?)=0")):
            for v in p.get(k) or []:
                where.append(sql)
                args.append(self.norm.norm(v, "full").lower())
        return where, args

    def segs(self, text, spans, hl, base=None):
        """把 [s,e) 命中區間切成 [[文字, 類型]]：0 普通，1 命中，2 異體命中，3 模糊命中裡與檢索詞不同的字。
        給出 base 時，命中的段再附上所屬命中在全文中的起止 [文字, 類型, 起, 止]（片段懸停時讓預覽跳過去）。"""
        out = []
        pos = 0
        ex = self.norm.maps["exact"]
        qset, qlev, lm = hl.qset, hl.qlev, hl.lmap
        for s, e in spans:
            at = [base + s, base + e] if base is not None else []
            if s < pos:
                s = pos
            if s >= e:
                continue
            if s > pos:
                out.append([text[pos:s], 0])
            cur, kind = [], None
            for ch in text[s:e]:
                if ex.get(ch, ch) in qset or not ch.strip() or not ch.isalnum():
                    k = 1
                elif qlev is None or lm.get(ch, ch) in qlev:
                    k = 2
                else:
                    k = 3
                if k != kind and cur:
                    out.append(["".join(cur), kind] + at)
                    cur = []
                kind = k
                cur.append(ch)
            if cur:
                out.append(["".join(cur), kind] + at)
            pos = e
        if pos < len(text):
            out.append([text[pos:], 0])
        return out

    def regex_compile(self, pattern, level):
        """正則表達式：方括號外的漢字按匹配方式換成異體字類（萬 → [万萬]），不分大小寫，^ $ 按行。"""
        key = ("re", pattern, level)
        rx = self.regex_cache.get(key)
        if rx is not None:
            return rx
        try:                                      # 先按原樣檢查一遍：報錯的位置對應用戶寫的檢索式
            re.compile(pattern)
        except re.error as e:
            raise UserError("正則表達式有誤：%s" % _regex_error_zh(e))
        if regex_nested_repeat(pattern):
            raise UserError("正則表達式裡有重複套重複（如 (a+)+、(.*,){10}），遇到長文本會極慢。"
                            "請改寫，如把裡層的 + * 改成 {1,20} 這樣有上限的")
        out, i, cls = [], 0, False
        while i < len(pattern):
            ch = pattern[i]
            if ch == "\\" and i + 1 < len(pattern):
                out.append(pattern[i:i + 2])
                i += 2
                continue
            if cls:
                if ch == "]":
                    cls = False
                out.append(ch)
            elif ch == "[":
                cls = True
                out.append(ch)
                if pattern[i + 1:i + 2] == "^":
                    out.append("^")
                    i += 1
                if pattern[i + 1:i + 2] == "]":     # 「[]…]」：開頭的 ] 是字面
                    out.append("]")
                    i += 1
            elif is_cjk(ch):
                out.append(self.char_class(ch, level))
            else:
                out.append(ch)
            i += 1
        try:
            rx = re.compile("".join(out), re.I | re.M)
        except re.error as e:
            raise UserError("正則表達式有誤：%s" % e)
        if len(self.regex_cache) > 500:
            self.regex_cache.clear()
        self.regex_cache[key] = rx
        return rx

    def wild_fts(self, a):
        """通配詞的全文預篩：開頭那段可按詞前綴查，通配符之後的只取其中的漢字（索引按字切）。"""
        parts, phs = re.split(r"([*?]+)", a), []
        for k, part in enumerate(parts):
            if not part or k % 2:
                continue
            pieces = [part] if k == 0 else re.findall("[%s]+" % CJK_RE_CLASS, part)
            for piece in pieces:
                ph = self.fts_phrase(piece)
                if ph and ph not in phs:
                    phs.append(ph)
        return "(" + " AND ".join(phs) + ")" if phs else None

    def regex_fts(self, pattern):
        """正則裡一定要出現的漢字片段 → 全文索引的預篩式（只用漢字：索引按字切，任何片段都查得到）。"""
        runs = regex_required_runs(pattern)
        if not runs:
            return None
        phs = []
        for r in runs:
            for piece in re.findall("[%s]+" % CJK_RE_CLASS, r):
                ph = self.fts_phrase(piece)
                if ph and ph not in phs:
                    phs.append(ph)
        return " AND ".join(phs) or None

    def _query(self, q, level, fz=None, rx=False):
        """檢索式 → Query。fz 為模糊檢索的相似度下限（None = 不模糊）；排除詞和太短的詞仍按原方式匹配。
        rx：整個檢索式（去掉篩選詞後）是一個正則表達式。"""
        if isinstance(q, str):
            q = split_filters(q)[0]
        if rx:
            Q = Query()
            Q.groups = [{"neg": False, "alts": [q]}] if q else []
            Q.level = level = level if level in Normalizer.LEVELS else "full"
            Q.fz, Q.fuzzy, Q.neg = None, {}, []
            Q.pos = [[self.regex_compile(q, level)]] if q else []
            Q.pgroups = list(Q.groups)
            Q.qset, Q.qlev, Q.lmap = _AllChars(), None, self.norm.maps[level]
            return Q
        Q = Query()
        Q.groups = parse_query(q.strip()) if isinstance(q, str) else q
        Q.level = level = level if level in Normalizer.LEVELS else "full"
        Q.fz = fz
        Q.fuzzy = {}
        cross = self.setting("cross_punct") == "1"
        cmap = self.norm.content_map(level) if fz else None
        Q.pos, Q.neg, Q.pgroups = [], [], []      # pgroups：與 pos 一一對應的組
        wild = False
        for g in Q.groups:
            ms = []
            for a in g["alts"]:
                if is_wild(g, a):
                    rx = self.wild_regex(a, level, cross)
                    if rx is not None:
                        ms.append(rx)
                        wild = wild or not g["neg"]
                    continue
                if fz and not g["neg"]:
                    ft = Q.fuzzy.get(a) or FuzzyTerm(a, cmap, fz, lambda ch, lv=level: self.char_class(ch, lv))
                    if ft.maxd > 0:
                        Q.fuzzy[a] = ft
                        ms.append(ft)
                        continue
                rx = self.term_regex(a, level, cross)
                if rx is not None:
                    ms.append(rx)
            if ms:
                (Q.neg if g["neg"] else Q.pos).append(ms)
                if not g["neg"]:
                    Q.pgroups.append(g)
        ex = self.norm.maps["exact"]
        Q.qset = set(ex.get(ch, ch) for g in Q.groups if not g["neg"] for a in g["alts"] for ch in a)
        Q.lmap = self.norm.maps[level]
        Q.qlev = set(Q.lmap.get(ch, ch) for ch in Q.qset) if Q.fuzzy else None
        if wild:                       # 通配符匹配到的字無從判斷是不是「異體」，統一按原字命中標
            Q.qset, Q.qlev = _AllChars(), None
        return Q

    def _match_all(self, text, pos, neg, cap=3000, info=None, stop=None):
        """全部正向組命中且無排除詞命中時，返回排序後的命中區間；否則 None。
        info 若給出，填入 sim：各組最佳命中相似度的最小值（精確命中為 1）。"""
        for rxs in neg:
            for rx in rxs:
                if rx.search(text):
                    return None
        spans, sims, ctx, groups = [], [], {}, []
        for rxs in pos:
            got, best, n0 = False, 0.0, len(spans)
            for rx in rxs:
                if isinstance(rx, FuzzyTerm):
                    for a, b, d in rx.finditer(text, cap, ctx, stop):
                        spans.append((a, b))
                        got = True
                        best = max(best, 1.0 - float(d) / rx.m)
                    continue
                for m in rx.finditer(text):
                    if m.end() > m.start():
                        spans.append((m.start(), m.end()))
                        got = True
                        best = 1.0
                        if len(spans) >= cap:
                            break
            if not got:
                return None
            sims.append(best)
            groups.append(sorted(a for a, b in spans[n0:]))     # 這個詞的各處命中（起點）
        if info is not None:
            info["sim"] = min(sims) if sims else 1.0
            info["groups"] = groups
        spans.sort()
        merged = []
        for s, e in spans:
            if merged and s <= merged[-1][1]:
                if e > merged[-1][1]:
                    merged[-1] = (merged[-1][0], e)
            else:
                merged.append((s, e))
        return merged

    def _snippets(self, text, spans, hl, n=3, before=34, after=70, groups=None):
        """結果列表裡的片段（至多 n 段）。只有一個檢索詞時取最前面幾處；有幾個詞時先讓每個詞都至少露面一次，
        幾個詞同在一段的優先，再按出現的先後補足，最後按原文順序排列。"""
        page_starts = None
        if "\f" in text:
            page_starts = [0] + [m.end() for m in re.finditer("\f", text)]
        wins = []
        if not groups or len(groups) < 2:
            last_end = None
            for s, e in spans:
                if len(wins) >= n:
                    break
                if last_end is not None and s < last_end + 40:
                    continue
                wins.append((s, max(0, s - before), min(len(text), e + after)))
                last_end = wins[-1][2]
        else:
            def has(st, a, b):
                k = bisect.bisect_left(st, a)
                return k < len(st) and st[k] < b
            cands = []
            for s, e in spans:
                a, b = max(0, s - before), min(len(text), e + after)
                cands.append((s, a, b, frozenset(i for i, st in enumerate(groups) if has(st, a, b))))
            free = lambda c: all(c[2] + 20 <= w[1] or c[1] >= w[2] + 20 for w in wins)
            left = set(range(len(groups)))
            while left and len(wins) < n:                 # 每個詞至少一處；能同時帶出幾個詞的優先
                best = max((c for c in cands if c[3] & left and free(c)),
                           key=lambda c: (len(c[3] & left), len(c[3]), -c[0]), default=None)
                if best is None:
                    break
                wins.append(best)
                left -= best[3]
            for c in sorted(cands, key=lambda c: (-len(c[3]), c[0])):   # 補足：同時有幾個詞的在前，其次按先後
                if len(wins) >= n:
                    break
                if free(c):
                    wins.append(c)
            wins = sorted(w[:3] for w in wins)
        out = []
        for s, a, b in wins:
            # 窗口內所有命中一起高亮
            inner = [(max(a, x), min(b, y)) for x, y in spans if y > a and x < b]
            segs = self.segs(text[a:b], [(x - a, y - a) for x, y in inner], hl, base=a)
            for sg in segs:
                sg[0] = re.sub(r"\s+", " ", sg[0])
            if a > 0:
                segs.insert(0, ["…", 0])
            if b < len(text):
                segs.append(["…", 0])
            page = bisect.bisect_right(page_starts, s) if page_starts else None
            out.append({"segs": segs, "page": page, "pos": s})
        return out

    def _item(self, r):
        return {"id": r["id"], "name": r["name"], "dir": r["dir"], "ext": r["ext"],
                "kind": r["kind"], "size": r["size"], "mtime": r["mtime"], "starred": bool(r["starred"]),
                "status": r["status"], "pages": r["pages"], "chars": r["chars"], "root": r["root_id"],
                "note": bool(r["note"])}

    FALLBACK_SIM = 0.8

    def search(self, p):
        """檢索。一個結果也沒有、又不是模糊或正則時，按相似度 ≥ 80% 的模糊再查一次（多半是打錯了字），
        結果標上 fuzzy_fallback。"""
        res = self._search(p)
        if res["items"] or not res.get("q") or res.get("fuzzy") or res.get("regex") or res.get("re_error") \
                or res.get("superseded") or p.get("no_fallback") in ("1", 1, True, "true"):
            return res
        p2 = dict(p, fuzzy="1", sim=str(self.FALLBACK_SIM), budget=min(float(p.get("budget") or 6.0), 3.0))
        r2 = self._search(p2)
        if not r2["items"] or not r2.get("fuzzy_terms"):
            return res
        r2["fuzzy_fallback"] = True
        r2["took"] = round(r2["took"] + res["took"], 3)
        return r2

    def _search(self, p):
        t0 = self.last_use = _now()
        q = (p.get("q") or "").strip()
        level = p.get("mode") if p.get("mode") in Normalizer.LEVELS else "full"
        scope = p.get("scope") or "all"
        sort, rev = self._sort_param(p)
        limit = max(1, min(int(p.get("limit") or 200), 5000))
        cross = self.setting("cross_punct") == "1"
        fz = fuzzy_param(p)
        gen = str(p.get("gen") or "")
        if gen:
            self.search_gen = gen
        rx = p.get("re") in ("1", 1, True, "true")
        tkinds = [k for k in (p.get("kinds") or "").split(",") if k]
        want_folders = "folder" in tkinds                                     # 類型裡選了「文件夾」
        files_off = want_folders and len(tkinds) == 1 and not p.get("exts")   # 只選了文件夾
        types_set = bool(tkinds or p.get("exts"))
        words, qf, bad = split_filters(q)
        qdesc = qf.pop("_desc", None)
        if qf:
            p = dict(p)
            p.update(qf)
        if rx:
            fz = None
        where, args = self._filters(p)
        c = self.conn()
        cols = "f.id, f.root_id, f.name, f.dir, f.ext, f.kind, f.size, f.mtime, f.starred, f.status," \
               " f.pages, f.chars, f.note"
        groups = ([{"neg": False, "alts": [words]}] if rx else parse_query(words)) if words else []
        res = {"q": q, "mode": level, "fuzzy": fz, "regex": rx, "variants": [], "items": [], "truncated": False}
        if scope == "name" and words:
            sids, sdirs = self.scope_set(p)
            if sids and not sdirs:
                # 只在指定的幾個文件中檢索時，只比文件名多半一無所獲：一併檢索全文
                scope = res["scope_auto"] = "all"
        if bad:
            res["bad_filters"] = bad
        if qdesc:
            res["filters"] = qdesc
        if rx and words:
            try:
                self.regex_compile(words, level)
            except UserError as e:
                res["re_error"] = str(e)        # 不用 "error"：那是請求失敗的約定
                res["total"] = 0
                res["took"] = round(_now() - t0, 3)
                return res
        if not groups:
            folders, ftotal = [], 0
            if want_folders and not qf and not p.get("kind") and not p.get("tag") and \
                    p.get("starred") not in ("1", 1, True, "true"):
                folders, ftotal = self._list_folders(c, p, sort, rev, limit)
            rows, total = [], None
            wsql = ("WHERE " + " AND ".join(where)) if where else ""
            if not files_off and len(folders) < limit:
                need = limit - len(folders) + 1
                if sort == "name":
                    # 與檢索結果同一種文件名次序（數字按大小、漢字按拼音）：只取名稱在 Python 裡排，再取這一頁的記錄
                    key = self.coll.key
                    pairs = c.execute("SELECT f.id, f.name FROM files f %s" % wsql, args).fetchall()
                    total = len(pairs)
                    pairs.sort(key=lambda r: key(r[1]), reverse=rev)
                    take = [r[0] for r in pairs[:need]]
                    del pairs
                    byid = self._rows_by_id(c, cols, [], [], take)
                    rows = [byid[i] for i in take if i in byid]
                else:
                    sql = "SELECT %s FROM files f %s ORDER BY %s LIMIT ?" % (
                        cols, wsql, self._order_sql(sort, rev) if sort == "size" else self._order_sql("mtime", rev and sort == "mtime"))
                    rows = c.execute(sql, args + [need]).fetchall()
            if not files_off and total is None:
                total = c.execute("SELECT COUNT(*) FROM files f %s" % wsql, args).fetchone()[0]
            total = total or 0
            res["truncated"] = len(folders) + len(rows) > limit or ftotal > len(folders)
            res["items"] = folders + self._merge_dups(c, [self._item(r) for r in rows[:limit - len(folders)]], res)
            res["total"] = ftotal + total
            if ftotal:
                res["folders"] = ftotal
            self._attach_tags(res["items"])
            res["took"] = round(_now() - t0, 3)
            return res

        seen_chars = []
        for g in ([] if rx else groups):
            if g["neg"]:
                continue
            for a in g["alts"]:
                for ch in a:
                    if is_cjk(ch) and ch not in seen_chars:
                        seen_chars.append(ch)
        res["variants"] = [self.norm.group_info(ch) for ch in seen_chars[:24]]
        Q = self._query(words if rx else groups, level, fz, rx=rx)
        pos, neg = Q.pos, Q.neg
        res["fuzzy_terms"] = [{"term": a, "chars": ft.m, "errors": ft.maxd} for a, ft in Q.fuzzy.items()]
        if not pos:
            res["took"] = round(_now() - t0, 3)
            res["total"] = 0
            return res
        found = OrderedDict()
        # 幾個詞時，每個詞在文件名、所在文件夾名、全文裡任一處出現即可（跨欄位的「且」），見 _cross_files
        multi = len(Q.pos) >= 2 and not rx
        per = None
        if scope in ("all", "name") and not cross and not rx:
            per = self.names.group_candidates(Q.pgroups, Q.fuzzy)
        loc = None
        if (multi or Q.neg) and scope in ("all", "name"):
            loc = self._loc_matcher(c, Q, [d for _, d in per[0]] if per is not None else None)
        # ---- 文件名（先在常駐內存的歸一化名稱表裡預篩，再用正則覆核）
        dcand = None
        if scope in ("all", "name"):
            cand = None
            if per is not None:
                fs = ds = None
                for fks, dps in per[0]:
                    fs = fks if fs is None else fs & fks
                    ds = dps if ds is None else ds & dps
                cand = (set(per[1][k] for k in fs), ds)
            if cand is None:
                sql = "SELECT %s FROM files f %s" % (cols, ("WHERE " + " AND ".join(where)) if where else "")
                rows = c.execute(sql, args)
            else:
                fcand, dcand = cand
                rows = self._name_rows(c, cols, where, args, fcand, sort, rev, limit, res)
            for r in rows:
                info = {}
                spans = self._match_all(r["name"], pos, neg, cap=50, info=info)
                if spans is not None:
                    it = self._item(r)
                    it["name_segs"] = self.segs(r["name"], spans, Q)
                    it["score"] = 1000 + (100 - min(len(r["name"]), 100)) - 1000 * (1 - info["sim"])
                    it["hits"] = 0
                    if Q.fuzzy:
                        it["sim"] = round(info["sim"], 3)
                    found[r["id"]] = it
        # ---- 文件夾名
        if scope in ("all", "name") and (want_folders or not types_set) and not p.get("kind") and \
                not p.get("tag") and not qf and \
                p.get("starred") not in ("1", 1, True, "true"):
            dunion = set().union(*[d for _, d in per[0]]) if per is not None and multi else None
            for it in self._match_folders(c, p, Q, dcand, loc if multi else None, dunion):
                found[it["id"]] = it
        # ---- 全文
        budget = float(p.get("budget") or 6.0)

        def stop():
            return _now() - t0 > budget or bool(gen and self.search_gen != gen)
        full = sort == "hits"       # 按命中數：候選全部覆核（有時間上限），命中數不封頂在 3000；片段等排完序再取
        hcap = self.HITS_CAP if full else 3000
        if scope in ("all", "content"):
            fts_pos = []
            for g in ([] if rx else groups):
                if g["neg"]:
                    continue
                phs = [self.wild_fts(a) if is_wild(g, a) else self.fts_phrase(a) for a in g["alts"]]
                if any(ph is None for ph in phs):
                    continue        # 純標點，FTS 無法表達，交由正則覆核
                fts_pos.append("(" + " OR ".join(phs) + ")")
            fts_q = " AND ".join(fts_pos)
            if fts_q and level == "full":
                for g in groups:
                    if g["neg"]:
                        phs = [self.fts_phrase(a) for a in g["alts"] if not is_wild(g, a)]
                        phs = [x for x in phs if x]
                        if phs:
                            fts_q += " NOT (" + " OR ".join(phs) + ")"
            cand = None
            if rx:
                fts_q = self.regex_fts(words)
            if (rx or any(is_wild(g, a) for g in groups if not g["neg"] for a in g["alts"])) and not Q.fuzzy:
                if not fts_q:                     # 沒有一定出現的字可預篩：逐個文件掃（有時間上限）
                    cand = c.execute("SELECT %s FROM files f WHERE f.status=1 %s ORDER BY %s LIMIT 20000" % (
                        cols, (" AND " + " AND ".join(where)) if where else "",
                        self._order_sql(sort, rev) if sort == "size" else self._order_sql("mtime", rev and sort == "mtime")), args).fetchall()
            if cand is not None:
                pass
            elif Q.fuzzy:
                cand = self._fuzzy_candidates(c, Q, cols, where, args)
            elif fts_q:
                if sort in ("mtime", "size"):        # 按時間、大小：先覆核排在前面的，覆核夠一頁時就是真正的前一頁
                    sql = ("SELECT %s FROM fts JOIN files f ON f.id=fts.rowid WHERE fts MATCH ? %s ORDER BY %s LIMIT 20000") % (
                        cols, (" AND " + " AND ".join(where)) if where else "", self._order_sql(sort, rev))
                else:
                    sql = ("SELECT %s, bm25(fts) AS rank FROM fts JOIN files f ON f.id=fts.rowid "
                           "WHERE fts MATCH ? %s ORDER BY rank LIMIT 20000") % (
                        cols, (" AND " + " AND ".join(where)) if where else "")
                try:
                    cand = c.execute(sql, [fts_q] + args).fetchall()
                except sqlite3.OperationalError as e:
                    self.log("fts error %s: %s" % (fts_q, e))
                    cand = []
            if cand is not None:
                cand = self._order_cand(cand, sort, rev)
                verified = 0
                n = len(cand)
                prox = sort == "relevance" and len(pos) >= 2
                for i, r in enumerate(cand):
                    if (verified >= limit and not full) or _now() - t0 > budget:
                        res["truncated"] = True
                        break
                    if gen and self.search_gen != gen:
                        res["truncated"] = res["superseded"] = True     # 用戶已輸入新的檢索詞
                        break
                    text = self.get_text(r["id"])
                    if text is None:
                        continue
                    info = {}
                    spans = self._match_all(text, pos, neg, cap=hcap, info=info, stop=stop if Q.fuzzy else None)
                    if spans is None:
                        continue
                    verified += 1
                    it = found.get(r["id"])
                    if it is None:
                        it = self._item(r)
                        it["score"] = 0
                        found[r["id"]] = it
                    if full:
                        it["hits"], it["capped"], it["_later"] = len(spans), len(spans) >= hcap, True
                    else:
                        self._attach_snippets(it, text, spans, Q, info.get("groups"))
                    rk = (n - i) / float(max(n, 1))           # 在 bm25 次序裡的位置
                    if prox:        # 幾個詞：挨得近的（同一句裡）排前面，與 bm25 各佔一半
                        rk = (rk + 1.0 / (1.0 + min_window(info["groups"]) / self.NEAR_SPAN)) / 2
                    if Q.fuzzy:
                        it["score"] += 100.0 * rk + 400.0 * info["sim"]
                        it["sim"] = max(it.get("sim") or 0, round(info["sim"], 3))
                    else:
                        it["score"] += 500.0 * rk
                res["candidates"] = n
        # ---- 跨欄位：詞分在文件名、文件夾名、全文裡的
        if multi and scope in ("all", "name"):
            # 按相關度時只補到一頁；按其他排序時，跨欄位的也要按同一次序覆核夠一頁，合起來才是真正的前一頁
            room = max(0, limit - len(found)) if sort == "relevance" else 1 << 30 if full else limit
            if self._cross_files(c, Q, per, loc, scope, cols, where, args, found, room, stop, sort, rev, hcap):
                res["truncated"] = True
        items = list(found.values())
        if Q.neg and loc is not None:
            items = self._neg_filter(items, Q, loc, scope)
        self._sort_items(items, sort, rev)
        if len(items) > limit:
            items = items[:limit]
            res["truncated"] = True
        items = self._merge_dups(c, items, res)
        for it in items:
            if it.pop("_later", False):
                self._late_snippets(it, Q)
            for d in it.get("dups") or ():
                d.pop("_later", None)
        res["items"] = items
        res["total"] = len(items)
        res["hits"] = sum(x.get("hits") or 0 for x in items)
        self._attach_tags(items + [d for it in items for d in it.get("dups") or []])
        res["took"] = round(_now() - t0, 3)
        return res

    SORTS = ("relevance", "hits", "mtime", "name", "size")
    HITS_CAP = 100000           # 按命中數排序時每個文件最多數到這麼多處
    NEAR_SPAN = 30.0            # 鄰近：幾個詞相距 0 字得滿分，30 字得一半，300 字不到一成

    def _sort_param(self, p):
        """(排序, 是否反向)。反向：命中數從少到多、修改時間從舊到新、文件名倒序、大小從小到大；相關度不反向。"""
        sort = p.get("sort") or "relevance"
        rev = p.get("rev") in ("1", 1, True, "true")
        if sort == "mtime_asc":                    # 舊寫法
            sort, rev = "mtime", not rev
        if sort not in self.SORTS:
            sort = "relevance"
        return sort, rev and sort != "relevance"

    @staticmethod
    def _order_sql(sort, rev):
        """SQL 裡的次序。按文件名時只是粗排（分頁用），準確次序在 Python 裡按 coll.key 排。"""
        if sort in ("mtime", "size"):
            return "f.%s %s, f.id" % (sort, "ASC" if rev else "DESC")
        if sort == "name":
            return "f.name COLLATE NOCASE " + ("DESC" if rev else "ASC")
        return "length(f.name), f.id"

    def _order_cand(self, rows, sort, rev):
        """全文候選按排序鍵排列，先覆核到的就是排在前面的；相關度、命中數時保持原序（bm25）。"""
        if sort == "name":
            key = self.coll.key
            rows.sort(key=lambda r: key(r["name"]), reverse=rev)
        elif sort in ("mtime", "size"):
            rows.sort(key=lambda r: r[sort] or 0, reverse=not rev)
        return rows

    def _sort_items(self, items, sort, rev):
        """結果排序。同值時按相關度；按文件名時文件夾在前（反向也一樣）。"""
        items.sort(key=lambda x: -x["score"])
        if sort == "name":
            key = self.coll.key
            items.sort(key=lambda x: key(x["name"]), reverse=rev)
            items.sort(key=lambda x: not x.get("folder"))
        elif sort == "hits":
            items.sort(key=lambda x: x.get("hits") or 0, reverse=not rev)
        elif sort in ("mtime", "size"):
            items.sort(key=lambda x: x[sort] or 0, reverse=not rev)

    def _late_snippets(self, it, Q):
        """按命中數排序時只數了命中，排進這一頁的才取片段（命中數保留全數）。"""
        text = self.get_text(it["id"])
        info = {}
        spans = self._match_all(text, Q.pos, Q.neg, info=info) if text is not None else None
        if spans:
            hits, capped = it["hits"], it["capped"]
            self._attach_snippets(it, text, spans, Q, info.get("groups"))
            it["hits"], it["capped"] = hits, capped

    @staticmethod
    def folder_id(path):
        return -(zlib.crc32(path.encode("utf-8")) & 0x7FFFFFFF) - 1

    def _folder_stats(self, c, p):
        """由文件表彙總出各文件夾（含子孫）的文件數、大小、最近修改時間。"""
        where, args = [], []
        if p.get("root"):
            where.append("f.root_id=?")
            args.append(int(p["root"]))
        if p.get("dir"):
            d = p["dir"].rstrip("/")
            where.append("(f.dir=? OR (f.dir>=? AND f.dir<?))")
            args += [d, d + "/", d + "0"]
        roots = dict((r[0], r[1]) for r in c.execute("SELECT id, path FROM roots"))
        agg = {}
        sql = "SELECT f.root_id, f.dir, COUNT(*), SUM(f.size), MAX(f.mtime) FROM files f %s GROUP BY f.root_id, f.dir" % (
            ("WHERE " + " AND ".join(where)) if where else "")
        for rid, d, n, sz, mt in c.execute(sql, args):
            rp = roots.get(rid)
            if not rp or not d:
                continue
            path = d
            while True:
                a = agg.get(path)
                if a is None:
                    a = agg[path] = [rid, 0, 0, 0]
                a[1] += n
                a[2] += sz or 0
                a[3] = max(a[3], mt or 0)
                if len(path) <= len(rp):
                    break
                path = os.path.dirname(path)
        stop = set(roots.values())
        if p.get("dir"):
            stop.add(p["dir"].rstrip("/"))
        return agg, stop

    @staticmethod
    def _grp_hit(text, rxs):
        """一組（幾個選項之一）在 text 裡有沒有命中。"""
        for rx in rxs:
            if isinstance(rx, FuzzyTerm):
                for _ in rx.finditer(text, 1, {}, None):
                    return True
                continue
            for m in rx.finditer(text):
                if m.end() > m.start():
                    return True
        return False

    @staticmethod
    def _group_hits(text, pos, cap=50, stop=None):
        """各正向組在 text 裡的命中：[(區間列表, 最佳相似度)]，沒有命中的組為 ([], 0)。"""
        out, ctx = [], {}
        for rxs in pos:
            spans, best = [], 0.0
            for rx in rxs:
                if isinstance(rx, FuzzyTerm):
                    for a, b, d in rx.finditer(text, cap, ctx, stop):
                        spans.append((a, b))
                        best = max(best, 1.0 - float(d) / rx.m)
                    continue
                for m in rx.finditer(text):
                    if m.end() > m.start():
                        spans.append((m.start(), m.end()))
                        best = 1.0
                        if len(spans) >= cap:
                            break
            out.append((spans, best))
        return out

    @staticmethod
    def _merge_spans(spans):
        out = []
        for s, e in sorted(spans):
            if out and s <= out[-1][1]:
                if e > out[-1][1]:
                    out[-1] = (out[-1][0], e)
            else:
                out.append((s, e))
        return out

    def _attach_snippets(self, it, text, spans, Q, groups=None, cap=3000):
        it["hits"] = len(spans)
        it["capped"] = len(spans) >= cap
        it["snippets"] = self._snippets(text, spans, Q, groups=groups)
        u16 = u16_mapper(text)
        if u16:
            for sn in it["snippets"]:
                sn["pos"] = u16(sn["pos"])
                for sg in sn["segs"]:
                    if len(sg) > 2:
                        sg[2], sg[3] = u16(sg[2]), u16(sg[3])

    def _loc_matcher(self, c, Q, per_dirs=None):
        """文件夾路徑 → (它和上層文件夾〔資料庫根以下〕名稱裡命中的正向組號, 是否命中排除詞, 命中的文件夾路徑)，
        按路徑緩存。per_dirs：各組名稱預篩出的文件夾集合（必要條件）；None 時逐個覆核。"""
        roots = set(r[0] for r in c.execute("SELECT path FROM roots"))
        memo, none = {}, (frozenset(), False, ())
        allg = range(len(Q.pos))

        def loc(d):
            r = memo.get(d)
            if r is not None:
                return r
            if not d or d in roots:
                r = none
            else:
                up = os.path.dirname(d)
                pr = loc(up) if up != d else none
                b = os.path.basename(d)
                own = frozenset(i for i in allg if (per_dirs is None or d in per_dirs[i]) and self._grp_hit(b, Q.pos[i]))
                ng = pr[1] or any(self._grp_hit(b, rxs) for rxs in Q.neg)
                r = (pr[0] | own, ng, pr[2] + ((d,) if own else ()))
            memo[d] = r
            return r
        return loc

    def _content_ids(self, c, Q, i, memo):
        """第 i 個正向組的全文預篩：可能含這個詞的文件 id 集合（必要條件，不會漏）；無法預篩時為 None。"""
        if i in memo:
            return memo[i]
        g, ids = Q.pgroups[i], set()
        try:
            for a in g["alts"]:
                if a in Q.fuzzy:
                    rules = self.fts_fuzzy(Q.fuzzy[a])
                else:
                    ph = self.wild_fts(a) if is_wild(g, a) else self.fts_phrase(a)
                    rules = [([ph], 1)] if ph else []
                if not rules:
                    ids = None
                    break
                cur = None
                for phs, need in rules:
                    sub = " UNION ALL ".join(["SELECT rowid AS id FROM fts WHERE fts MATCH ?"] * len(phs))
                    got = set(r[0] for r in c.execute(
                        "SELECT id FROM (%s) GROUP BY id HAVING COUNT(*) >= ?" % sub, phs + [need]))
                    cur = got if cur is None else cur & got
                ids |= cur
        except sqlite3.OperationalError as e:
            self.log("fts error (cross): %s" % e)
            ids = None
        memo[i] = ids
        return ids

    def _rows_by_id(self, c, cols, where, args, ids):
        out = {}
        ids = list(ids)
        for k in range(0, len(ids), 900):
            chunk = ids[k:k + 900]
            for r in c.execute("SELECT %s FROM files f WHERE f.id IN (%s)%s" % (
                    cols, ",".join("?" * len(chunk)), (" AND " + " AND ".join(where)) if where else ""), chunk + args):
                out[r["id"]] = r
        return out

    def _cross_files(self, c, Q, per, loc, scope, cols, where, args, found, room, stop,
                     sort="relevance", rev=False, hcap=3000):
        """跨欄位的「且」：每個詞在文件名、所在文件夾（資料庫根以下）的名稱或全文（範圍含全文時）裡出現即可，
        但至少一個詞要在文件名或全文裡——只在文件夾名裡出現的，由那個文件夾本身作為結果。
        只補 found 裡沒有的（全在文件名裡、全在全文裡的已由前面找出）。要讀全文覆核的至多 room 個；
        因時間或數量沒看完時返回 True。"""
        n = len(Q.pos)
        full = frozenset(range(n))
        with_text = scope == "all"
        if per is not None:
            gks, ids, fdirs = [x for x, _ in per[0]], per[1], per[2]
            dirset = frozenset(fdirs)
        else:
            gks = None                                     # 不能預篩：每個文件名都要覆核
            ids, fdirs, dirset = self.names.snapshot()
        hot = set(d for d in dirset if loc(d)[0])          # 所在文件夾（或上層）名稱裡有詞的
        if not hot and (not with_text or (gks is not None and not any(gks))):
            return False        # 文件夾名裡沒有詞：只查名稱時湊不齊；文件名裡也沒有時，剩下的只能全在全文裡（前面已查）
        cmemo = {}

        def content_maybe(fid, R):
            for j in R:
                s = self._content_ids(c, Q, j, cmemo)
                if s is not None and fid not in s:
                    return False
            return True
        # ① 初篩：只用預篩集合和文件夾，不碰數據庫
        if gks is None:
            ks = range(len(ids))
        else:
            ks = set().union(*gks)
            if hot:
                ks.update(k for k, d in enumerate(fdirs) if d in hot)
        cands = []
        for k in ks:
            fid = ids[k]
            if fid in found:
                continue
            lg = loc(fdirs[k])
            if lg[1]:
                continue                                   # 所在文件夾名含排除詞
            npre = full if gks is None else frozenset(i for i in range(n) if k in gks[i])
            R = full - npre - lg[0]
            if R and not with_text:
                continue
            if not R and not npre:
                continue
            if R and not content_maybe(fid, R):
                continue
            cands.append(fid)
        if not cands:
            return False
        # ② 取出記錄，覆核文件名
        rows = self._rows_by_id(c, cols, where, args, cands)
        text_q = []
        for fid in cands:
            r = rows.get(fid)
            if r is None:
                continue
            name = r["name"]
            if Q.neg and any(self._grp_hit(name, rxs) for rxs in Q.neg):
                continue
            gh = self._group_hits(name, Q.pos, cap=50)
            sn = frozenset(i for i in range(n) if gh[i][0])
            lg = loc(r["dir"])
            R = full - sn - lg[0]
            if not R:
                if not sn:
                    continue
                it = self._item(r)
                it["name_segs"] = self.segs(name, self._merge_spans([x for i in sn for x in gh[i][0]]), Q)
                sim = min(gh[i][1] for i in sn)
                it["score"] = 600 + (100 - min(len(name), 100)) - 1000 * (1 - sim)
                it["hits"] = 0
                if Q.fuzzy:
                    it["sim"] = round(sim, 3)
                if lg[2]:
                    it["dir_hits"] = list(lg[2])
                found[fid] = it
            elif with_text and content_maybe(fid, R):
                text_q.append((len(sn), r["mtime"] or 0, r, gh, sn, lg, R))
        # ③ 讀全文覆核：文件名裡詞多的、新的先看；按時間、大小、文件名排序時按那個次序看
        text_q.sort(key=lambda x: (-x[0], -x[1]))
        if sort in ("mtime", "size"):
            text_q.sort(key=lambda x: x[2][sort] or 0, reverse=not rev)
        elif sort == "name":
            key = self.coll.key
            text_q.sort(key=lambda x: key(x[2]["name"]), reverse=rev)
        verified = 0
        for _, _, r, gh, sn, lg, R in text_q:
            if verified >= room or stop():
                return True
            text = self.get_text(r["id"])
            if text is None:
                continue
            if Q.neg and any(self._grp_hit(text, rxs) for rxs in Q.neg):
                continue
            th = self._group_hits(text, Q.pos, cap=hcap, stop=stop if Q.fuzzy else None)
            if any(not th[j][0] for j in R):
                continue
            verified += 1
            it = self._item(r)
            if sn:
                it["name_segs"] = self.segs(r["name"], self._merge_spans([x for i in sn for x in gh[i][0]]), Q)
            spans = self._merge_spans([x for sp, _ in th for x in sp])
            self._attach_snippets(it, text, spans, Q, [sorted(a for a, _ in sp) for sp, _ in th if sp], cap=hcap)
            sim = min([th[j][1] for j in R] + [gh[i][1] for i in sn])
            it["score"] = 100 + 300.0 * len(sn) / n - (300 * (1 - sim) if Q.fuzzy else 0)
            if Q.fuzzy:
                it["sim"] = round(sim, 3)
            if lg[2]:
                it["dir_hits"] = list(lg[2])
            found[r["id"]] = it
        return False

    def _neg_filter(self, items, Q, loc, scope):
        """排除詞：在名稱、所在文件夾名（資料庫根以下）裡出現的都去掉；範圍含全文時，
        只按名稱找到、未讀過全文的文件，全文裡出現排除詞的也去掉。"""
        c, nfts, out = self.conn(), None, []
        for it in items:
            if any(self._grp_hit(it["name"], rxs) for rxs in Q.neg) or loc(it["dir"])[1]:
                continue
            if scope == "all" and not it.get("folder") and "snippets" not in it:
                if nfts is None:
                    nfts = set()
                    for g in Q.groups:
                        if not g["neg"]:
                            continue
                        for a in g["alts"]:
                            ph = self.wild_fts(a) if is_wild(g, a) else self.fts_phrase(a)
                            if ph:
                                try:
                                    nfts.update(r[0] for r in c.execute("SELECT rowid FROM fts WHERE fts MATCH ?", (ph,)))
                                except sqlite3.OperationalError:
                                    pass
                if it["id"] in nfts:
                    text = self.get_text(it["id"])
                    if text is not None and any(self._grp_hit(text, rxs) for rxs in Q.neg):
                        continue
            out.append(it)
        return out

    def _match_folders(self, c, p, Q, dcand=None, loc=None, dunion=None):
        """名稱匹配的文件夾。loc 給出時（幾個詞）：每個詞在這個文件夾或其上層文件夾的名稱裡出現即可，
        但至少一個詞在它自己的名稱裡；dunion 是這時的候選（任一詞的預篩）。"""
        if loc is not None:
            dcand = dunion
        self.names.ensure()
        roots = [(r[0], r[1]) for r in c.execute("SELECT id, path FROM roots")]
        fdir = p["dir"].rstrip("/") if p.get("dir") else None
        froot = int(p["root"]) if p.get("root") else None
        sids, sdirs = self.scope_set(p)
        if sids and not sdirs:
            return []                       # 範圍只有文件，沒有文件夾可列
        out = []
        for path in (sorted(dcand) if dcand is not None else self.names.d_paths):
            if fdir and not path.startswith(fdir + "/"):
                continue
            if sdirs and not any(path.startswith(d + "/") for d in sdirs):
                continue
            rid = self.root_for(path, roots)
            if rid is None or (froot and rid != froot):
                continue
            name = os.path.basename(path)
            dhits = None
            if loc is None:
                info = {}
                spans = self._match_all(name, Q.pos, Q.neg, cap=50, info=info)
                if spans is None:
                    continue
                sim, strict = info["sim"], True
            else:
                if any(self._grp_hit(name, rxs) for rxs in Q.neg):
                    continue
                gh = self._group_hits(name, Q.pos, cap=50)
                own = [i for i, (sp, _) in enumerate(gh) if sp]
                if not own:
                    continue
                up = loc(os.path.dirname(path))
                if up[1] or len(up[0].union(own)) < len(Q.pos):
                    continue
                spans = self._merge_spans([x for i in own for x in gh[i][0]])
                sim, strict = min(gh[i][1] for i in own), len(own) == len(Q.pos)
                dhits = up[2]
            n, sz, mt = c.execute("SELECT COUNT(*), SUM(size), MAX(mtime) FROM files WHERE dir=? OR (dir>=? AND dir<?)",
                                  (path, path + "/", path + "0")).fetchone()
            if not n:
                continue
            dp = self.names.d_paths                    # 已排序：用二分找出直屬子文件夾數
            lo, hi = bisect.bisect_left(dp, path + "/"), bisect.bisect_left(dp, path + "0")
            subs = sum(1 for x in dp[lo:hi] if "/" not in x[len(path) + 1:])
            out.append({"id": self.folder_id(path), "folder": True, "kind": "folder", "ext": "",
                        "name": name, "dir": os.path.dirname(path), "path": path, "root": rid, "subs": subs,
                        "count": n, "size": sz or 0, "mtime": mt or 0, "starred": False, "status": 0,
                        "pages": 0, "chars": 0, "note": False, "hits": 0,
                        "name_segs": self.segs(name, spans, Q),
                        "score": (2000 if strict else 800) + (100 - min(len(name), 100)) - 1000 * (1 - sim)})
            if dhits:
                out[-1]["dir_hits"] = list(dhits)
            if Q.fuzzy:
                out[-1]["sim"] = round(sim, 3)
            if len(out) >= 300:
                break
        return out

    def _all_folder_stats(self):
        """每個文件夾（連同子文件夾）的 [文件數, 總大小, 最近修改, 直屬子文件夾數]：一次 GROUP BY，再向上累加。"""
        c = self.conn()
        roots = set(r[0] for r in c.execute("SELECT path FROM roots"))
        agg = {}
        for d, n, sz, mt in c.execute("SELECT dir, COUNT(*), SUM(size), MAX(mtime) FROM files GROUP BY dir"):
            p = d
            while p and p not in roots:
                a = agg.get(p)
                if a is None:
                    agg[p] = [n, sz or 0, mt or 0, 0]
                else:
                    a[0] += n
                    a[1] += sz or 0
                    a[2] = max(a[2], mt or 0)
                q = os.path.dirname(p)
                if q == p:
                    break
                p = q
        for p in agg:
            a = agg.get(os.path.dirname(p))
            if a is not None:
                a[3] += 1
        return agg

    def _list_folders(self, c, p, sort, rev, limit):
        """沒有檢索詞、類型選了「文件夾」：按篩選（資料庫、文件夾、範圍）列出文件夾 → (條目, 總數)。"""
        agg = self.cached("folder_stats", self._all_folder_stats)
        roots = [(r[0], r[1]) for r in c.execute("SELECT id, path FROM roots")]
        fdir = p["dir"].rstrip("/") if p.get("dir") else None
        froot = int(p["root"]) if p.get("root") else None
        sids, sdirs = self.scope_set(p)
        if sids and not sdirs:
            return [], 0
        rows = []
        for path, a in agg.items():
            if fdir and not path.startswith(fdir + "/"):
                continue
            if sdirs and not any(path.startswith(d + "/") for d in sdirs):
                continue
            rid = self.root_for(path, roots)
            if rid is None or (froot and rid != froot):
                continue
            rows.append((path, rid, a))
        key = self.coll.key
        if sort == "name":
            rows.sort(key=lambda x: key(os.path.basename(x[0])), reverse=rev)
        elif sort == "size":
            rows.sort(key=lambda x: x[2][1], reverse=not rev)
        else:
            rows.sort(key=lambda x: x[2][2], reverse=not (rev and sort == "mtime"))
        out = [{"id": self.folder_id(path), "folder": True, "kind": "folder", "ext": "",
                "name": os.path.basename(path), "dir": os.path.dirname(path), "path": path, "root": rid,
                "subs": a[3], "count": a[0], "size": a[1], "mtime": a[2], "starred": False, "status": 0,
                "pages": 0, "chars": 0, "note": False, "hits": 0, "score": 0}
               for path, rid, a in rows[:limit]]
        return out, len(rows)

    TREE_BUDGET = 1200        # 文件夾預覽一次帶回的文件數上限；更深的文件夾展開時再載入

    # 「恢復默認設置」會重置的項；自定義異體字與排除列表另行勾選
    RESETTABLE = ("cross_punct", "rescan_minutes", "watch", "skip_projects", "code_fulltext", "mode", "scope",
                  "sort", "collation", "sidebar_w", "list_w", "folder_view", "fuzzy", "fuzzy_sim",
                  "reader_size", "find_fuzzy", "find_sim", "history_on", "merge_dups", "regex", "sort_rev")

    def reset_settings(self, variants=False, excludes=False):
        keys = list(self.RESETTABLE) + (["custom_variants"] if variants else []) + (["excludes"] if excludes else [])
        before = dict((k, self.setting(k)) for k in keys)
        c = self.conn()
        c.executemany("DELETE FROM settings WHERE key=?", [(k,) for k in keys])
        c.commit()
        self._cfg()
        changed = set(k for k in keys if self.setting(k) != before[k])
        if "custom_variants" in changed:
            self.reload_normalizer()
        if "watch" in changed:
            self.update_watcher()
        if "collation" in changed:
            self.set_collation(self.setting("collation"))
        if changed & {"excludes", "skip_projects", "code_fulltext"}:
            self.enqueue(("scan", None))
        return sorted(changed)

    def set_collation(self, name):
        self.coll = Collator(name or system_collation())

    def _name_matcher(self, q, level, fz=None, rx=False):
        """返回 match(name) -> segs 或 None；q 為空（或正則寫錯）時返回 None。"""
        try:
            Q = self._query(q or "", level, fz, rx=rx)
        except UserError:
            return None
        if not Q.groups or not Q.pos:
            return None

        def match(name):
            spans = self._match_all(name, Q.pos, Q.neg, cap=50)
            return self.segs(name, spans, Q) if spans is not None else None
        match.Q = Q
        return match

    def _dir_files(self, c, dirs, limit=None):
        """取若干文件夾的直接文件，按文件夾、自然序排好。"""
        rows = []
        dirs = list(dirs)
        for i in range(0, len(dirs), 500):
            chunk = dirs[i:i + 500]
            rows += c.execute("SELECT * FROM files WHERE dir IN (%s)" % ",".join("?" * len(chunk)), chunk).fetchall()
        key = self.coll.key
        rows.sort(key=lambda r: (r["dir"], key(r["name"])))
        if limit is not None:
            rows = rows[:limit]
        return [self._item(r) for r in rows]

    def folder(self, path, q="", level="full", fz=None, rx=False):
        """文件夾預覽：整棵子樹的文件夾結構（每層附遞歸統計），文件淺層優先帶回；名稱命中檢索詞的標出。"""
        path = os.path.realpath(path).rstrip("/")
        c = self.conn()
        roots = c.execute("SELECT id, path FROM roots").fetchall()
        rid = self.root_for(path, roots)
        if rid is None:
            raise UserError("文件夾不在資料庫中")
        agg, _ = self._folder_stats(c, {"dir": path})
        me = agg.get(path, [rid, 0, 0, 0])
        direct = dict(c.execute("SELECT dir, COUNT(*) FROM files WHERE dir=? OR (dir>=? AND dir<?) GROUP BY dir",
                                (path, path + "/", path + "0")).fetchall())
        key = self.coll.key
        children = defaultdict(list)
        for d in agg:
            if d != path and d.startswith(path + "/"):
                children[os.path.dirname(d)].append(d)
        for k in children:
            children[k].sort(key=lambda x: key(os.path.basename(x)))
        # 廣度優先：淺層的文件先帶回，總數不超過 TREE_BUDGET
        order, i = [path], 0
        while i < len(order):
            order.extend(children.get(order[i], []))
            i += 1
        loaded, budget = set(), self.TREE_BUDGET
        for d in order:
            n = direct.get(d, 0)
            if n > budget:
                break
            loaded.add(d)
            budget -= n
        files = self._dir_files(c, loaded)
        partial_root = path not in loaded
        if partial_root:                       # 本層文件就超過上限：只帶前一部分
            files = self._dir_files(c, [path], limit=self.TREE_BUDGET)
        match = self._name_matcher(q, level, fz, rx)
        nmatch = 0
        if match:
            have = set(f["id"] for f in files)
            # 未帶回的深層文件裡也找命中（用常駐內存的名稱表預篩）
            cand = self.names.candidates(match.Q.groups, match.Q.fuzzy)
            extra = []
            if cand is not None:
                ids = [i for i in cand[0] if i not in have]
                for j in range(0, len(ids), 900):
                    chunk = ids[j:j + 900]
                    extra += c.execute("SELECT * FROM files WHERE id IN (%s) AND (dir=? OR (dir>=? AND dir<?))"
                                       % ",".join("?" * len(chunk)), chunk + [path, path + "/", path + "0"]).fetchall()
            extra = [self._item(r) for r in extra[:500]]
            extra.sort(key=lambda f: (f["dir"], key(f["name"])))
            files += extra
            for f in files:
                sg = match(f["name"])
                if sg:
                    f["segs"] = sg
                    nmatch += 1
        self._attach_tags(files)
        dirs = []
        for d in order[1:]:
            rid2, n, sz, mt = agg[d]
            item = {"path": d, "name": os.path.basename(d), "parent": os.path.dirname(d), "count": n,
                    "size": sz, "mtime": mt, "direct": direct.get(d, 0), "subs": len(children.get(d, [])),
                    "loaded": d in loaded}
            if match:
                sg = match(item["name"])
                if sg:
                    item["segs"] = sg
                    nmatch += 1
            dirs.append(item)
        kinds = dict(c.execute("SELECT kind, COUNT(*) FROM files WHERE dir=? OR (dir>=? AND dir<?) GROUP BY kind",
                               (path, path + "/", path + "0")).fetchall())
        return {"id": self.folder_id(path), "folder": True, "kind": "folder", "ext": "", "path": path,
                "name": os.path.basename(path), "dir": os.path.dirname(path), "root": rid,
                "count": me[1], "size": me[2], "mtime": me[3], "direct": direct.get(path, 0),
                "subs": len(children.get(path, [])), "dirs": dirs, "files": files, "kinds": kinds,
                "loaded": not partial_root, "matches": nmatch, "q": q or "",
                "exists": os.path.isdir(path), "tags": []}

    def folder_files(self, path, q="", level="full", fz=None, rx=False):
        """展開文件夾時補載它的直接文件。"""
        path = os.path.realpath(path).rstrip("/")
        c = self.conn()
        if self.root_for(path, c.execute("SELECT id, path FROM roots").fetchall()) is None:
            raise UserError("文件夾不在資料庫中")
        files = self._dir_files(c, [path], limit=5000)
        match = self._name_matcher(q, level, fz, rx)
        if match:
            for f in files:
                sg = match(f["name"])
                if sg:
                    f["segs"] = sg
        self._attach_tags(files)
        return {"path": path, "files": files}

    def thumbnail(self, fid, size=240):
        """QuickLook 縮略圖，緩存在 ~/Library/Caches/TongJian/thumbs/<桶>/<id>_<mtime>_<size>.jpg。"""
        r = self._row(fid)
        if not self.helper or not os.path.exists(r["path"]):
            return None
        bucket = os.path.join(self.thumb_dir, "%02x" % (fid % 256))
        name = "%d_%d_%d.jpg" % (fid, int(r["mtime"] or 0), size)
        out = os.path.join(bucket, name)
        if os.path.exists(out):
            try:
                os.utime(out, None)            # 記下最近使用時間，清理時按此淘汰
            except OSError:
                pass
            return out
        with self.thumb_sem:
            if os.path.exists(out):
                return out
            os.makedirs(bucket, exist_ok=True)
            tmp = out + ".tmp.jpg"
            try:
                pr = subprocess.run([self.helper, "thumb", r["path"], tmp, str(size)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40)
            except subprocess.TimeoutExpired:
                return None
            if pr.returncode != 0 or not os.path.exists(tmp):
                return None
            os.replace(tmp, out)
            # 同一文件的舊版本（文件改動前生成的）
            prefix = "%d_" % fid
            for fn in os.listdir(bucket):
                if fn.startswith(prefix) and fn != name:
                    try:
                        os.remove(os.path.join(bucket, fn))
                    except OSError:
                        pass
        return out

    def render_page(self, fid, page, width):
        """把 PDF 的一頁渲染成 JPEG（給很大的 PDF 逐頁預覽，免得 WebKit 整本載入）。不寫磁盤，只在內存裡留最近幾頁。"""
        self.last_use = _now()
        r = self._row(fid)
        if r["kind"] != "pdf" or not self.helper or not os.path.exists(r["path"]):
            return None
        width = max(400, min(3200, int(width) // 200 * 200 or 1400))
        key = (fid, int(r["mtime"] or 0), int(page), width)
        hit = self.page_cache.get(key)
        if hit is not None:
            return hit[0]
        bkey = (fid, int(r["mtime"] or 0), int(page))
        with self.page_sem:
            hit = self.page_cache.get(key)
            if hit is not None:
                return hit[0]
            # 有文字的頁：圖和逐字位置一次取（瀏覽器在圖載入後才要位置，那時已在緩存裡）
            both = r["status"] == 1 and self.box_cache.get(bkey) is None and bool(self._page_seg(fid, page)[1].strip())
            for cmd in (("page", "render") if both else ("render",)):
                try:
                    pr = subprocess.run([self.helper, cmd, r["path"], str(int(page)), str(width)],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40)
                except subprocess.TimeoutExpired:
                    raise UserError("渲染超時")
                if pr.returncode == 3:
                    raise UserError("頁碼超出範圍")
                if pr.returncode == 0 and pr.stdout:
                    break
            if pr.returncode != 0 or not pr.stdout:
                raise UserError("無法渲染這一頁：%s" % pr.stderr.decode("utf-8", "replace").strip())
            data = pr.stdout
            if cmd == "page":
                nl = data.find(b"\n")
                n = int(data[:nl]) if 0 < nl < 12 and data[:nl].isdigit() else -1
                if n <= 0 or nl + 1 + n > len(data):
                    raise UserError("無法渲染這一頁")
                js = data[nl + 1 + n:]
                data = data[nl + 1:nl + 1 + n]
                self.box_cache.put(bkey, js, len(js) + 64)
            self.page_cache.put(key, data, len(data))
            return data

    def _pdf_pages(self, r):
        """沒有文字層（或過大、抽取出錯）的 PDF 索引時沒記頁數：預覽時用輔助程序讀一下目錄補上，記進資料庫，只讀一次。
        有文字的 PDF 頁數來自分頁符，不走這裡。"""
        if not self.helper:
            return None
        try:
            pr = subprocess.run([self.helper, "count", r["path"]], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=20)
            n = int(pr.stdout.strip() or 0) if pr.returncode == 0 else 0
        except (subprocess.TimeoutExpired, ValueError, OSError):
            return None
        if n > 0:
            try:
                c = self.conn()
                c.execute("UPDATE files SET pages=? WHERE id=? AND mtime=? AND status=?",
                          (n, r["id"], r["mtime"], r["status"]))
                c.commit()
            except sqlite3.OperationalError:       # 正在索引、資料庫忙：這次照樣用，下次再記
                pass
        return n or None

    def _page_seg(self, fid, page):
        """全文裡第 page 頁的起點（碼位）和文字。"""
        text = self.get_text(fid)
        if not text:
            return 0, ""
        k, o0 = 1, 0
        while k < page:
            j = text.find("\f", o0)
            if j < 0:
                return 0, ""
            o0, k = j + 1, k + 1
        j = text.find("\f", o0)
        return o0, text[o0:j if j >= 0 else len(text)]

    DOC_VIEW_EXTS = ("docx", "dotx", "doc", "dot")

    def doc_view(self, fid):
        """Word 原件的版式模型（見 tj_docx）。模型與索引的文字逐字相同時才標註、互跳；
        文件改過而尚未重新掃描的，照樣顯示，但標記 stale。"""
        self.last_use = _now()
        r = self._row(fid)
        if r["ext"] not in self.DOC_VIEW_EXTS or not os.path.exists(r["path"]):
            raise UserError("這個文件不能顯示原件")
        try:
            if r["ext"] in ("doc", "dot"):
                text, model = tj_doc.parse(r["path"])[:2]   # textutil 轉出的 docx 用完即丟（.doc 的圖片它不保留）
            else:
                text, model = tj_docx.parse(r["path"])
        except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError, RuntimeError, subprocess.SubprocessError) as e:
            raise UserError("無法讀取這個 Word 文件：%s" % e)
        stored = self.get_text(fid) if r["status"] == 1 else None
        model["stale"] = stored != text
        if len(text) > 400000:                     # 幾百萬字的匯總文件：只排前四十萬字
            tj_docx.trim(model, 400000)
        conv = u16_mapper(text)
        if conv:
            tj_docx.remap(model, conv)
        model["id"] = fid
        return model

    def doc_media(self, fid, name):
        """Word 文件裡的圖片（只限 word/media/ 下的成員）。"""
        r = self._row(fid)
        if r["ext"] not in ("docx", "dotx") or not name.startswith("word/media/") or ".." in name:
            return None, None
        try:
            with zipfile.ZipFile(r["path"]) as z:
                data = z.read(name)
        except (KeyError, zipfile.BadZipFile, OSError):
            return None, None
        return data, mimetypes.guess_type(name)[0] or "application/octet-stream"

    def page_boxes(self, fid, page):
        """原件上的標註：這一頁文字層的逐字位置，對回全文。
        返回 {"o0": 本頁在全文中的起點, "boxes": [[x, y, w, h] 或 0, …]}，按 UTF-16 單位與全文一一對應（給瀏覽器用），
        坐標以頁面圖左上角為原點、萬分之一為單位。"""
        self.last_use = _now()
        r = self._row(fid)
        empty = {"o0": 0, "boxes": []}
        if r["kind"] != "pdf" or r["status"] != 1 or not self.helper or not os.path.exists(r["path"]):
            return empty
        text = self.get_text(fid)
        if not text:
            return empty
        k, o0 = 1, 0
        while k < page:
            j = text.find("\f", o0)
            if j < 0:
                return empty
            o0, k = j + 1, k + 1
        j = text.find("\f", o0)
        seg = text[o0:j if j >= 0 else len(text)]
        conv = u16_mapper(text)
        res = {"o0": conv(o0) if conv else o0, "boxes": []}
        if not seg.strip():
            return res
        key = (fid, int(r["mtime"] or 0), int(page))
        hit = self.box_cache.get(key)
        js = hit[0] if hit is not None else None
        if js is None:
            with self.page_sem:
                try:
                    pr = subprocess.run([self.helper, "boxes", r["path"], str(int(page))],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
                    js = pr.stdout if pr.returncode == 0 else b""
                except subprocess.TimeoutExpired:
                    js = b""
            self.box_cache.put(key, js, len(js) + 64)
        try:
            d = json.loads(js.decode("utf-8")) if js else {}
        except ValueError:
            d = {}
        boxes = align_boxes(seg, d.get("s") or "", d.get("b") or [])
        if conv:                                   # 擴展區漢字在瀏覽器裡佔兩個單位
            out = []
            for ch, b in zip(seg, boxes):
                out.append(b)
                if ord(ch) > 0xFFFF:
                    out.append(b)
            boxes = out
        res["boxes"] = boxes
        return res

    # ------------------------------------------------------------------ 重複文件
    # 「相同」：有全文的文件比抽出的文字（存庫的壓縮文字逐字節相同即文字相同）；其他文件比字節——
    # 先用快速指紋（大小 + 頭、中、尾各 64 KB）篩，移到廢紙簍之前再整個文件逐字節核對（dups_verify）。
    def _qhash(self, path, size):
        h = hashlib.sha1(str(size).encode("ascii"))
        with open(path, "rb") as f:
            for off in sorted(set((0, max(0, size // 2 - 32768), max(0, size - 65536)))):
                f.seek(off)
                h.update(f.read(65536))
        return h.digest()

    DUP_COLS = "f.id, f.status, f.chars, f.size, f.ext, f.mtime, length(ct.z)"   # length() 不讀出正文

    def _dup_keys(self, c, rows):
        """rows：(id, status, chars, size, ext, mtime, zlen) 的可迭代對象 → {id: 內容鍵}，只留有重複的。
        先按（字數, 壓縮後長度）或（大小, 擴展名）分桶，桶裡不止一個的才算指紋。"""
        by = defaultdict(list)
        for fid, status, chars, size, ext, mtime, zlen in rows:
            if status == 1 and zlen:
                by[("t", chars, zlen)].append((fid, int(mtime or 0), size, zlen))
            elif size and size >= 1024:
                by[("b", size, ext)].append((fid, int(mtime or 0), size, zlen))
        keys, cnt = {}, defaultdict(int)
        cache = self._dup_cache
        for k, lst in by.items():
            if len(lst) < 2:
                continue
            for fid, mtime, size, zlen in lst:
                ck = (fid, k[0], mtime, size, zlen)
                d = cache.get(ck)
                if d is None:
                    try:
                        if k[0] == "t":
                            z = c.execute("SELECT z FROM content WHERE id=?", (fid,)).fetchone()
                            d = hashlib.sha1(z[0]).digest() if z else None
                        else:
                            pr = c.execute("SELECT path FROM files WHERE id=?", (fid,)).fetchone()
                            d = self._qhash(pr[0], size) if pr else None
                    except (OSError, TypeError):
                        d = None
                    if d is None:
                        continue
                    cache[ck] = d
                    if len(cache) > 20000:
                        cache.pop(next(iter(cache)))
                keys[fid] = (k[0], d)
                cnt[(k[0], d)] += 1
        return dict((i, k) for i, k in keys.items() if cnt[k] > 1)

    def _merge_dups(self, c, items, res):
        """結果裡內容相同的文件合成一條：第一個（排序最前）留在列表裡，其餘放到它的 dups 裡。"""
        if self.setting("merge_dups") == "0":
            return items
        ids = [it["id"] for it in items if it["id"] > 0]
        if len(ids) < 2:
            return items
        rows = []
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            rows += c.execute("SELECT %s FROM files f LEFT JOIN content ct ON ct.id=f.id WHERE f.id IN (%s)"
                              % (self.DUP_COLS, ",".join("?" * len(chunk))), chunk).fetchall()
        keys = self._dup_keys(c, rows)
        if not keys:
            return items
        out, rep, merged = [], {}, 0
        for it in items:
            k = keys.get(it["id"])
            if k is None:
                out.append(it)
            elif k in rep:
                it.pop("snippets", None)
                rep[k].setdefault("dups", []).append(it)
                merged += 1
            else:
                it["dup_kind"] = k[0]
                rep[k] = it
                out.append(it)
        res["merged"] = merged
        return out

    def duplicates(self, p):
        """查重：整個資料庫（或當前篩選範圍）裡內容相同的文件，按可騰出的空間排序。"""
        self.last_use = _now()
        c = self.conn()
        where, args = self._filters(p)
        cur = c.cursor()
        cur.arraysize = 2000
        cur.execute("SELECT %s FROM files f LEFT JOIN content ct ON ct.id=f.id %s" % (
            self.DUP_COLS, ("WHERE " + " AND ".join(where)) if where else ""), args)
        keys = self._dup_keys(c, (r for b in iter(cur.fetchmany, []) for r in b))
        groups = defaultdict(list)
        for fid, k in keys.items():
            groups[k].append(fid)
        sizes, kl = {}, list(keys)
        for i in range(0, len(kl), 900):
            chunk = kl[i:i + 900]
            sizes.update(c.execute("SELECT id, size FROM files WHERE id IN (%s)" % ",".join("?" * len(chunk)), chunk))
        order = []
        for k, ids in groups.items():
            size = max(sizes.get(i) or 0 for i in ids)
            order.append((size * (len(ids) - 1), size, k, ids))
        order.sort(key=lambda g: -g[0])
        out = []
        cols = "f.id, f.root_id, f.name, f.dir, f.ext, f.kind, f.size, f.mtime, f.starred, f.status, f.pages, f.chars, f.note"
        for wasted, size, k, ids in order[:500]:          # 只為列出的組建條目
            items = [self._item(r) for r in c.execute("SELECT %s FROM files f WHERE f.id IN (%s)" % (
                cols, ",".join("?" * len(ids))), ids)]
            # 建議保留：不在「下載」裡的、文件名較完整的、較早的
            items.sort(key=lambda it: ("/Downloads/" in (it["dir"] + "/"), -len(it["name"]), it["mtime"] or 0))
            out.append({"kind": k[0], "items": items, "size": size, "wasted": wasted})
        self._attach_tags([it for g in out for it in g["items"]])
        return {"groups": out, "count": len(order), "wasted": sum(g[0] for g in order)}

    def dups_verify(self, ids):
        """移到廢紙簍之前：這幾個文件是否逐字節相同（有全文的再比一次文字）。"""
        c = self.conn()
        rows = c.execute("SELECT id, path, status FROM files WHERE id IN (%s)" % ",".join("?" * len(ids)), ids).fetchall()
        if len(rows) != len(ids):
            return {"same": False, "why": "有文件已不在資料庫裡"}
        digests, texts = set(), set()
        for fid, path, status in rows:
            if status == 1:
                z = c.execute("SELECT z FROM content WHERE id=?", (fid,)).fetchone()
                texts.add(hashlib.sha1(z[0]).hexdigest() if z else None)
            try:
                h = hashlib.sha1()
                with open(path, "rb") as f:
                    for blk in iter(lambda: f.read(1 << 20), b""):
                        h.update(blk)
                digests.add(h.hexdigest())
            except OSError:
                return {"same": False, "why": "有文件已不在原處"}
        return {"same": len(digests) == 1, "text_same": len(texts) == 1}

    # ------------------------------------------------------------------ 檢索歷史、保存的檢索
    def searches(self):
        c = self.conn()
        out = {"history": [], "saved": []}
        for r in c.execute("SELECT id, kind, name, q, params, ts, uses FROM searches ORDER BY ts DESC"):
            try:
                params = json.loads(r[4] or "{}")
            except ValueError:
                params = {}
            e = {"id": r[0], "kind": r[1], "name": r[2] or "", "q": r[3] or "", "params": params, "ts": r[5], "uses": r[6]}
            out["history" if r[1] == "h" else "saved"].append(e)
        out["saved"].sort(key=lambda e: e["name"])
        return out

    def add_search(self, kind, q, params, name=""):
        kind = "s" if kind == "s" else "h"
        q = (q or "").strip()[:500]
        pj = json.dumps(params or {}, ensure_ascii=False, sort_keys=True)[:8000]
        c = self.conn()
        if kind == "h":
            if self.setting("history_on") == "0" or not q:
                return
            r = c.execute("SELECT id FROM searches WHERE kind='h' AND q=? AND params=?", (q, pj)).fetchone()
            last = c.execute("SELECT id, q, ts FROM searches WHERE kind='h' ORDER BY ts DESC LIMIT 1").fetchone()
            if last and last[1] == q and _now() - last[2] < 300 and not (r and r[0] == last[0]):
                # 同一個詞剛剛又調了篩選、匹配方式：中途那條換成現在的，不一條條堆起來
                if r:
                    c.execute("DELETE FROM searches WHERE id=?", (last[0],))
                    c.execute("UPDATE searches SET ts=?, uses=uses+1 WHERE id=?", (_now(), r[0]))
                else:
                    c.execute("UPDATE searches SET params=?, ts=? WHERE id=?", (pj, _now(), last[0]))
            elif r:
                c.execute("UPDATE searches SET ts=?, uses=uses+1 WHERE id=?", (_now(), r[0]))
            else:
                c.execute("INSERT INTO searches(kind, name, q, params, ts, uses) VALUES('h', '', ?, ?, ?, 1)", (q, pj, _now()))
            c.execute("DELETE FROM searches WHERE kind='h' AND id NOT IN "
                      "(SELECT id FROM searches WHERE kind='h' ORDER BY ts DESC LIMIT 60)")
        else:
            c.execute("INSERT INTO searches(kind, name, q, params, ts, uses) VALUES('s', ?, ?, ?, ?, 0)",
                      ((name or q or "未命名").strip()[:80], q, pj, _now()))
        c.commit()

    def update_search(self, sid, name=None, q=None, params=None):
        c = self.conn()
        if name is not None:
            c.execute("UPDATE searches SET name=? WHERE id=?", (name.strip()[:80] or "未命名", sid))
        if q is not None:
            c.execute("UPDATE searches SET q=?, params=?, ts=? WHERE id=?",
                      (q.strip()[:500], json.dumps(params or {}, ensure_ascii=False, sort_keys=True)[:8000], _now(), sid))
        c.commit()

    def remove_search(self, sid=None, clear_history=False):
        c = self.conn()
        if clear_history:
            c.execute("DELETE FROM searches WHERE kind='h'")
        elif sid is not None:
            c.execute("DELETE FROM searches WHERE id=?", (sid,))
        c.commit()

    def _prune_thumbs(self):
        """刪掉已不在索引中的文件的縮略圖、文件改動前的舊縮略圖，總量超過上限時按最近使用時間淘汰。"""
        if not os.path.isdir(self.thumb_dir):
            return 0
        rc = sqlite3.connect(self.db_path, timeout=30)
        cur = dict((fid, int(mt or 0)) for fid, mt in rc.execute("SELECT id, mtime FROM files"))
        rc.close()
        keep, removed = [], 0
        for root, _dirs, files in os.walk(self.thumb_dir):
            for fn in files:
                p = os.path.join(root, fn)
                try:
                    fid, mt = fn.split("_")[:2]
                    stale = cur.get(int(fid)) != int(mt) or root == self.thumb_dir   # 根目錄下是舊版佈局
                except ValueError:
                    stale = True                 # 殘留的臨時文件等
                if stale:
                    try:
                        os.remove(p)
                        removed += 1
                    except OSError:
                        pass
                    continue
                try:
                    st = os.stat(p)
                    keep.append((st.st_mtime, st.st_size, p))
                except OSError:
                    pass
        total = sum(k[1] for k in keep)
        if total > THUMB_CACHE_MAX:
            for _mt, sz, p in sorted(keep):      # 最久沒用的先刪，刪到上限的 3/4
                if total <= THUMB_CACHE_MAX * 3 // 4:
                    break
                try:
                    os.remove(p)
                    total -= sz
                    removed += 1
                except OSError:
                    pass
        return removed

    def _maintain(self):
        """空閒時的例行整理：合併全文索引、必要時壓縮數據庫、截短 WAL、清理縮略圖。"""
        t0 = _now()
        self.set_status(busy=True, phase="整理數據庫", detail="", done=0, todo=0)
        c = self.conn()
        c.commit()
        c.execute("INSERT INTO fts(fts) VALUES('optimize')")
        c.commit()
        pages = c.execute("PRAGMA page_count").fetchone()[0]
        free = c.execute("PRAGMA freelist_count").fetchone()[0]
        psize = c.execute("PRAGMA page_size").fetchone()[0]
        vacuumed = False
        if pages and free / float(pages) > 0.2 and free * psize > 32 * 1024 * 1024:
            c.execute("VACUUM")
            vacuumed = True
        c.execute("PRAGMA optimize")
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        removed = self._prune_thumbs()
        self.last_maint = _now()
        self.set_setting("last_maint", self.last_maint)
        self.log("maintenance: %.1fs, vacuum=%s, free pages %d/%d, thumbs removed %d" % (
            _now() - t0, vacuumed, free, pages, removed))

    def _name_rows(self, c, cols, where, args, fcand, sort, rev, limit, res):
        """候選不多時直接按 id 取；很多時（幾萬個）放進臨時表，按排序分頁取，夠一頁就停。"""
        ids = list(fcand)
        if len(ids) <= 3000:
            rows = []
            for i in range(0, len(ids), 900):
                chunk = ids[i:i + 900]
                sql = "SELECT %s FROM files f WHERE f.id IN (%s)%s" % (
                    cols, ",".join("?" * len(chunk)), (" AND " + " AND ".join(where)) if where else "")
                rows += c.execute(sql, chunk + args).fetchall()
            return rows
        c.execute("CREATE TEMP TABLE IF NOT EXISTS cand(id INTEGER PRIMARY KEY)")
        c.execute("DELETE FROM cand")
        c.executemany("INSERT INTO cand(id) VALUES(?)", ((i,) for i in ids))
        wsql = ("WHERE " + " AND ".join(where)) if where else ""
        if sort == "name":      # 與結果同一種文件名次序：名稱在 Python 裡排，取前幾頁
            key = self.coll.key
            pairs = c.execute("SELECT f.id, f.name FROM cand JOIN files f ON f.id=cand.id %s" % wsql, args).fetchall()
            pairs.sort(key=lambda r: key(r[1]), reverse=rev)
            take = [r[0] for r in pairs[:limit * 3]]
            if len(pairs) > len(take):
                res["truncated"] = True
            del pairs
            byid = self._rows_by_id(c, cols, [], [], take)
            return [byid[i] for i in take if i in byid]
        sql = "SELECT %s FROM cand JOIN files f ON f.id=cand.id %s ORDER BY %s LIMIT ? OFFSET ?" % (
            cols, wsql, self._order_sql(sort, rev))
        # 正則覆核（精確／簡繁模式）可能淘汰一部分，故多取幾頁；調用方只需前 limit 個
        out, off, batch = [], 0, max(limit * 2, 400)
        while len(out) < limit * 3:
            page = c.execute(sql, args + [batch, off]).fetchall()
            out += page
            off += batch
            if len(page) < batch:
                break
        else:
            res["truncated"] = True
        return out

    def _attach_tags(self, items):
        if not items:
            return
        m = dict((it["id"], it) for it in items)
        for it in items:
            it["tags"] = []
        ids = [i for i in m if i > 0]
        c = self.conn()
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for fid, tid in c.execute("SELECT file_id, tag_id FROM file_tags WHERE file_id IN (%s)"
                                      % ",".join("?" * len(chunk)), chunk):
                m[fid]["tags"].append(tid)

    def doc_hits(self, text, q, level, fz=None, cap=20000, u16=True, rx=False):
        """單個文件內的命中：(區間, 模糊命中裡與檢索詞不同的字的位置, 檢索字集；正則時為 "*")。
        u16=True 時下標按 UTF-16 計（給瀏覽器用），否則按 Python 碼位。"""
        try:
            Q = self._query(q, level, fz, rx=rx)
        except UserError:
            return [], [], "*"
        spans, ctx = [], {}
        t_end = _now() + 20.0              # 極長的檢索詞配極低的相似度時，最多算 20 秒

        def stop():
            return _now() > t_end
        for ms in Q.pos:
            for rx in ms:
                if isinstance(rx, FuzzyTerm):
                    spans += [(a, b) for a, b, _ in rx.finditer(text, cap, ctx, stop)]
                    continue
                for m in rx.finditer(text):
                    if m.end() > m.start():
                        spans.append((m.start(), m.end()))
                        if len(spans) > cap:
                            break
        spans.sort()
        diffs = []
        if Q.fuzzy:
            spans = [x for k, x in enumerate(spans) if not k or x != spans[k - 1]]
            lm, ql = Q.lmap, Q.qlev
            for a, b in spans:
                for i in range(a, b):
                    ch = text[i]
                    if ch.isalnum() and lm.get(ch, ch) not in ql:
                        diffs.append(i)
        conv = u16_mapper(text) if u16 else None
        if conv:
            spans = [(conv(a), conv(b)) for a, b in spans]
            diffs = [conv(i) for i in diffs]
        return spans, diffs, "*" if isinstance(Q.qset, _AllChars) else "".join(sorted(Q.qset))

    def find_in(self, fid, q, level, fz=None, rx=False):
        """「在本文件內查找」：只返回命中位置，不重傳全文。"""
        self.last_use = _now()
        text = self.get_text(fid)
        if text is None or not (q or "").strip():
            return {"spans": [], "diffs": [], "qchars": ""}
        if rx:
            try:
                self.regex_compile(q, level)
            except UserError as e:
                return {"spans": [], "diffs": [], "qchars": "*", "re_error": str(e)}
        spans, diffs, qchars = self.doc_hits(text, q, level, fz, rx=rx)
        return {"spans": spans, "diffs": diffs, "qchars": qchars}

    def contexts(self, fid, q, level, fz=None, limit=500, before=30, after=46, rx=False):
        """一個文件裡全部命中的上下文（結果列表裡「全部 N 處」用）：挨得近的命中併成一條，兩頭省略號。"""
        self.last_use = _now()
        text = self.get_text(fid)
        if text is None or not (q or "").strip():
            return {"total": 0, "items": [], "capped": False}
        try:
            Q = self._query(q, level, fz, rx=rx)
        except UserError:
            return {"total": 0, "items": [], "capped": False}
        merged = []
        for s, e in self.doc_hits(text, q, level, fz, u16=False, rx=rx)[0]:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(e, merged[-1][1]))
            else:
                merged.append((s, e))
        wins, capped = [], False
        for s, e in merged:
            if wins and s < wins[-1][1] and s - wins[-1][0] < 360:
                w = wins[-1]
                w[1] = min(len(text), max(w[1], e + after))
                w[3] = e
            elif len(wins) >= limit:
                capped = True
                break
            else:
                wins.append([max(0, s - before), min(len(text), e + after), s, e])
        page_starts = [0] + [m.end() for m in re.finditer("\f", text)] if "\f" in text else None
        starts = [x for x, y in merged]
        conv = u16_mapper(text)
        cv = conv or (lambda x: x)
        items = []
        for a, b, s0, s1 in wins:
            k0, k1 = bisect.bisect_left(starts, a), bisect.bisect_left(starts, b)
            inner = [(max(a, x), min(b, y)) for x, y in merged[max(0, k0 - 1):k1] if y > a and x < b]
            segs = self.segs(text[a:b], [(x - a, y - a) for x, y in inner], Q, base=a)
            for sg in segs:
                sg[0] = re.sub(r"\s+", " ", sg[0])
                if len(sg) > 2:
                    sg[2], sg[3] = cv(sg[2]), cv(sg[3])
            if a > 0:
                segs.insert(0, ["…", 0])
            if b < len(text):
                segs.append(["…", 0])
            items.append({"segs": segs, "s0": cv(s0), "s1": cv(s1),
                          "page": bisect.bisect_right(page_starts, s0) if page_starts else None})
        return {"total": len(merged), "items": items, "capped": capped}

    def preview(self, fid, q, level, max_chars=4000000, fz=None, rx=False):
        self.last_use = _now()
        c = self.conn()
        r = c.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
        if not r:
            raise UserError("文件不存在")
        it = self._item(r)
        it["path"] = r["path"]
        it["note_text"] = r["note"] or ""
        it["err"] = r["err"]
        it["indexed"] = r["indexed"]
        it["added"] = r["added"]
        it["tags"] = [t[0] for t in c.execute("SELECT tag_id FROM file_tags WHERE file_id=?", (fid,))]
        it["exists"] = os.path.exists(r["path"])
        if r["kind"] == "pdf" and r["status"] != 1 and not r["pages"] and it["exists"]:
            it["pages"] = self._pdf_pages(r) or 0
        text = self.get_text(fid) if r["status"] == 1 else None
        it["truncated"] = False
        spans = []
        if text is not None:
            diffs = []
            if q and q.strip():
                spans, diffs, it["qchars"] = self.doc_hits(text, q, level, fz, rx=rx)
            if len(text) > max_chars:
                text = text[:max_chars]
                lim = len(text.encode("utf-16-le")) // 2
                spans = [s for s in spans if s[1] <= lim]
                diffs = [i for i in diffs if i < lim]
                it["truncated"] = True
            it["text"] = text
            it["spans"] = spans
            it["diffs"] = diffs
        return it

    # ------------------------------------------------------------------ 字表
    def variants(self, q):
        out, seen = [], set()
        for ch in q:
            if is_cjk(ch) and ch not in seen:
                seen.add(ch)
                out.append(self.norm.group_info(ch))
        return out

    # ------------------------------------------------------------------ 管理操作
    def _row(self, fid):
        r = self.conn().execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
        if not r:
            raise UserError("文件不存在（可能已被移動或刪除）")
        return r

    def open_file(self, fid, reveal=False):
        r = self._row(fid)
        if not os.path.exists(r["path"]):
            raise UserError("文件已不在原處：%s" % r["path"])
        subprocess.Popen(["/usr/bin/open"] + (["-R"] if reveal else []) + [r["path"]])

    def rename(self, fid, new_name):
        r = self._row(fid)
        new_name = (new_name or "").strip()
        if not new_name or "/" in new_name or new_name in (".", "..") or new_name.startswith("."):
            raise UserError("文件名不合法")
        if new_name == r["name"]:
            return self._item(r)
        dst = os.path.join(r["dir"], new_name)
        if os.path.exists(dst) and dst.lower() != r["path"].lower():
            raise UserError("同一文件夾中已有「%s」" % new_name)
        os.rename(r["path"], dst)
        ext = os.path.splitext(new_name)[1][1:].lower()
        c = self.conn()
        c.execute("UPDATE files SET path=?, name=?, ext=?, kind=? WHERE id=?",
                  (dst, new_name, ext, kind_of(ext), fid))
        c.commit()
        self.touch(True)
        if ext != r["ext"]:
            self.enqueue(("file", dst))
        return self._item(self._row(fid))

    def move(self, ids, dest):
        dest = os.path.realpath(os.path.expanduser(dest))
        if not os.path.isdir(dest):
            raise UserError("目標文件夾不存在")
        c = self.conn()
        roots = c.execute("SELECT id, path FROM roots").fetchall()
        rid = self.root_for(dest, roots)
        moved, errors, dropped = 0, [], 0
        for fid in ids:
            r = self._row(fid)
            dst = os.path.join(dest, r["name"])
            if os.path.abspath(dst) == r["path"]:
                continue
            if os.path.exists(dst):
                errors.append("目標已有同名文件：%s" % r["name"])
                continue
            try:
                shutil.move(r["path"], dst)
            except Exception as e:  # noqa
                errors.append("%s：%s" % (r["name"], e))
                continue
            moved += 1
            if rid is None:
                self._delete_ids(c, [fid])
                dropped += 1
            else:
                c.execute("UPDATE files SET path=?, dir=?, root_id=? WHERE id=?", (dst, dest, rid, fid))
        c.commit()
        self.touch(True)
        return {"moved": moved, "errors": errors, "dropped": dropped}

    def trash(self, ids):
        c = self.conn()
        done, errors = 0, []
        for fid in ids:
            r = self._row(fid)
            p = r["path"]
            if os.path.exists(p):
                try:
                    self._trash_path(p)
                except Exception as e:  # noqa
                    errors.append("%s：%s" % (r["name"], e))
                    continue
            self._delete_ids(c, [fid])
            done += 1
        c.commit()
        return {"trashed": done, "errors": errors}

    def _trash_path(self, p):
        if self.helper:
            pr = subprocess.run([self.helper, "trash", p], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if pr.returncode == 0:
                return
        script = 'tell application "Finder" to delete (POSIX file %s as alias)' % _as_quote(p)
        pr = subprocess.run(["/usr/bin/osascript", "-e", script], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
        if pr.returncode != 0:
            raise RuntimeError(pr.stderr.decode("utf-8", "replace").strip() or "無法移到廢紙簍")

    def set_star(self, ids, v):
        c = self.conn()
        c.executemany("UPDATE files SET starred=? WHERE id=?", [(1 if v else 0, i) for i in ids])
        c.commit()
        self.touch()

    def set_note(self, fid, note):
        c = self.conn()
        c.execute("UPDATE files SET note=? WHERE id=?", (note or "", fid))
        c.commit()

    # ---- 標籤
    def tags(self):
        c = self.conn()
        return [{"id": r[0], "name": r[1], "color": r[2], "count": r[3]} for r in c.execute(
            "SELECT t.id, t.name, t.color, COUNT(ft.file_id) FROM tags t LEFT JOIN file_tags ft "
            "ON ft.tag_id=t.id GROUP BY t.id ORDER BY t.name")]

    def create_tag(self, name, color=None):
        name = (name or "").strip()
        if not name:
            raise UserError("標籤名不能為空")
        c = self.conn()
        if c.execute("SELECT 1 FROM tags WHERE name=?", (name,)).fetchone():
            raise UserError("已有同名標籤")
        n = c.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
        cur = c.execute("INSERT INTO tags(name, color) VALUES(?,?)",
                        (name, color or TAG_COLORS[n % len(TAG_COLORS)]))
        c.commit()
        return cur.lastrowid

    def update_tag(self, tid, name=None, color=None):
        c = self.conn()
        if name is not None:
            name = name.strip()
            if not name:
                raise UserError("標籤名不能為空")
            if c.execute("SELECT 1 FROM tags WHERE name=? AND id<>?", (name, tid)).fetchone():
                raise UserError("已有同名標籤")
            c.execute("UPDATE tags SET name=? WHERE id=?", (name, tid))
        if color:
            c.execute("UPDATE tags SET color=? WHERE id=?", (color, tid))
        c.commit()

    def delete_tag(self, tid):
        c = self.conn()
        c.execute("DELETE FROM file_tags WHERE tag_id=?", (tid,))
        c.execute("DELETE FROM tags WHERE id=?", (tid,))
        c.commit()

    def tag_files(self, ids, tid, on):
        c = self.conn()
        if on:
            c.executemany("INSERT OR IGNORE INTO file_tags(file_id, tag_id) VALUES(?,?)",
                          [(i, tid) for i in ids])
        else:
            c.executemany("DELETE FROM file_tags WHERE file_id=? AND tag_id=?", [(i, tid) for i in ids])
        c.commit()

    # ---- 統計與目錄樹
    def stats(self):
        return self.cached("stats", self._stats)

    def _stats(self):
        c = self.conn()
        kinds = dict((r[0], r[1]) for r in c.execute("SELECT kind, COUNT(*) FROM files GROUP BY kind"))
        tot = c.execute("SELECT COUNT(*), SUM(f.status=1), SUM(%s AND f.kind='pdf'), SUM(f.starred), SUM(f.chars) "
                        "FROM files f" % NEAR_EMPTY_SQL
                        ).fetchone()
        exts = [[r[0] or "", r[1] or "other", r[2]] for r in c.execute(
            "SELECT ext, MIN(kind), COUNT(*) AS n FROM files GROUP BY ext ORDER BY n DESC, ext")]
        return {"kinds": kinds, "files": tot[0] or 0, "texts": tot[1] or 0, "notext": tot[2] or 0,
                "starred": tot[3] or 0, "chars": tot[4] or 0, "exts": exts,
                "folders": len(self.cached("folder_stats", self._all_folder_stats))}

    def dirs(self, rid):
        """側欄文件夾樹：按路徑各段的自然序排好，前端按出現順序建樹即可。"""
        c = self.conn()
        rows = [[r[0], r[1]] for r in c.execute("SELECT dir, COUNT(*) FROM files WHERE root_id=? GROUP BY dir", (rid,))]
        cache = {}

        def k(seg):
            v = cache.get(seg)
            if v is None:
                v = cache[seg] = self.coll.key(seg)
            return v
        rows.sort(key=lambda r: [k(x) for x in r[0].split("/")])
        return rows


def _as_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
