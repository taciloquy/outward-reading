#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外刊精读页 · 无人值守发布编排器（2026-11-21 之后的新期次，无思维导图）。

设计原则：
  1. 全部中间产物落在 /tmp 暂存区，只有全部硬校验通过才写回仓库；
  2. 任一异常（闸门、逐字核验、词卡定位、打印页数、DOM 结构、音频缺失）立即停止，
     写状态文件并退出非 0，绝不带着半成品上线；
  3. 默认 dry-run，只有显式 --apply 才写仓库、提交、推送；
  4. 使用文件锁，避免与手动运行或模型定时任务并发。

用法：
    python3 scripts/auto-publish.py                    # dry-run，只检查+暂存+核验
    python3 scripts/auto-publish.py --apply            # 正式发布
    python3 scripts/auto-publish.py --force-date 2026-11-28 --no-push   # 演练指定日期
"""
import argparse
import datetime as dt
import fcntl
import importlib.util
import glob
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

try:
    import pymupdf
except ImportError:
    import fitz as pymupdf

ROOT = Path(__file__).resolve().parent.parent
SKILL_SCRIPTS = Path.home() / ".workbuddy/skills/outward-reading-publish/scripts"
PDF_ROOT = Path("/Volumes/WORK DISK/QHY/03_学习与阅读/读书/1.早安英文")
LOG_DIR = Path.home() / ".workbuddy/logs"
LOCK_PATH = LOG_DIR / "auto-publish.lock"
LOG_PATH = LOG_DIR / "auto-publish.log"
STATUS_PATH = LOG_DIR / "auto-publish-last.json"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

SOURCE_EN = {
    "经济学人": "The Economist", "卫报": "The Guardian", "彭博社": "Bloomberg",
    "华盛顿邮报": "The Washington Post", "纽约时报": "The New York Times",
    "CNN": "CNN", "QUARTZ": "Quartz", "金融时报": "The Financial Times",
    "国家报": "EL PAÍS", "华尔街日报": "The Wall Street Journal",
    "时代周刊": "TIME", "大西洋月刊": "The Atlantic",
    "斯坦福日报": "The Stanford Daily", "美联社": "AP", "AP美联社": "AP", "路透社": "Reuters",
    "世界报": "Le Monde", "南华早报": "South China Morning Post",
    "边缘": "The Verge", "美国《商业内幕》": "Business Insider",
    "洛杉矶日报": "Los Angeles Times", "洛杉矶时报": "Los Angeles Times",
    "美国《政治报》": "Politico", "快公司": "Fast Company", "纽约客": "The New Yorker",
}
# 文件名里的媒体别名 → PDF 页眉里的正式媒体名（20261224 文件名误写「洛杉矶日报」）
SOURCE_ALIAS = {"洛杉矶日报": "洛杉矶时报", "政治报": "美国《政治报》"}
UI_WORDS = ["朗读", "连播", "译文", "翻译练习", "生词", "导图", "返回日历", "下一篇"]
# 媒体所属国家/地区。之前只有 7 条，其余一律落到默认值「英国」，把《华尔街日报》
# 《时代周刊》《斯坦福日报》《大西洋月刊》全标成了英国（2026-12-12 全部订正）。
COUNTRY = {
    "CNN": "美国", "纽约时报": "美国", "华盛顿邮报": "美国",
    "经济学人": "英国", "卫报": "英国", "金融时报": "英国", "彭博社": "美国", "QUARTZ": "美国",
    "国家报": "西班牙", "华尔街日报": "美国", "时代周刊": "美国",
    "大西洋月刊": "美国", "斯坦福日报": "美国", "美联社": "美国", "AP美联社": "美国", "边缘": "美国",
    "路透社": "英国", "BBC": "英国", "世界报": "法国", "南华早报": "中国香港",
    "美国《商业内幕》": "美国", "商业内幕": "美国", "洛杉矶日报": "美国", "洛杉矶时报": "美国",
    "美国《政治报》": "美国", "快公司": "美国", "纽约客": "美国",
}

# 不规则动词/名词变形；用于把词卡自动定位到正文里的实际写法。
IRREGULAR = {
    "be": ["is", "are", "was", "were", "been", "being"],
    "have": ["has", "had", "having"],
    "take": ["took", "taken", "taking"], "make": ["made", "making"],
    "go": ["went", "gone", "going"], "come": ["came", "coming"],
    "see": ["saw", "seen", "seeing"], "fall": ["fell", "fallen", "falling"],
    "sweep": ["swept", "sweeping"], "face": ["faced", "facing"],
    "meet": ["met", "meeting"], "hold": ["held", "holding"],
    "bring": ["brought", "bringing"], "buy": ["bought", "buying"],
    "catch": ["caught", "catching"], "deal": ["dealt", "dealing"],
    # bear 的过去式/过去分词/现在分词都不规则（bear targets / borne / bearing）
    "bear": ["bore", "borne", "bearing"],
    # lay 过去式/过去分词同形（lay out → laid out，20261212 案例）
    "lay": ["laid", "laying", "lays"],
    "drive": ["drove", "driven", "driving"],
    "find": ["found", "finding"], "get": ["got", "gotten", "getting"],
    "give": ["gave", "given", "giving"], "grow": ["grew", "grown", "growing"],
    "keep": ["kept", "keeping"], "know": ["knew", "known", "knowing"],
    "lead": ["led", "leading"], "leave": ["left", "leaving"],
    "lose": ["lost", "losing"], "pay": ["paid", "paying"],
    "put": ["put", "putting"], "read": ["read", "reading"],
    "run": ["ran", "run", "running"], "say": ["said", "saying"],
    "send": ["sent", "sending"], "set": ["set", "setting"],
    "show": ["showed", "shown", "showing"], "sit": ["sat", "sitting"],
    "speak": ["spoke", "spoken", "speaking"], "stand": ["stood", "standing"],
    "teach": ["taught", "teaching"], "tell": ["told", "telling"],
    "think": ["thought", "thinking"], "throw": ["threw", "thrown", "throwing"],
    "write": ["wrote", "written", "writing"], "win": ["won", "winning"],
    "understand": ["understood", "understanding"], "become": ["became", "becoming"],
    "begin": ["began", "begun", "beginning"], "break": ["broke", "broken", "breaking"],
    "build": ["built", "building"], "choose": ["chose", "chosen", "choosing"],
    "cut": ["cut", "cutting"], "do": ["did", "done", "doing"],
    "eat": ["ate", "eaten", "eating"], "feel": ["felt", "feeling"],
    "fight": ["fought", "fighting"], "forget": ["forgot", "forgotten", "forgetting"],
    "hear": ["heard", "hearing"], "mean": ["meant", "meaning"],
    "ride": ["rode", "ridden", "riding"], "rise": ["rose", "risen", "rising"],
    "sing": ["sang", "sung", "singing"], "sleep": ["slept", "sleeping"],
    "spend": ["spent", "spending"], "spin": ["spun", "spinning"],
    "spring": ["sprang", "sprung", "springing"],
    "blow": ["blew", "blown", "blowing"],
    "steal": ["stole", "stolen", "stealing"],
    "stick": ["stuck", "sticking"], "swim": ["swam", "swum", "swimming"],
    "tear": ["tore", "torn", "tearing"], "wake": ["woke", "woken", "waking"],
    "wear": ["wore", "worn", "wearing"], "weave": ["wove", "woven", "weaving"],
    "vie": ["vying", "vied", "vies"],
}


# 卡片词 → 正文实际写法覆盖：用于短语被插入语拆散、自动定位会选到吞卡泛词的情况。
# 例：「sin of commission」正文写作「sins of omission rather than commission」，
# 前缀截断会退到「sins of」与同段「sin of omission」卡冲突，改取特质词「commission」。
MARK_SURFACE_OVERRIDE = {
    "sin of commission": "commission",
    # 框架式短语 as...as ever：正文写作 as firmly entrenched as ever，
    # 中间的 ... 是占位符，整词正则会把字面点号当文本导致定位失败。
    # 取尾部特质词 as ever（在 entrenched 之后，不吞卡、顺序正确）。20261213 案例。
    "as...as ever": "as ever",
    # on...grounds：正文写作 on security grounds，取特质词 grounds。20261213 案例。
    "on...grounds": "grounds",
    # mistake A for B：正文用被动式 be mistaken for a rich man，取 mistaken for。20261218 案例。
    "mistake A for B": "mistaken for",
    # not particularly：正文作 didn't particularly sound，否定词与副词被拆开，取 particularly。20261221 案例。
    "not particularly": "particularly",
    # one's growing grip on sth.：正文作 AI's growing grip on the world，取特质短语 growing grip on。20261224 案例。
    "one's growing grip on sth.": "growing grip on",
    # divide...into...：正文作 divide these eighteenth-century consumers into two camps，
    # 省略号占位，取首词 divide 避免吞掉后续卡片。20261228 案例。
    "divide...into...": "divide",
}


class PublishError(RuntimeError):
    pass


def log(msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run(cmd, cwd=ROOT, capture=True, check=True):
    r = subprocess.run([str(x) for x in cmd], cwd=str(cwd), capture_output=capture, text=True)
    if check and r.returncode != 0:
        raise PublishError(f"命令失败（{r.returncode}）：{' '.join(str(x) for x in cmd)}\n"
                           f"STDOUT: {(r.stdout or '')[-2000:]}\nSTDERR: {(r.stderr or '')[-2000:]}")
    return r


def py(script, *args, cwd=ROOT, check=True):
    return run([sys.executable, str(script), *[str(a) for a in args]], cwd=cwd, check=check)


def strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s or ""))


def join_en(lines):
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if not out:
            out = ln
        elif out.endswith("-"):
            out += ln
        else:
            out += " " + ln
    return re.sub(r"\s+", " ", out).strip()


# ---------------- 源 PDF 判定与闸门 ----------------

def find_pdfs(date, pdf_name=None):
    folder = PDF_ROOT / (date[:4] + date[5:7])
    if not folder.exists():
        raise PublishError(f"源目录不存在或外接盘未挂载：{folder}")
    pre, notes = [], []
    for p in sorted(folder.glob(f"{date.replace('-', '')}*.pdf"), key=lambda p: p.name):
        n = p.name
        if "预习" in n or "原文预习" in n:
            pre.append(p)
        elif "完整笔记" in n:
            notes.append(p)
    # 同日多篇预习：--pdf-name 指定文件名子串（须唯一命中），逐篇按 slot 发布
    if pdf_name:
        hit = [p for p in pre + notes if pdf_name in p.name]
        if len(hit) != 1:
            raise PublishError(f"{date} --pdf-name={pdf_name} 命中 {len(hit)} 份，须唯一")
        p = hit[0]
        return (p, None) if p in pre else (None, p)
    if len(pre) > 1 or len(notes) > 1:
        raise PublishError(f"{date} 同日同类 PDF 多于 1 份，需人工判定，脚本停止")
    return (pre[0] if pre else None), (notes[0] if notes else None)


def gate(kind, date):
    r = py(ROOT / "scripts/daily-check.py", "--gate", kind, "--date", date, check=False)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def parse_todo(text):
    todo = []
    seen = False
    for line in text.splitlines():
        if "需要动手" in line:
            seen = True
            continue
        if not seen:
            continue
        m = re.match(r"\s*(\d{4}-\d{2}-\d{2})\s+(\w+)", line)
        if m:
            todo.append((m.group(1), m.group(2)))
    return todo


def decide_type(date, notes_pdf, preview_pdf, forced=False):
    if forced:
        if notes_pdf:
            return "NOTES", "forced（指定日期）"
        if preview_pdf:
            return "PREVIEW", "forced（指定日期）"
        return "ERROR", "指定日期没有源 PDF"
    code, out = gate("notes", date)
    if code == 13 and not forced:
        return "SKIP", out
    if code == 13 and forced:
        code = 0  # 演练指定日期时忽略「已发布且 PDF 未更新」
    # 只有预习 PDF 的日期：notes 闸门会退 14，此时改判 preview 闸门（11-29 案例）。
    if code == 14 and not notes_pdf:
        code_pre, out_pre = gate("preview", date)
        if code_pre == 0:
            return "PREVIEW", out + out_pre
        return "ERROR", out + out_pre
    code_pre, out_pre = gate("preview", date)
    if code_pre == 10 or notes_pdf:
        if code != 0:
            return "ERROR", out + out_pre
        return "NOTES", out + out_pre
    if code_pre == 0:
        return "PREVIEW", out + out_pre
    return "ERROR", out + out_pre


# ---------------- 词卡 mark 自动生成 ----------------

def token_variants(tok):
    vs = {tok}
    low = tok.lower()
    vs |= {v for v in IRREGULAR.get(low, [])}
    if low.endswith("ie") and len(low) > 3:
        # lie→lying / belie→belying / die→dying（去掉 ie 加 ying）
        vs |= {low[:-2] + "ying", low[:-2] + "ies", low[:-2] + "ied"}
    elif low.endswith("e"):
        vs |= {low[:-1] + "ing", low + "d", low + "s", low + "r", low + "st"}
    elif low.endswith("y") and len(low) > 2:
        vs |= {low[:-1] + "ies", low[:-1] + "ied", low[:-1] + "ying", low + "s",
               low[:-1] + "ier", low[:-1] + "iest"}
        # 元音+y（relay/display/delay/enjoy）直接加 -ed/-ing：relayed、relaying；
        # 辅音+y 的 carrying 也靠 low+"ing" 命中（low[:-1]+"ying" 会误拼成 carryying）。
        vs |= {low + "ed", low + "d", low + "ing"}
    else:
        vs |= {low + "s", low + "es", low + "ed", low + "d", low + "ing",
               low + "er", low + "est"}
        if len(low) >= 3 and low[-1] not in "aeiou" and low[-2] in "aeiou" and low[-3] not in "aeiou":
            vs |= {low + low[-1] + "ing", low + low[-1] + "ed", low + low[-1] + "d",
                   low + low[-1] + "er", low + low[-1] + "est"}
    out = set(vs)
    for v in vs:
        if v:
            out.add(v[0].upper() + v[1:])
    # 连字符复合词：复数/变形通常落在首词（runner-up → runners-up），
    # 整体加 -s 会漏掉正文实际写法（20261224 案例）。
    if "-" in tok:
        head, rest = tok.split("-", 1)
        for hv in token_variants(head):
            out.add(f"{hv}-{rest}")
            if hv:
                out.add(f"{hv[0].upper() + hv[1:]}-{rest}")
    return [v for v in out if v]


# 词卡撇号多写成直撇号 '（U+0027），但 PDF 正文/标题常用弯引号 ’/‘/ʼ，
# 匹配时视为等价，否则 didn't forget 无法在 Didn’t Forget 上定位。
QUOTE_CLASS = "['’‘ʼ]"


def regex_for_tokens(toks):
    parts = []
    for t in toks:
        seg = r"\s+".join(re.escape(x) for x in t.split())
        seg = re.sub(r"['’‘ʼ]", lambda _m: QUOTE_CLASS, seg)
        parts.append(seg)
    return r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)"


def find_card_surface(word, text):
    """返回正文中与词卡对应的最短连续写法；找不到返回 None。"""
    toks = [t for t in str(word).split() if t and t not in ("A", "B", "sb.", "sth.", "phr.")]
    if not toks:
        return None
    # ① 整词（含不规则变形）：依次尝试替换每个 token 的变形
    for i in range(len(toks)):
        for v in token_variants(toks[i]):
            trial = list(toks)
            trial[i] = v
            m = re.search(regex_for_tokens(trial), text, re.I)
            if m:
                return re.sub(r"\s+", " ", m.group(0))
    # ② 逐个截短尾部 token，保住最长可命中的前缀
    for n in range(len(toks) - 1, 0, -1):
        sub = toks[:n]
        for i in range(n):
            for v in token_variants(sub[i]):
                trial = list(sub)
                trial[i] = v
                m = re.search(regex_for_tokens(trial), text, re.I)
                if m:
                    return re.sub(r"\s+", " ", m.group(0))
    # ③ 以 be 动词开头的短语：正文可能用缩写（They’re / it’s），剥掉 be 再定位
    if len(toks) > 1 and toks[0].lower() in {
        "be", "am", "is", "are", "was", "were", "been", "being",
    }:
        return find_card_surface(" ".join(toks[1:]), text)
    return None


def generate_marks(cards, text):
    pairs = []
    for c in cards:
        w = c["w"]
        if w in MARK_SURFACE_OVERRIDE:
            s = find_card_surface(MARK_SURFACE_OVERRIDE[w], text)
        else:
            s = find_card_surface(w, text)
        if not s:
            raise PublishError(f"词卡无法在原文定位：{w}")
        pairs.append([w, s])
    return pairs


def sort_cards_by_position(cards, text):
    """按卡片在原文中的首次出现位置排序。标题 auto_mark 用顺序游标，
    PDF 标题词卡顺序与正文语序不一致时（12-08 fatal/rekindle/platform）
    游标倒退会让后卡定位失败，必须在生成 marks 前排好。"""
    hits = []
    for c in cards:
        w = MARK_SURFACE_OVERRIDE.get(c["w"], c["w"])
        s = find_card_surface(w, text)
        hits.append(text.lower().find(s.lower()) if s else -1)
    found = [i for i, h in enumerate(hits) if h >= 0]
    missing = [i for i, h in enumerate(hits) if h < 0]
    return [cards[i] for i in sorted(found, key=lambda i: hits[i])] + [cards[i] for i in missing]


# ---------------- PDF 文本抽取 ----------------

def extract_headline(pdf_path, preview=False):
    doc = pymupdf.open(str(pdf_path))
    lines = [l.strip() for l in doc[0].get_text().splitlines() if l.strip()]
    if preview:
        # 标题可能在 PDF 里被拆成同一行的多个 span（11-29 CNN），按 (y, x) 还原。
        rows = []
        for b in doc[0].get_text("dict")["blocks"]:
            if b.get("type") != 0:
                continue
            for ln in b["lines"]:
                t = "".join(sp["text"] for sp in ln["spans"]).strip()
                if not t or "早安英" in t or "Morning English" in t or re.fullmatch(r"\d{1,2}", t):
                    continue
                rows.append((ln["bbox"][1], ln["bbox"][0], t))
        rows.sort(key=lambda r: (r[0], r[1]))
        groups = []
        for y, x, t in rows:
            if groups and abs(groups[-1][0] - y) < 1:
                groups[-1][1].append((x, t))
            else:
                groups.append((y, [(x, t)]))
        glines = [" ".join(t for _, t in sorted(g[1])) for g in groups]
        if not glines:
            raise PublishError(f"无法从预习 PDF 抽取标题：{pdf_path.name}")
        # 标题与正文之间的段间距最大（>=45pt），以它切分标题行。
        gaps = [(groups[i][0] - groups[i - 1][0], i) for i in range(1, len(groups))]
        # 浮点行距有微小误差（62.39999 vs 62.40002），取第一个超过 40pt 的而非最大者。
        body_i = next((i for g, i in gaps if g > 40), 1)
        title_en = join_en(glines[:body_i])
        deck_en = ""
        # deck 必须独立成块：与下一行间距 >40pt。WSJ 正文首行折行后不足 10 词且无句号，
        # 单靠长度会被误判为 deck，导致正文首行被当成标题跳过、逐字核验失败。
        deck_gap = (groups[body_i + 1][0] - groups[body_i][0]) if body_i + 1 < len(groups) else 99
        if body_i + 1 < len(glines) and len(glines[body_i].split()) <= 10 \
                and not glines[body_i].endswith((".", "!", "?")) and deck_gap > 40:
            deck_en = glines[body_i]
        m = re.search(r"第\s*(\d+)\s*天", doc[0].get_text())
        zh = re.search(r"】(.+?)【来源", pdf_path.name)
        return title_en, (zh.group(1) if zh else ""), deck_en, "", (int(m.group(1)) if m else None)
    groups = []
    for line in lines:
        if "Morning English" in line or "早安英" in line or re.fullmatch(r"\d{1,2}", line):
            continue
        # 康熙部首（如 ⽺ U+2F7A）也是中文，不能误判成英文 deck
        typ = "zh" if re.search(r"[\u2e80-\u2fdf\u4e00-\u9fff]", line) else "en"
        if groups and groups[-1][0] == typ:
            groups[-1][1].append(line)
        else:
            groups.append((typ, [line]))
    ens = [join_en(g) for t, g in groups if t == "en"]
    zhs = ["".join(g) for t, g in groups if t == "zh"]
    if not ens or not zhs:
        raise PublishError(f"无法从 PDF 首页抽取标题：{pdf_path.name}")
    title_en = ens[0]
    # 中文标题以文件名（人工定稿口径）为准；PDF 首页把页眉里的栏目名也混进中文块
    mzh = re.search(r"】(.+?)【来源", pdf_path.name)
    title_zh = mzh.group(1) if mzh else zhs[0]
    deck_en = ens[1] if len(ens) > 1 else ""
    deck_zh = zhs[1] if len(zhs) > 1 else ""
    # 国家报版式把 deck 单独放在第 3 页的整页插图上，首页只有标题；
    # 标题词卡（strip / granny / province）散落在标题与 deck 两处，漏掉 deck 会导致定位失败。
    if not deck_en:
        for pi in range(1, min(6, len(doc))):
            ptext = doc[pi].get_text()
            # 词卡页不是 deck；遇到编号正文段说明 deck 已不存在，提前停止
            if re.search(r"英文释义|英⽂释义|\bphr\.\s*/|\b(?:n|v|adj|adv)\.\s*/", ptext):
                continue
            if re.search(r"^\d{1,2}\.\s+[A-Z]", ptext, re.M):
                break
            rows = []
            for block in doc[pi].get_text("dict")["blocks"]:
                if block.get("type") != 0:
                    continue
                for line in block["lines"]:
                    t = "".join(sp["text"] for sp in line["spans"]).strip()
                    if not t or re.search(r"早安英|Morning English|[\u4e00-\u9fff]", t):
                        continue
                    if re.fullmatch(r"\d{1,2}", t) or "/" in t:
                        continue
                    rows.append((line["bbox"][1], line["bbox"][0], t))
            if len(rows) < 3:
                continue
            rows.sort(key=lambda r: (r[0], r[1]))
            cand = join_en([r[2] for r in rows])
            if len(cand.split()) >= 8 and (cand.endswith(".") or len(rows) >= 5) \
                    and not re.search(r"\b(?:v|n|adj|adv|phr)\.", cand):
                deck_en = cand
                if pi + 1 < len(doc):
                    zh_lines = []
                    for l in doc[pi + 1].get_text().splitlines():
                        t = l.strip()
                        if not t or not re.search(r"[\u4e00-\u9fff]", t):
                            continue
                        if "早安英" in t or "外刊讲解" in t or t.startswith("——"):
                            break
                        zh_lines.append(t)
                    deck_zh = "".join(zh_lines)
                break
    # 用解析器的部首归正：不能用 NFKC，否则全角中文标点也被改成半角
    fix_zh = load_fix_radicals()
    title_zh, deck_zh = fix_zh(title_zh), fix_zh(deck_zh)
    full = doc[0].get_text()
    m = re.search(r"第\s*(\d+)\s*天", full)
    day = int(m.group(1)) if m else None
    return title_en, title_zh, deck_en, deck_zh, day


def extract_preview_paragraphs(pdf_path):
    doc = pymupdf.open(str(pdf_path))
    pages_blocks = []
    for page in doc:
        raw = page.get_text()
        # 页码的权威判据是 bbox 落在页面底部 15%（与 verify-transcript.py 同口径）；
        # WSJ 版式页码在文本块首，按“块尾数字”判断会漏掉并拼进正文。
        footer_nums = set()
        for blk in page.get_text("dict")["blocks"]:
            if blk.get("type") != 0:
                continue
            for ln in blk["lines"]:
                t = "".join(sp["text"] for sp in ln["spans"]).strip()
                if re.fullmatch(r"\d{1,2}", t) and ln["bbox"][1] > page.rect.height * 0.85:
                    footer_nums.add(t)
        blocks = [b.strip() for b in re.split(r"\n\s*\n", raw) if b.strip()]
        kept = []
        for b in blocks:
            lines = [l.strip() for l in b.splitlines() if l.strip()]
            # 正文里单独成行的数字（如 “3 million” 的 3）不在页脚区域，必须保留。
            lines = [l for l in lines
                     if not re.search(r"早安英|Morning English", l)
                     and not (re.fullmatch(r"\d{1,2}", l) and l in footer_nums)]
            if not lines:
                continue
            text = join_en(lines)
            if len(text) < 20:
                continue  # 标题/副标题/页码
            kept.append(text.rstrip(" ■"))
        pages_blocks.append(kept)
    paras = []
    for block in pages_blocks:
        if not block:
            continue
        if paras and not re.search(r"[.!?]\u201d?$|[\u201d!?]$", paras[-1].strip()):
            paras[-1] += " " + block[0]
            block = block[1:]
        paras.extend(block)
    if len(paras) < 5:
        # 文本层无空行：按 bbox 行距切段（段内约 31pt、段间约 62pt，阈值 45）
        groups = []
        for pi, page in enumerate(doc):
            rows = []
            for block in page.get_text("dict")["blocks"]:
                if block.get("type") != 0:
                    continue
                for line in block["lines"]:
                    t = "".join(sp["text"] for sp in line["spans"]).strip()
                    if not t or re.search(r"早安英|Morning English", t):
                        continue
                    if re.fullmatch(r"\d{1,2}", t) and line["bbox"][1] > page.rect.height * 0.85:
                        continue
                    rows.append((line["bbox"][1], line["bbox"][0], t))
            rows.sort(key=lambda r: (r[0], r[1]))  # 同一 y 的单词按 x 还原，否则 ¶7 被打乱
            if not rows:
                continue
            cur, prev_y = [rows[0][2]], rows[0][0]
            for y, x, t in rows[1:]:
                if y - prev_y > 45:
                    groups.append((pi, cur))
                    cur = []
                cur.append(t)
                prev_y = y
            groups.append((pi, cur))
        paras = []
        for pi, group in groups:
            txt = join_en(group).rstrip(" ■")
            if pi == 0 and len(txt.split()) < 20:
                continue  # 首页标题/副标题不进正文
            if paras and not re.search(r"[.!?][\u201d\u2019]?$", paras[-1]):
                paras[-1] += " " + txt
            else:
                paras.append(txt)
    if len(paras) < 5:
        raise PublishError(f"预习 PDF 切段异常，仅 {len(paras)} 段：{pdf_path.name}")
    return paras


# ---------------- 核验 ----------------

def print_page_count(html_path):
    if not CHROME or not os.path.exists(CHROME):
        raise PublishError("找不到 Chrome，无法核验")
    with tempfile.TemporaryDirectory(prefix="auto-pdf-") as td:
        pdf = os.path.join(td, "count.pdf")
        subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu",
                        "--no-pdf-header-footer", f"--print-to-pdf={pdf}",
                        "file://" + str(html_path)], capture_output=True, text=True)
        if not os.path.exists(pdf):
            raise PublishError("打印 PDF 生成失败")
        return pymupdf.open(pdf).page_count


def verify_page_stage(html_path, paras, cards, audio, stage_audio_dir=None):
    if not CHROME or not os.path.exists(CHROME):
        raise PublishError("找不到 Chrome，无法核验")
    target = "file://" + str(html_path)
    with tempfile.TemporaryDirectory(prefix="auto-pdf-") as td:
        pdf = os.path.join(td, "check.pdf")
        r = subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu",
                            "--no-pdf-header-footer", f"--print-to-pdf={pdf}", target],
                           capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(pdf):
            raise PublishError("打印 PDF 生成失败")
        d = pymupdf.open(pdf)
        text = "".join(p.get_text() for p in d)
        if d.page_count != 2:
            raise PublishError(f"打印页数 {d.page_count} != 2")
        found = [w for w in UI_WORDS if w in text]
        if found:
            raise PublishError(f"打印文本含界面词：{found}")
    r = subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu",
                        "--dump-dom", "--virtual-time-budget=12000", target],
                       capture_output=True, text=True)
    dom = r.stdout or ""
    n_par = len(re.findall(r'class="en-block en"', dom))
    n_card = len(re.findall(r'class="voc"', dom))
    n_audio = len(re.findall(r'class="p-audio', dom))
    if n_par != paras:
        raise PublishError(f"DOM 正文段 {n_par} != {paras}")
    if n_card != cards:
        raise PublishError(f"DOM 词卡 {n_card} != {cards}")
    if audio:
        if n_audio < paras + 1:
            raise PublishError(f"朗读按钮 {n_audio} < {paras + 1}")
        if stage_audio_dir:
            files = list(Path(stage_audio_dir).glob("*.m4a"))
            if len(files) != paras + 1 or any(f.stat().st_size < 1000 for f in files):
                raise PublishError(f"音频文件数/大小异常：{len(files)} 个")
    elif n_audio:
        raise PublishError(f"预习版不应有朗读按钮，实为 {n_audio}")
    log(f"核验通过：打印 2 页、段落 {n_par}、词卡 {n_card}、朗读按钮 {n_audio}")


def find_verbatim_pages(pdf_path):
    """按引导语定位练习区首页、答案区首页；练习区含其后的思考题页。返回 1-based 页码区间。"""
    doc = pymupdf.open(str(pdf_path))
    mdate = re.search(r"(\d{8})", pdf_path.name)
    date_prefix = mdate.group(1) if mdate else ""
    texts = []
    for i, p in enumerate(doc):
        lines = [l for l in p.get_text().splitlines()
                 if not (re.fullmatch(r"\d{1,3}", l.strip()) and int(l.strip()) == i + 1)
                 and not (date_prefix and l.strip().startswith(date_prefix))
                 and not re.search(r"早安英|Morning English", l)]
        texts.append(load_fix_radicals()("\n".join(lines)))
    ex_start = None
    for i, t in enumerate(texts):
        if any(k in t for k in (
            "请将以下中文句子翻译为英文", "请将以下句子翻译为英文",
            "请根据今天学习的", "复述文章内容",
        )):
            ex_start = i
            break
    an_start = None
    for i, t in enumerate(texts):
        # 练习页引导语可能写「参考答案见后」；页眉标题折行可能残留在页首，
        # 故认「参考答案」独占行开头，且该页不含练习引导语。
        if (any(l.strip().startswith("参考答案") for l in t.splitlines())
                and i > len(texts) // 2
                and not any(k in t for k in ("请根据今天学习的", "请将以下中文句子翻译为英文", "请将以下句子翻译为英文", "复述文章内容"))):
            an_start = i
            break
    if ex_start is None or an_start is None or an_start <= ex_start:
        raise PublishError("找不到练习/答案页，逐字校验失败")
    return f"{ex_start + 1}-{an_start}", f"{an_start + 1}-{len(texts)}"


def load_fix_radicals():
    """复用解析器的异体字归正，避免 NFKC 改动全角标点。"""
    spec = importlib.util.spec_from_file_location("pnp", ROOT / "scripts/parse-notes-pdf.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.fix_radicals


def verify_verbatim(content, pdf_path):
    doc = pymupdf.open(str(pdf_path))
    ex_range, an_range = find_verbatim_pages(pdf_path)
    ex_first, ex_last = (int(x) for x in ex_range.split("-"))
    an_first, an_last = (int(x) for x in an_range.split("-"))
    fix = load_fix_radicals()
    norm = lambda s: re.sub(r"\s+", "", fix(strip_tags(s)))
    # 源文本按 skill 的同款行过滤（去页眉/页码），否则页眉会打断跨页连续匹配
    spec = importlib.util.spec_from_file_location("ev", SKILL_SCRIPTS / "extract-verbatim.py")
    ev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ev)
    m = re.search(r"(\d{8})", pdf_path.name)
    date_prefix = m.group(1) if m else ""
    rows = lambda i: [t for _, t in ev.page_rows(doc, i, fix, date_prefix)]
    ex_src = "".join(t for i in range(ex_first - 1, ex_last) for t in rows(i))
    an_src = "".join(t for i in range(an_first - 1, an_last) for t in rows(i))
    practice = content["practice"]
    ex_verbatim = practice.get("exercise_verbatim")
    if isinstance(ex_verbatim, str) and ex_verbatim:
        if norm(ex_verbatim) not in norm(ex_src):
            raise PublishError("练习区 verbatim 未逐字命中源 PDF")
        items = []  # 整串已强校验，无需逐条重复
    else:
        items = practice.get("items") or []
    answers = practice.get("answer_verbatim") or practice.get("answer") or ""
    if isinstance(answers, list):
        answers = "<br><br>".join(answers)
    for i, item in enumerate(items, 1):
        if norm(strip_tags(item)) not in norm(ex_src):
            raise PublishError(f"练习第 {i} 条未逐字命中源 PDF")
    for i, ans in enumerate(re.split(r"<br\s*/?>", str(answers)), 1):
        ans = re.sub(r"^\s*\d+\.\s*", "", strip_tags(ans))
        if ans and norm(ans) not in norm(an_src):
            raise PublishError(f"答案第 {i} 条未逐字命中源 PDF")
    log(f"练习/答案逐字校验通过：{len(items) if items else 1} 区")


# ---------------- 流程 ----------------

def make_common(date, source_label, title_en, title_zh, day):
    source_en = SOURCE_EN.get(source_label, source_label)
    if source_label not in COUNTRY:
        # 未登记媒体不再默默按英国出片：宁可报错，等人补一条映射
        raise PublishError(f"未登记的媒体国家：{source_label}（请在 auto-publish.py 的 COUNTRY 里补一条）")
    country = COUNTRY[source_label]
    category = f"{country}《{source_label}》外刊讲解 第{day}天"
    return {
        "date": date,
        "title_tag": f"{title_en} —— {country}《{source_label}》外刊讲解第{day}天",
        "h1": title_en,
        "source_label": source_label,
        "source_en": source_en,
        "category": category,
        "read_minutes": 12,
        "nav_hint": title_zh[:40],
        "sources_note": f"依据《{source_label}》{date} 报道。",
    }


def next_day(date):
    # 只从已落盘的 content JSON 取上一期天数。批量发布时待办日期里的前一期
    # 可能还在 /tmp 暂存、尚未写入仓库（12-08 取 12-07 就会 FileNotFoundError），
    # 所以不能把 daily-check 待办日期混进来。
    days = []
    for f in (ROOT / "scripts/content").glob("*.json"):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:_\d+)?\.json", f.name)
        if m:
            days.append(m.group(1))
    prev = max((d for d in days if d < date), default=None)
    if not prev:
        raise PublishError("无法推算期次天数")
    c = json.load(open(ROOT / "scripts/content" / f"{prev}.json", encoding="utf-8"))
    m = re.search(r"第\s*(\d+)\s*天", c.get("category", ""))
    if not m:
        raise PublishError(f"上一期 {prev} 无天数标签")
    return int(m.group(1)) + 1


def stage_notes(date, pdf, stage):
    log(f"B 流程：{date} {pdf.name}")
    parsed = stage / "parsed.json"
    dump = stage / "dump.txt"
    py(ROOT / "scripts/parse-notes-pdf.py", pdf, "--out", parsed, "--dump-text", dump)
    p = json.load(open(parsed, encoding="utf-8"))
    # PDF 双栏/重复印刷会让同一词卡在一段内出现两次（如 20261207 的
    # hydration break / P(doom)）。auto_mark 用顺序游标，重复卡会倒退而定位失败。
    # 按词形去重，保留首次出现。
    def dedup_cards(cards):
        seen, out = set(), []
        for c in cards:
            key = str(c.get("w", "")).strip().lower()
            if key and key in seen:
                continue
            seen.add(key)
            out.append(c)
        return out
    p["headline_cards"] = dedup_cards(p.get("headline_cards") or [])
    p["para_cards"] = {k: dedup_cards(v) for k, v in (p.get("para_cards") or {}).items()}
    # make-content-json 从磁盘 parsed 读卡片，必须把去重结果写回，
    # 否则它仍见到重复卡、与 issue 里去重后的 marks 条数对不上。
    json.dump(p, open(parsed, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    title_en, title_zh, deck_en, deck_zh, day = extract_headline(pdf)
    m = re.search(r"【来源：([^】]+)】", pdf.name)
    raw_source = m.group(1) if m else "经济学人"
    source_label = SOURCE_ALIAS.get(raw_source, raw_source)
    day = day or next_day(date)
    common = make_common(date, source_label, title_en, title_zh, day)
    headline_en = title_en + ("|" + deck_en if deck_en else "")
    headline_zh = title_zh + deck_zh
    p["headline_cards"] = sort_cards_by_position(p["headline_cards"], headline_en)
    # 排序结果同步落盘，装配器才能用同序卡片与 marks 配对。
    json.dump(p, open(parsed, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    config = {
        "date": date, "title_tag": common["title_tag"], "h1": common["h1"],
        "source_label": source_label, "category": common["category"],
        "read_minutes": common["read_minutes"], "nav_hint": common["nav_hint"],
        "headline_en": headline_en, "headline_zh": headline_zh,
        "sources_note": common["sources_note"],
        "headline_marks": generate_marks(p["headline_cards"], headline_en),
        "marks": {},
        "mindmap": {"template": "scripts/content/2026-11-21.json", "aria": "", "alt": "", "repl": []},
    }
    # 段号→原文映射：导语段 n=0 不能用 int(n)-1 索引（会落到最后一段）。
    para_en_by_n = {str(pp["n"]): pp["en"] for pp in p["paragraphs"]}
    for pp in p["paragraphs"]:
        n = str(pp["n"])
        cards = p["para_cards"].get(n) or []
        if cards:
            config["marks"][n] = generate_marks(cards, para_en_by_n[n])
    issue = stage / "issue.json"
    json.dump(config, open(issue, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    content = stage / "content.json"
    py(ROOT / "scripts/make-content-json.py", parsed, "--issue", issue, "--out", content)
    c = json.load(open(content, encoding="utf-8"))
    c["mindmap"] = {"aria": "", "alt": "", "svg": "", "img": ""}
    c["audio"] = True
    json.dump(c, open(content, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    # 练习/答案按 skill 的 extract-verbatim.py 逐字还原（含题号、引导语、思考题），不做改写
    ex_pages, an_pages = find_verbatim_pages(pdf)
    py(SKILL_SCRIPTS / "extract-verbatim.py",
       "--pdf", pdf, "--json", content, "--ex-pages", ex_pages,
       "--an-pages", an_pages, "--date", date.replace("-", ""), "--write")
    c = json.load(open(content, encoding="utf-8"))
    for i, para in enumerate(c["paragraphs"], 1):
        marks = para["en_html"].count('<mark class="voc">')
        if marks != len(para["notes"]):
            raise PublishError(f"第 {i} 段词卡 {len(para['notes'])} != 标记 {marks}")
    verify_verbatim(c, pdf)
    audio_dir = stage / "audio"
    py(ROOT / "scripts/gen-paragraph-audio.py", content, audio_dir)
    page = stage / "page.html"
    py(ROOT / "scripts/build-reading-page.py", content, page)
    # 打印档位兜底：只收紧打印态留白，不合段、不改屏幕版式
    if print_page_count(page) > 2:
        c["print_compact"] = True
        json.dump(c, open(content, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        py(ROOT / "scripts/build-reading-page.py", content, page)
        if print_page_count(page) > 2:
            c["print_compact_dense"] = True
            json.dump(c, open(content, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            py(ROOT / "scripts/build-reading-page.py", content, page)
    cards = sum(len(x["notes"]) for x in c["paragraphs"]) + len(c["headline"]["notes"])
    verify_page_stage(page, len(c["paragraphs"]), cards, True, audio_dir)
    return {
        "date": date, "kind": "NOTES", "pdf": str(pdf), "content": c,
        "source_label": source_label, "source_en": common["source_en"],
        "title": title_en, "stage": str(stage), "stage_content": str(content),
        "stage_issue": str(issue), "stage_page": str(page), "stage_audio": str(audio_dir),
        "paras": len(c["paragraphs"]), "cards": cards, "proper": len(c["proper"]),
    }


def stage_preview(date, pdf, stage):
    log(f"A 流程：{date} {pdf.name}")
    title_en, title_zh, deck_en, deck_zh, day = extract_headline(pdf, preview=True)
    paras = extract_preview_paragraphs(pdf)
    # 标题独立成文本块时会被当成正文段；按归一化字面剔除，deck 同理
    skip_norm = {re.sub(r"\s+", "", s) for s in (title_en, deck_en) if s}
    paras = [p for p in paras if re.sub(r"\s+", "", p) not in skip_norm]
    m = re.search(r"【来源：([^】]+)】", pdf.name)
    raw_source = m.group(1) if m else "经济学人"
    source_label = SOURCE_ALIAS.get(raw_source, raw_source)
    day = day or next_day(date)
    common = make_common(date, source_label, title_en, title_zh, day)
    if len(paras) >= 11:
        common["read_minutes"] = 9
    c = {
        "date": date, "title_tag": common["title_tag"], "h1": common["h1"],
        "source_label": source_label, "category": common["category"],
        "read_minutes": common["read_minutes"], "nav_hint": common["nav_hint"],
        "audio": False,
        "headline": {"en_html": "", "zh": "", "notes": []},
        "paragraphs": [{"en_html": p, "zh": "", "notes": []} for p in paras],
        "proper": [], "sources_note": common["sources_note"], "practice": {},
        "mindmap": {"aria": "", "alt": "", "svg": "", "img": ""},
    }
    if len(paras) >= 11 or sum(len(x) for x in paras) >= 5800:
        c["print_compact_dense"] = True
    content = stage / "content.json"
    json.dump(c, open(content, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    skip = [title_en] + ([deck_en] if deck_en else [])
    r = py(SKILL_SCRIPTS / "verify-transcript.py", content, pdf,
           *[x for s in skip for x in ("--skip", s)], check=False)
    if r.returncode != 0:
        raise PublishError("预习版逐字核验失败：" + (r.stdout or "")[-1500:])
    page = stage / "page.html"
    py(ROOT / "scripts/build-reading-page.py", content, page)
    # 打印档位兜底：只收紧打印态留白，不合段、不改屏幕版式
    # （B 流程早已有此兜底，A 流程此前遗漏，长文预习会卡在 3 页）
    if print_page_count(page) > 2:
        c["print_compact"] = True
        json.dump(c, open(content, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        py(ROOT / "scripts/build-reading-page.py", content, page)
        if print_page_count(page) > 2:
            c["print_compact_dense"] = True
            json.dump(c, open(content, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            py(ROOT / "scripts/build-reading-page.py", content, page)
    verify_page_stage(page, len(paras), 0, False)
    return {
        "date": date, "kind": "PREVIEW", "pdf": str(pdf), "content": c,
        "source_label": source_label, "source_en": common["source_en"],
        "title": title_en, "stage": str(stage), "stage_content": str(content),
        "stage_page": str(page), "paras": len(paras), "cards": 0, "proper": 0,
    }


def apply_to_repo(item, no_push=False):
    date = item["date"]
    slot = item.get("slot", 1)
    stem = f"{date}_00{slot}"                    # 第 1 篇沿用 <date>_001，与历史一致
    content_stem = date if slot == 1 else stem   # 第 2 篇起 content JSON 用 <date>_00N
    ym = f"{date[:4]}/{date[5:7]}"
    page_path = ROOT / "articles" / ym / f"{stem}.reading.html"
    content_path = ROOT / "scripts/content" / f"{content_stem}.json"
    issue_path = ROOT / "scripts/content/issues" / f"{content_stem}.json"
    files = [page_path, content_path]
    # 跨月首期时目标月份目录尚不存在，先补齐 articles/YYYY/MM 及 audio 父目录
    page_path.parent.mkdir(parents=True, exist_ok=True)

    # 英文原文相对预习版是否修订：决定索引是否 refresh
    refresh = False
    if item["kind"] == "NOTES" and content_path.exists() and page_path.exists():
        old = json.load(open(content_path, encoding="utf-8"))
        new_en = [strip_tags(p["en_html"]) for p in item["content"]["paragraphs"]]
        old_en = [strip_tags(p.get("en_html", "")) for p in old.get("paragraphs", [])]
        refresh = old_en != new_en
        log(f"索引策略：{'refresh' if refresh else '沿用'}（英文原文{'有' if refresh else '无'}修订）")

    # articles.js 登记
    art = ROOT / "articles.js"
    src = art.read_text(encoding="utf-8")
    if f'fileKey: "{stem}"' not in src:
        entry = (f"      {{\n        title: {json.dumps(item['title'], ensure_ascii=False)},\n"
                 f"        publishDate: \"{date}\",\n        fileKey: \"{stem}\",\n"
                 f"        readingPath: \"/outward-reading/articles/{ym}/{stem}.reading.html\",\n"
                 f"        source: {json.dumps(item['source_en'], ensure_ascii=False)}\n      }},\n")
        marker = "const ARTICLES = [\n"
        if marker not in src:
            raise PublishError("articles.js 找不到 ARTICLES 数组")
        src = src.replace(marker, marker + entry, 1)
        art.write_text(src, encoding="utf-8")
        log(f"articles.js 新增 {stem} 条目")
    files.append(art)

    shutil.copyfile(item["stage_content"], content_path)
    if "stage_issue" in item:
        shutil.copyfile(item["stage_issue"], issue_path)
        files.append(issue_path)
    if "stage_audio" in item:
        audio_target = ROOT / "articles" / ym / "audio" / date
        if audio_target.exists():
            shutil.rmtree(audio_target)
        shutil.copytree(item["stage_audio"], audio_target)
        files.extend(sorted(audio_target.glob("*.m4a")))
    shutil.copyfile(item["stage_page"], page_path)

    py(ROOT / "scripts/inject-seq-nav.py", date)
    py(ROOT / "scripts/patch-back-cal.py", page_path)
    # 跨月首期时上一期在另一月份目录，必须全局查找，否则线上翻页链断在本期
    all_pages = sorted((ROOT / "articles").glob("*/*/*.reading.html"),
                       key=lambda p: (p.stem[:10], p.stem))
    earlier = [p for p in all_pages if p.stem[:10] < date]
    if earlier:
        prev_page = earlier[-1]
        py(ROOT / "scripts/patch-back-cal.py", prev_page)
        # inject-seq-nav 会改上一期的 next，必须一并提交，否则线上翻页链断在本期
        files.append(prev_page)
    idx_args = ["--refresh", date] if refresh else []
    py(ROOT / "scripts/sync-search-index.py", *idx_args)
    run(["node", "--check", "articles.js"])
    run(["node", "--check", "search-index.js"])
    files.extend([ROOT / "index.html", ROOT / "search-index.js"])
    files = list(dict.fromkeys(files))

    kind_cn = "完整笔记" if item["kind"] == "NOTES" else "预习原文"
    audio_cn = "含音频" if item["kind"] == "NOTES" else "无音频"
    slot_cn = f" 第{slot}篇" if slot > 1 else ""
    msg = (f"{date}{slot_cn} {kind_cn}上线：{item['title'][:48]}，{item['paras']}段/"
           f"{item['cards']}词卡/{item['proper']}专名，{audio_cn}（无人值守脚本）")
    run(["git", "add", *[str(f) for f in files]])
    r = run(["git", "commit", "-m", msg], check=False)
    if r.returncode != 0:
        log("git commit 返回非 0：" + (r.stdout + r.stderr)[-800:])
    else:
        log("已提交：" + msg)

    if no_push:
        log("--no-push：跳过推送与线上核验")
        return {"committed": True, "pushed": False}
    pushed = False
    for i in range(1, 9):
        r = run(["git", "push", "origin", "main"], check=False)
        if r.returncode == 0:
            pushed = True
            log(f"推送成功（第 {i} 次）")
            break
        log(f"推送第 {i} 次失败：{(r.stderr or '').strip().splitlines()[-1:]}")
        if i < 8:
            time.sleep(10)
    if not pushed:
        return {"committed": True, "pushed": False, "error": "推送失败，提交已保留"}
    time.sleep(65)
    online = "https://taciloquy.github.io/outward-reading/articles/" + f"{ym}/{stem}.reading.html"
    r = subprocess.run([CHROME, "--headless", "--no-sandbox", "--disable-gpu",
                        "--dump-dom", "--virtual-time-budget=15000", online],
                       capture_output=True, text=True)
    dom = r.stdout or ""
    ok = (item["title"] in dom
          and len(re.findall(r'class="en-block en"', dom)) == item["paras"])
    log(f"线上核验：{'通过' if ok else '失败'} {online}")
    return {"committed": True, "pushed": True, "online_ok": ok, "url": online}


def scan_handmap_window():
    """C 章节：新期次无骨架直接跳过；历史期次只报告，不出图。"""
    today = dt.date.today()
    notes = []
    for delta in (-1, 0, 1):
        d = (today + dt.timedelta(days=delta)).isoformat()
        outline = ROOT / "scripts/content/outlines" / f"{d}.json"
        if not outline.exists():
            continue
        g = py(ROOT / "scripts/mm-gate.py", "--date", d, "--stage", "handmap", check=False)
        page = ROOT / "articles" / f"{d[:4]}/{d[5:7]}" / f"{d}_001.reading.html"
        if g.returncode == 0 and page.exists() and "手绘版</button>" not in page.read_text(encoding="utf-8"):
            notes.append(f"{d} 骨架已确认但缺手绘版：脚本不调用图像生成，留待人工处理")
    return notes


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="正式写仓库并提交推送；默认只 dry-run")
    ap.add_argument("--force-date", help="演练/强制处理指定日期（跳过 daily-check 清单）")
    ap.add_argument("--slot", type=int, default=1, help="同日多篇时的页面序号（_001/_002…），默认 1")
    ap.add_argument("--pdf-name", help="同日多篇时指定源 PDF 文件名子串（须唯一命中）")
    ap.add_argument("--no-push", action="store_true", help="提交但不推送（演练用）")
    ap.add_argument("--status-file", default=str(STATUS_PATH))
    args = ap.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("已有实例在运行，退出")
        return 0

    result = {"started": dt.datetime.now().isoformat(timespec="seconds"),
              "apply": args.apply, "items": [], "errors": [], "handmap": []}
    try:
        if not PDF_ROOT.exists():
            raise PublishError(f"源盘未挂载：{PDF_ROOT}")
        if args.force_date:
            dates = [(args.force_date, "FORCED")]
        else:
            r = py(ROOT / "scripts/daily-check.py")
            dates = parse_todo(r.stdout or "")
        log("待处理：" + (", ".join(f"{d}:{t}" for d, t in dates) or "无"))
        for date, todo in dates:
            preview_pdf, notes_pdf = find_pdfs(date, pdf_name=args.pdf_name)
            kind, why = decide_type(date, notes_pdf, preview_pdf, forced=bool(args.force_date))
            if kind == "SKIP":
                log(f"{date} 已发布且 PDF 未更新，跳过")
                continue
            if kind == "ERROR":
                raise PublishError(f"{date} 闸门不通过：{why[-600:]}")
            pdf = notes_pdf if kind == "NOTES" else preview_pdf
            if not pdf:
                raise PublishError(f"{date} 无可用 PDF")
            with tempfile.TemporaryDirectory(prefix="auto-publish-") as td:
                stage = Path(td)
                item = stage_notes(date, pdf, stage) if kind == "NOTES" else stage_preview(date, pdf, stage)
                item["slot"] = args.slot
                item["why"] = why.strip().splitlines()[-1] if why.strip() else ""
                if args.apply:
                    item.update(apply_to_repo(item, no_push=args.no_push))
                else:
                    log(f"dry-run：{date} 全部核验通过，未写仓库")
                result["items"].append({k: v for k, v in item.items()
                                        if k not in ("content", "stage", "stage_content",
                                                     "stage_issue", "stage_page", "stage_audio")})
        result["handmap"] = scan_handmap_window()
        for n in result["handmap"]:
            log("C 章节提示：" + n)
        status = 0
    except PublishError as e:
        result["errors"].append(str(e))
        log("异常停止：" + str(e))
        status = 2
    except Exception as e:
        result["errors"].append(repr(e))
        log("未预期异常：" + repr(e))
        status = 3
    finally:
        result["finished"] = dt.datetime.now().isoformat(timespec="seconds")
        json.dump(result, open(args.status_file, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        fcntl.flock(lock, fcntl.LOCK_UN)
    return status


if __name__ == "__main__":
    sys.exit(main())
