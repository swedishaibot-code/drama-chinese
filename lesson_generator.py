#!/usr/bin/env python3
"""
lesson_generator.py
C-Drama 追剧口语分级课程 · 统一生产引擎（暂存区模式）。

定位与边界：
1. 数据与逻辑分离（静态配置、大纲词库全部外置到 `drama_cache/`，脚本只保留纯执行引擎）：
   - `drama_cache/curriculum_catalog.json`：5大类 × 75小类大纲、教学目标、检索种子与文化注释模板
   - `drama_cache/builtin_lexicon_seeds.json`：内置基础词典、非名词过滤表、名词后缀、口语高频释义与兜底繁简映射表
   - `drama_cache/local_lexicon.json` / `custom_*.json` / `auto_translated_expressions.json` / `local_py_translations.json`：动态词库与翻译缓存
   - `drama_cache/drama_catalog_index.json` / `drama_blacklist.json` / `bad_videos.json` / `dynamic_cdramas.json`：剧集索引与冷却黑名单缓存
2. 严格隔离发布：所有产出的课程一律写入 `drama_staging/<level>/<lesson_id>/lesson.json`（标记 `pending_confirmation`），
   同步维护 `drama_staging/staging_manifest.json`；**绝不直接写入 `drama_fetched/`**。
3. 职责分离：已生成草稿的审核、编辑、删除、批量批准发布等操作全部交给后续 `lesson_approve.py` 执行。
"""

import argparse
import hashlib
import html as _html
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv()
except ImportError:
    pass

try:
    from pypinyin import pinyin as _pypinyin, Style as _PyPinyinStyle
except ImportError:
    _pypinyin = None
    _PyPinyinStyle = None

try:
    import yt_dlp as _yt_dlp
except ImportError:
    _yt_dlp = None

try:
    from youtube_transcript_api import YouTubeTranscriptApi as _YouTubeTranscriptApi
except ImportError:
    _YouTubeTranscriptApi = None

try:
    from build_noun_lexicons import (
        BOUNDARY_LEXICON_PATH,
        HIGH_FREQ_NOUNS_PATH,
        generate_both_lexicons,
    )
except ImportError:
    BOUNDARY_LEXICON_PATH = Path("drama_cache/boundary_filter_lexicon.json")
    HIGH_FREQ_NOUNS_PATH = Path("drama_cache/high_freq_nouns_lexicon.json")
    generate_both_lexicons = None

try:
    import opencc as _opencc
except ImportError:
    _opencc = None

try:
    import zhconv as _zhconv
except ImportError:
    _zhconv = None


CACHE_ROOT = Path("drama_cache")
SRC_ROOT = Path("drama_lessons_src")
OUT_ROOT = Path("drama_fetched")
STAGING_ROOT = Path("drama_staging")

CURRICULUM_CATALOG_PATH = CACHE_ROOT / "curriculum_catalog.json"
BUILTIN_LEXICON_SEEDS_PATH = CACHE_ROOT / "builtin_lexicon_seeds.json"
LOCAL_LEXICON_PATH = CACHE_ROOT / "local_lexicon.json"
CUSTOM_LEXICON_PATH = CACHE_ROOT / "custom_lexicon.json"
CUSTOM_BOUNDARY_PATH = CACHE_ROOT / "custom_boundary_filter.json"
CUSTOM_NOUNS_PATH = CACHE_ROOT / "custom_nouns.json"
AUTO_TRANSLATED_CACHE_PATH = CACHE_ROOT / "auto_translated_expressions.json"
LOCAL_PY_TRANSLATION_CACHE_PATH = CACHE_ROOT / "local_py_translations.json"
DYNAMIC_DRAMAS_CACHE = CACHE_ROOT / "dynamic_cdramas.json"
BAD_VIDEOS_CACHE = CACHE_ROOT / "bad_videos.json"
DRAMA_CATALOG_INDEX_PATH = CACHE_ROOT / "drama_catalog_index.json"
DRAMA_BLACKLIST_PATH = CACHE_ROOT / "drama_blacklist.json"
STAGING_MANIFEST_PATH = STAGING_ROOT / "staging_manifest.json"

DEFAULT_COOKIE_BROWSER = os.environ.get("YTDLP_COOKIE_BROWSER", "none").strip()
DEFAULT_COOKIE_FILE = os.environ.get("YTDLP_COOKIE_FILE", "").strip()
DEFAULT_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

_T2S_CONVERTER = None
_T2S_WARNED = False
_FALLBACK_T2S_MAP: Optional[dict[int, str]] = None
_BUILTIN_SEEDS_CACHE: Optional[dict] = None


def _load_json_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"⚠️  读取缓存/配置文件失败 ({path}): {e}")
        return {}


def _get_builtin_seeds() -> dict:
    global _BUILTIN_SEEDS_CACHE
    if _BUILTIN_SEEDS_CACHE is None:
        _BUILTIN_SEEDS_CACHE = _load_json_dict(BUILTIN_LEXICON_SEEDS_PATH)
    return _BUILTIN_SEEDS_CACHE


def _get_fallback_t2s_map() -> dict[int, object]:
    global _FALLBACK_T2S_MAP
    if _FALLBACK_T2S_MAP is None:
        raw_map = _get_builtin_seeds().get("fallback_t2s_map") or {}
        _FALLBACK_T2S_MAP = str.maketrans(
            {str(k): str(v) for k, v in raw_map.items() if len(str(k)) == 1}
        )
    return _FALLBACK_T2S_MAP


def to_simplified_chinese(text: str) -> str:
    """将文本统一转换为简体中文（优先 OpenCC t2s，其次 zhconv，最后外部映射表兜底）。"""
    global _T2S_CONVERTER, _T2S_WARNED
    s = str(text or "")
    if not s or not CHINESE_CHAR_RE.search(s):
        return s

    if _opencc is not None:
        if _T2S_CONVERTER is None:
            _T2S_CONVERTER = _opencc.OpenCC("t2s")
        return _T2S_CONVERTER.convert(s)

    if _zhconv is not None:
        return _zhconv.convert(s, "zh-cn")

    if not _T2S_WARNED:
        _T2S_WARNED = True
        print("ℹ️  未检测到 opencc / zhconv，已启用外部繁简映射兜底；建议安装 opencc-python-reimplemented 以获得最完整转换。")
    return s.translate(_get_fallback_t2s_map())


def _load_curriculum_and_culture() -> tuple[dict, list[tuple[list[str], str, str]]]:
    data = _load_json_dict(CURRICULUM_CATALOG_PATH)
    catalog = data.get("curriculum") if isinstance(data.get("curriculum"), dict) else {}
    notes_raw = data.get("culture_notes") if isinstance(data.get("culture_notes"), list) else []
    notes: list[tuple[list[str], str, str]] = []
    for item in notes_raw:
        if isinstance(item, dict):
            kws = [str(x).strip() for x in (item.get("keywords") or []) if str(x).strip()]
            notes.append((kws, str(item.get("title_en") or ""), str(item.get("body_en") or "")))
        elif isinstance(item, (list, tuple)) and len(item) >= 3:
            notes.append((list(item[0]), str(item[1]), str(item[2])))
    if not catalog:
        raise FileNotFoundError(
            f"缺少课程大纲配置文件: {CURRICULUM_CATALOG_PATH}，请确保 drama_cache/curriculum_catalog.json 已放置到位。"
        )
    return catalog, notes


CURRICULUM_CATALOG, CULTURE_NOTES_DB = _load_curriculum_and_culture()

LOCAL_LEXICON: dict[str, tuple[str, str]] = {}
LOCAL_LEXICON_POS: dict[str, str] = {}
STOP_TOKENS: set[str] = set()
STOP_EDGE_CHARS: set[str] = set()
COMMON_NOUN_WORDS: dict[str, tuple[str, str]] = {}
VERB_PHRASE_SUFFIXES: tuple[str, ...] = ()

BUILTIN_STOP_EDGE_CHARS = set(
    "的了在是我有和就人都不一上也很到说要去你会着没有看好自己这那把被让给对从向往跟同与及或而但可却只才又再更最挺太真好很非常极其绝对已经曾经正在将要快刚还都也全总每各某本该此其之乎者也啊呀呢吧嘛哦哟哈唉嘿喂嗯个只条件双副套批群堆块片张把口位名家种样类些点滴句"
)
ADV_OR_VERB_PREFIX_CHARS = set("很太挺真好最更挺乱胡瞎偷抢买卖吃喝拿放找扔看听讲说问打走跑来去进出上下开关等别莫休勿教要跟和与向对从把被让给")
FUNC_TAIL_CHARS = set("的了着过吗呢吧啊呀哦哈嘛呗啦罢之其者所而则若虽但可却又还也都在里中内外前后左右上下的们")
TRAILING_VERB_CHARS = set("吵闹打骂提说讲问看听想做去来跑走叫喊哭笑抱怨争辩解释")

BUILTIN_NON_NOUN_WORDS: set[str] = set()
BUILTIN_NOUN_ENDINGS: tuple[str, ...] = ()
BUILTIN_KNOWN_NOUNS: dict[str, tuple[str, str]] = {}
_COMMON_SPOKEN_GLOSSES: dict[str, tuple[str, str]] = {}


def _load_builtin_lexicon_seeds() -> None:
    global BUILTIN_NON_NOUN_WORDS, BUILTIN_NOUN_ENDINGS, BUILTIN_KNOWN_NOUNS, _COMMON_SPOKEN_GLOSSES
    seeds = _get_builtin_seeds()
    BUILTIN_NON_NOUN_WORDS = {str(x).strip() for x in (seeds.get("non_noun_words") or []) if str(x).strip()}
    BUILTIN_NOUN_ENDINGS = tuple(str(x).strip() for x in (seeds.get("noun_endings") or []) if str(x).strip())

    kn_map: dict[str, tuple[str, str]] = {}
    for w, info in (seeds.get("known_nouns") or {}).items():
        if isinstance(info, dict) and info.get("en"):
            kn_map[str(w).strip()] = (str(info["en"]).strip(), str(info.get("sv") or info["en"]).strip())
        elif isinstance(info, (list, tuple)) and len(info) >= 2:
            kn_map[str(w).strip()] = (str(info[0]).strip(), str(info[1]).strip())
    BUILTIN_KNOWN_NOUNS = kn_map

    sg_map: dict[str, tuple[str, str]] = {}
    for w, info in (seeds.get("common_spoken_glosses") or {}).items():
        if isinstance(info, dict) and info.get("en"):
            sg_map[str(w).strip()] = (str(info["en"]).strip(), str(info.get("sv") or info["en"]).strip())
        elif isinstance(info, (list, tuple)) and len(info) >= 2:
            sg_map[str(w).strip()] = (str(info[0]).strip(), str(info[1]).strip())
    _COMMON_SPOKEN_GLOSSES = sg_map


_load_builtin_lexicon_seeds()
def _get_gemini_model(level_code: str = "") -> str:
    """支持全局 GEMINI_MODEL 覆盖，未设置时默认使用当前可用列表中的 gemini-3.8-flash。"""
    env_model = os.environ.get("GEMINI_MODEL", "").strip()
    if env_model:
        return env_model.removeprefix("models/")
    return DEFAULT_GEMINI_MODEL.removeprefix("models/")


def _sync_lexicons_into_runtime(ensure_files: bool = True) -> None:
    """仅从 drama_cache/ 下的外部 JSON 词库加载并自动合并 custom_*.json 扩展词表。"""
    global LOCAL_LEXICON, LOCAL_LEXICON_POS, STOP_TOKENS, STOP_EDGE_CHARS, VERB_PHRASE_SUFFIXES, COMMON_NOUN_WORDS

    if ensure_files and (not BOUNDARY_LEXICON_PATH.exists() or not HIGH_FREQ_NOUNS_PATH.exists()):
        if callable(generate_both_lexicons):
            generate_both_lexicons(
                boundary_out=BOUNDARY_LEXICON_PATH,
                nouns_out=HIGH_FREQ_NOUNS_PATH,
                scan_lessons=OUT_ROOT.exists(),
            )

    merged_lex: dict[str, tuple[str, str]] = {}
    merged_pos: dict[str, str] = {}
    for path in (LOCAL_LEXICON_PATH, CUSTOM_LEXICON_PATH):
        raw = _load_json_dict(path)
        for word, info in raw.items():
            w = str(word).strip()
            if not w:
                continue
            if isinstance(info, dict):
                merged_lex[w] = (str(info.get("en") or "").strip(), str(info.get("sv") or "").strip())
                if info.get("pos"):
                    merged_pos[w] = str(info["pos"]).strip()
            elif isinstance(info, (list, tuple)) and len(info) >= 2:
                merged_lex[w] = (str(info[0]).strip(), str(info[1]).strip())
    LOCAL_LEXICON = merged_lex
    LOCAL_LEXICON_POS = merged_pos

    st_set: set[str] = set()
    edge_set: set[str] = set()
    suf_set: set[str] = set()
    for path in (BOUNDARY_LEXICON_PATH, CUSTOM_BOUNDARY_PATH):
        b_data = _load_json_dict(path)
        if not b_data:
            continue
        st_set.update(str(x).strip() for x in (b_data.get("stop_tokens") or []) if str(x).strip())
        edge_raw = b_data.get("edge_chars") or ""
        if isinstance(edge_raw, list):
            edge_set.update("".join(str(x).strip() for x in edge_raw))
        else:
            edge_set.update(str(edge_raw).strip())
        suf_set.update(str(x).strip() for x in (b_data.get("verb_suffixes") or []) if str(x).strip())

    STOP_TOKENS = st_set
    STOP_EDGE_CHARS = edge_set
    VERB_PHRASE_SUFFIXES = tuple(sorted(suf_set, key=lambda s: (-len(s), s)))

    merged_nouns: dict[str, tuple[str, str]] = {}
    for path in (HIGH_FREQ_NOUNS_PATH, CUSTOM_NOUNS_PATH):
        n_data = _load_json_dict(path)
        nouns_obj = n_data.get("nouns") if isinstance(n_data.get("nouns"), dict) else n_data
        if not isinstance(nouns_obj, dict):
            continue
        for word, info in nouns_obj.items():
            w = str(word).strip()
            if not w:
                continue
            if isinstance(info, dict):
                en_g = str(info.get("en") or f"Noun ({w})").strip()
                sv_g = str(info.get("sv") or f"Substantiv ({w})").strip()
                merged_nouns[w] = (en_g, sv_g)
            elif isinstance(info, (list, tuple)) and len(info) >= 2:
                merged_nouns[w] = (str(info[0]).strip(), str(info[1]).strip())
    COMMON_NOUN_WORDS = merged_nouns

def _all_known_nouns_map() -> dict[str, tuple[str, str]]:
    merged = dict(BUILTIN_KNOWN_NOUNS)
    merged.update(COMMON_NOUN_WORDS)
    return merged

def _strip_non_noun_affixes(token: str) -> str:
    """剥离量词/称谓谓语/虚词/轻动词前缀或后缀，还原纯粹独立名词或词条。"""
    w = re.sub(r"[^\u4e00-\u9fff]", "", str(token or ""))
    if not w:
        return ""
    known = _all_known_nouns_map()
    if w in known and w not in BUILTIN_NON_NOUN_WORDS:
        return w

    for cand in sorted(known.keys(), key=lambda s: -len(s)):
        if len(cand) >= 2 and cand in w and cand not in BUILTIN_NON_NOUN_WORDS:
            if w.endswith(cand) and len(w) - len(cand) <= 2:
                return cand
            if w.startswith(cand) and len(w) - len(cand) <= 2:
                rest = w[len(cand):]
                if rest and all(ch in TRAILING_VERB_CHARS | FUNC_TAIL_CHARS for ch in rest):
                    return cand

    changed = True
    while changed and len(w) > 2:
        changed = False
        if w[0] in BUILTIN_STOP_EDGE_CHARS or w[0] in STOP_EDGE_CHARS or w[0] in ADV_OR_VERB_PREFIX_CHARS:
            w = w[1:]
            changed = True
            continue
        if w[-1] in FUNC_TAIL_CHARS or w[-1] in BUILTIN_STOP_EDGE_CHARS or w[-1] in STOP_EDGE_CHARS:
            w = w[:-1]
            changed = True
            continue
        if len(w) >= 3 and w[-1] in TRAILING_VERB_CHARS and not w.endswith(("老师", "大夫", "律师", "厨师", "技师")):
            w = w[:-1]
            changed = True
            continue
        for loc_suf in ("里面", "外面", "上面", "下面", "旁边", "中间", "之中", "之内", "之外", "里头", "外头"):
            if w.endswith(loc_suf) and len(w) - len(loc_suf) >= 2:
                w = w[:-len(loc_suf)]
                changed = True
                break
    if w in BUILTIN_NON_NOUN_WORDS:
        return ""
    return w

def _is_learnable_vocab_candidate(word: str) -> bool:
    w = re.sub(r"[^\u4e00-\u9fff]", "", str(word or ""))
    if len(w) < 2 or len(w) > 6:
        return False
    if w in STOP_TOKENS or w in BUILTIN_NON_NOUN_WORDS:
        return False
    if w[0] in STOP_EDGE_CHARS or w[-1] in STOP_EDGE_CHARS:
        return False
    if w[0] in BUILTIN_STOP_EDGE_CHARS or w[-1] in BUILTIN_STOP_EDGE_CHARS:
        return False
    if w[0] in ADV_OR_VERB_PREFIX_CHARS or w[-1] in FUNC_TAIL_CHARS:
        return False
    if any(w.endswith(suf) for suf in VERB_PHRASE_SUFFIXES):
        return False
    if len(set(w)) == 1:
        return False
    if len(w) == 4 and w[0] == w[1] and w[2] == w[3]:
        return False
    return True

def _looks_like_noun(word: str, pos_hint: str = "") -> bool:
    w = re.sub(r"[^\u4e00-\u9fff]", "", str(word or ""))
    if not w or w in STOP_TOKENS or w in BUILTIN_NON_NOUN_WORDS:
        return False
    known = _all_known_nouns_map()
    if w in known and len(w) >= 2:
        return True
    if not _is_learnable_vocab_candidate(w):
        return False
    if any(w.endswith(end) for end in BUILTIN_NOUN_ENDINGS):
        return True
    hint = (pos_hint or LOCAL_LEXICON_POS.get(w, "")).strip().lower()
    if any(tag in hint for tag in ("noun", "名词", "n.", "nn", "np")):
        return True
    if any(tag in hint for tag in ("verb", "动词", "adj", "形容词", "adv", "副词", "idiom", "成语", "phrase", "pron", "代词", "conj", "连词")):
        return False
    if w in LOCAL_LEXICON:
        en_gloss = LOCAL_LEXICON[w][0].lower()
        if en_gloss.startswith(("to ", "be ", "have ", "feel ", "take ", "pay ", "order ", "go ", "stay ", "lose ", "let ", "make ", "suffer ", "advance ", "turn ", "retreat ", "undergo ", "drink ")):
            return False
        return True
    return False

CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

YT_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|/embed/|/shorts/)?([A-Za-z0-9_-]{11})")

OFFICIAL_DRAMA_CHANNELS = (
    "腾讯视频", "WeTV", "Tencent Video",
    "爱奇艺", "iQIYI", "爱奇艺华语剧场",
    "优酷", "Youku", "优酷华语剧场", "YOUKU English",
    "芒果TV", "MangoTV", "Mango TV", "芒果TV季风频道",
    "NewTV热播剧场", "NewTV",
    "华语情感剧场",
    "陆剧经典",
    "正午阳光", "华策", "Huace", "柠萌", "耀客", "GTV八大剧场", "中视",
)

RECAP_OR_CLIP_NOISE_PATTERNS = (
    r"\d+\s*分钟", r"几分钟", r"一口气看完", r"一文看懂", r"全集解说", r"剧情解说",
    r"剧评", r"影评", r"盘点", r"混剪", r"剪辑版", r"精彩看点", r"高能片段", r"花絮",
    r"预告", r"片花", r"OST", r"主题曲", r"片尾曲", r"插曲", r"MV", r"reaction",
    r"recap", r"summary", r"explained", r"minutes", r"shorts", r"#shorts",
)

MIN_FULL_EPISODE_SEC = 900

def is_official_drama_channel(channel_name: str, title: str = "") -> bool:
    ch = (channel_name or "").strip()
    if not ch:
        return False
    if any(k.lower() in ch.lower() for k in OFFICIAL_DRAMA_CHANNELS):
        return True
    return False

def is_recap_or_short_clip_candidate(cand: dict, min_duration_sec: int = MIN_FULL_EPISODE_SEC) -> tuple[bool, str]:
    title = (cand.get("title") or "").strip()
    channel = (cand.get("channel") or "").strip()
    dur = int(cand.get("duration") or 0)

    if 0 < dur < min_duration_sec:
        return True, f"duration_{dur}s_below_{min_duration_sec}s"

    combined = f"{title} {channel}"
    for pat in RECAP_OR_CLIP_NOISE_PATTERNS:
        if re.search(pat, combined, re.IGNORECASE):
            return True, f"noise_pattern:{pat}"

    return False, ""

def _polite_sleep(min_sec: float = 1.6, max_sec: float = 3.8):
    time.sleep(random.uniform(min_sec, max_sec))

def _is_transient_yt_block(err_msg: str) -> bool:
    low = (err_msg or "").lower()
    return any(k in low for k in (
        "page needs to be reloaded",
        "too many requests",
        "429",
        "sign in to confirm",
        "try again later",
    ))

def _load_bad_videos() -> dict:
    if not BAD_VIDEOS_CACHE.exists():
        return {}
    try:
        data = json.loads(BAD_VIDEOS_CACHE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _save_bad_videos(store: dict):
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    BAD_VIDEOS_CACHE.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")

def is_video_in_cooldown(video_id: str, cooldown_sec: float = 21600.0) -> tuple[bool, str]:
    store = _load_bad_videos()
    rec = store.get(f"youtube:{video_id}")
    if not isinstance(rec, dict):
        return False, ""
    ts = float(rec.get("ts", 0.0))
    if time.time() - ts < cooldown_sec:
        return True, str(rec.get("reason") or "cached failure")
    return False, ""

def mark_video_bad(video_id: str, reason: str):
    if not video_id:
        return
    store = _load_bad_videos()
    store[f"youtube:{video_id}"] = {
        "ts": time.time(),
        "reason": (reason or "")[:160],
    }
    _save_bad_videos(store)

def format_sec_to_mmss(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    return f"{sec // 60:02d}:{sec % 60:02d}"

def build_youtube_search_url(query: str) -> str:
    return f"https://www.youtube.com/results?search_query={urllib.parse.quote(query.strip())}"

def extract_video_id(url_or_id: str) -> str:
    s = (url_or_id or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    m = YT_VIDEO_ID_RE.search(s)
    return m.group(1) if m else ""

def _cookie_tuple(cookie_browser: Optional[str]) -> Optional[tuple]:
    b = (cookie_browser if cookie_browser is not None else DEFAULT_COOKIE_BROWSER or "").strip().lower()
    if not b or b in ("none", "off", "false", "0"):
        return None
    return (b,)

def _apply_cookies_to_opts(
    ydl_opts: dict,
    cookie_browser: Optional[str],
    cookie_file: Optional[str] = None,
):
    cfile = (cookie_file if cookie_file is not None else DEFAULT_COOKIE_FILE or "").strip()
    if cfile:
        p = Path(cfile)
        if p.exists() and p.is_file():
            ydl_opts["cookiefile"] = str(p)
            return
    cookies = _cookie_tuple(cookie_browser)
    if cookies:
        ydl_opts["cookiesfrombrowser"] = cookies

def compute_pinyin(text: str) -> str:
    if _pypinyin is not None and _PyPinyinStyle is not None:
        py_list = _pypinyin(text, style=_PyPinyinStyle.TONE, heteronym=False)
        return " ".join(item[0] for item in py_list)
    return ""

def format_level_description(level_cfg: dict, lang: str = "zh") -> str:
    hsk = level_cfg.get("hsk", "")
    if lang == "en":
        desc = level_cfg.get("short_en") or level_cfg.get("name_en", "")
    elif lang == "sv":
        desc = level_cfg.get("short_sv") or level_cfg.get("name_sv", "")
    else:
        desc = level_cfg.get("short_zh") or level_cfg.get("name_zh", "")
    return f"{desc} ({hsk})" if hsk and f"({hsk})" not in desc else desc

def discover_levels() -> list[str]:
    levels = list(CURRICULUM_CATALOG.keys())
    for root in (SRC_ROOT, OUT_ROOT):
        if root.exists():
            for child in sorted(root.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and child.name not in levels:
                    levels.append(child.name)
    return levels

def _clip_fingerprint(texts: list[str]) -> str:
    normalized = "".join(re.sub(r"\s+", "", t or "") for t in texts)
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()

def collect_existing_clips_registry() -> dict:
    registry = {
        "by_video_id": {},
        "fingerprints": set(),
        "lesson_ids": set(),
        "covered_level_topics": set(),
    }
    if not OUT_ROOT.exists():
        return registry

    for lesson_file in sorted(OUT_ROOT.glob("*/*/lesson.json")):
        try:
            data = json.loads(lesson_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        lid = str(data.get("id") or lesson_file.parent.name).strip()
        lvl = str(data.get("level") or lesson_file.parent.parent.name).strip()
        topic_no = int(data.get("topic_no") or 0)
        drama = data.get("drama") or {}
        vid = str(drama.get("youtube_video_id") or "").strip()
        st = float(drama.get("youtube_start_sec") or 0.0)
        ed = float(drama.get("youtube_end_sec") or (st + 30.0))
        dlg = data.get("dialogue") or []
        fp = _clip_fingerprint([str(x.get("zh") or "") for x in dlg])

        if lid:
            registry["lesson_ids"].add(lid)
        if fp:
            registry["fingerprints"].add(fp)
        if lvl and topic_no:
            registry["covered_level_topics"].add((lvl, topic_no))

        if vid:
            registry["by_video_id"].setdefault(vid, []).append({
                "start": st,
                "end": ed,
                "fp": fp,
                "lesson_id": lid,
                "level": lvl,
                "topic_no": topic_no,
            })

    return registry

def _is_clip_duplicate(win: list[dict], video_id: str, registry: dict, session_ranges: list[tuple[float, float]]) -> bool:
    if not win:
        return True
    st = float(win[0]["start"])
    ed = float(win[-1]["end"])
    fp = _clip_fingerprint([str(s.get("text") or "") for s in win])

    if fp in registry["fingerprints"]:
        return True

    for u_st, u_ed in session_ranges:
        if not (ed + 25.0 < u_st or st - 25.0 > u_ed):
            return True

    for hist in registry["by_video_id"].get(video_id) or []:
        h_st = float(hist["start"])
        h_ed = float(hist["end"])
        if hist.get("fp") and hist["fp"] == fp:
            return True
        if not (ed + 20.0 < h_st or st - 20.0 > h_ed):
            return True

    return False

def _extract_drama_query_from_title(title: str, seed_query: str) -> str:
    m = re.search(r"《([^》]{2,20})》", title)
    if m:
        name = m.group(1).strip()
        return f"{name} 第1集 FULL"
    cleaned = re.sub(r"\[[^\]]*\]|\([^\)]*\)|【[^】]*】", " ", title)
    cleaned = re.sub(r"(?i)\b(EP\d+|E\d+|FULL|HD|1080P|4K|优酷|YOUKU|腾讯|芒果|爱奇艺|第\d+集|全集|预告|花絮)\b", " ", cleaned)
    cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,10}", cleaned)
    for ch in cjk_chunks:
        if ch not in {"大陆电视剧", "国产剧", "电视剧", "中字", "官方", "超清", "抢先看"}:
            return f"{ch} 第1集 FULL"
    return seed_query

def discover_latest_cdramas_dynamic(
    level_code: str,
    refresh: bool = False,
    max_per_level: int = 4,
) -> list[dict]:
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    cache_key = f"{level_code}:youtube"
    cached_store = {}
    if DYNAMIC_DRAMAS_CACHE.exists() and not refresh:
        try:
            cached_store = json.loads(DYNAMIC_DRAMAS_CACHE.read_text(encoding="utf-8"))
        except Exception:
            cached_store = {}

    entry = cached_store.get(cache_key)
    if entry and not refresh and (time.time() - float(entry.get("fetched_at", 0)) < 86400):
        items = entry.get("items") or []
        if items:
            return items[:max_per_level]

    lvl_cfg = CURRICULUM_CATALOG.get(level_code) or CURRICULUM_CATALOG["level1"]
    seeds = list(lvl_cfg.get("discovery_seeds") or ["大陆电视剧 最新 第1集 FULL"])

    discovered = []
    seen_queries = set()
    for i, seed in enumerate(seeds):
        if i > 0:
            _polite_sleep(1.5, 3.0)
        candidates = search_candidate_videos(seed, max_results=6)
        if not candidates:
            candidates = _search_youtube_public_html(seed, max_results=6)
        for cand in candidates:
            if not is_official_drama_channel(cand.get("channel", ""), cand.get("title", "")):
                continue
            vtitle = cand.get("title") or ""
            q = _extract_drama_query_from_title(vtitle, seed)
            if q in seen_queries:
                continue
            seen_queries.add(q)
            discovered.append({
                "platform": "youtube",
                "query": q,
                "video_id": cand.get("video_id", ""),
                "sample_title": vtitle,
                "source_seed": seed,
            })
            if len(discovered) >= max_per_level:
                break
        if len(discovered) >= max_per_level:
            break

    if not discovered:
        discovered = [{"platform": "youtube", "query": s, "video_id": "", "sample_title": s, "source_seed": s} for s in seeds[:max_per_level]]

    cached_store[cache_key] = {
        "fetched_at": time.time(),
        "items": discovered,
    }
    DYNAMIC_DRAMAS_CACHE.write_text(json.dumps(cached_store, ensure_ascii=False, indent=2), encoding="utf-8")
    return discovered[:max_per_level]

def search_candidate_videos(query: str, max_results: int = 5) -> list[dict]:
    if _yt_dlp is None:
        raise RuntimeError(
            "未检测到 yt-dlp。请先在终端运行: python3 -m pip install -U yt-dlp youtube-transcript-api pypinyin"
        )

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "ignoreerrors": True,
    }
    candidates = []
    try:
        with _yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch{max_results}:{query}", download=False)
            for entry in (info or {}).get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                vid = (entry.get("id") or "").strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                    continue
                candidates.append({
                    "platform": "youtube",
                    "video_id": vid,
                    "title": str(entry.get("title") or "").strip(),
                    "channel": str(entry.get("channel") or entry.get("uploader") or "").strip(),
                    "duration": int(entry.get("duration") or 0),
                    "url": f"https://www.youtube.com/watch?v={vid}",
                })
    except Exception as e:
        print(f"   ⚠️  yt-dlp 搜索遇到限制或异常（{e}），尝试公开检索回退...")
    return candidates

def _search_youtube_public_html(query: str, max_results: int = 5) -> list[dict]:
    url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(query)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            html_body = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return []

    seen = []
    for m in re.finditer(r"/watch\?v=([A-Za-z0-9_-]{11})", html_body):
        vid = m.group(1)
        if vid not in seen:
            seen.append(vid)
        if len(seen) >= max_results:
            break

    return [
        {
            "platform": "youtube",
            "video_id": vid,
            "title": f"YouTube Candidate ({vid})",
            "channel": "",
            "duration": 0,
            "url": f"https://www.youtube.com/watch?v={vid}",
        }
        for vid in seen
    ]

def _fetch_youtube_oembed(video_id: str) -> dict:
    oembed_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={urllib.parse.quote(video_id)}&format=json"
    try:
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {
            "title": str(data.get("title") or "").strip(),
            "channel": str(data.get("author_name") or "").strip(),
        }
    except Exception:
        return {}

def fetch_video_metadata(video_id: str) -> dict:
    url = f"https://www.youtube.com/watch?v={video_id}"
    title = ""
    channel = ""
    duration = 0
    description = ""
    tags = []

    if _yt_dlp is not None:
        try:
            ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
            _apply_cookies_to_opts(ydl_opts, DEFAULT_COOKIE_BROWSER, DEFAULT_COOKIE_FILE)
            with _yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False) or {}
                title = str(info.get("title") or "").strip()
                channel = str(info.get("channel") or info.get("uploader") or "").strip()
                duration = int(info.get("duration") or 0)
                description = str(info.get("description") or "").strip()
                tags = [str(t).strip() for t in (info.get("tags") or []) if str(t).strip()]
        except Exception:
            pass

    if not title or title.lower().startswith("youtube video"):
        oe = _fetch_youtube_oembed(video_id)
        if oe.get("title"):
            title = oe["title"]
        if oe.get("channel") and not channel:
            channel = oe["channel"]

    return {
        "platform": "youtube",
        "video_id": video_id,
        "title": title or f"YouTube Video ({video_id})",
        "channel": channel,
        "duration": duration,
        "description": description[:1200],
        "tags": tags[:20],
        "url": url,
    }

def _clean_subtitle_line(text: str) -> str:
    t = re.sub(r"<[^>]+>", "", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^[\[（(【].*?[\]）)】]$", "", t).strip()
    return to_simplified_chinese(t)

def _parse_vtt_or_srt_to_segments(sub_text: str) -> list[dict]:
    segments = []
    blocks = re.split(r"\n\s*\n", sub_text.replace(",", "."))
    ts_re = re.compile(r"(\d{2}:)?(\d{2}):(\d{2})\.(\d{1,3})\s*-->\s*(\d{2}:)?(\d{2}):(\d{2})\.(\d{1,3})")

    def to_sec(h, m, s, ms):
        ms_val = int((ms or "0").ljust(3, "0")[:3])
        if h:
            return int(h[:-1]) * 3600 + int(m) * 60 + int(s) + ms_val / 1000.0
        return int(m) * 60 + int(s) + ms_val / 1000.0

    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if ts_idx == -1:
            continue
        m = ts_re.search(lines[ts_idx])
        if not m:
            continue
        start = to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        end = to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        raw_txt = " ".join(lines[ts_idx + 1:])
        cleaned = _clean_subtitle_line(raw_txt)
        if not cleaned or not CHINESE_CHAR_RE.search(cleaned):
            continue
        if segments and segments[-1]["text"] == cleaned:
            segments[-1]["end"] = max(segments[-1]["end"], end)
            continue
        segments.append({"start": round(start, 2), "end": round(max(end, start + 1.0), 2), "text": cleaned})
    return segments

def _fetch_transcript_via_api(video_id: str) -> list[dict]:
    if _YouTubeTranscriptApi is None:
        return []
    simp_langs = ["zh-Hans", "zh-CN"]
    fallback_zh_langs = ["zh", "zh-Hant", "zh-TW", "zh-HK"]
    all_zh_langs = simp_langs + fallback_zh_langs
    try:
        if hasattr(_YouTubeTranscriptApi, "list_transcripts"):
            tlist = _YouTubeTranscriptApi.list_transcripts(video_id)
            transcript_obj = None
            for finder in ("find_manually_created_transcript", "find_generated_transcript"):
                fn = getattr(tlist, finder, None)
                if not callable(fn):
                    continue
                for lang_group in (simp_langs, fallback_zh_langs):
                    try:
                        transcript_obj = fn(lang_group)
                        break
                    except Exception:
                        continue
                if transcript_obj is not None:
                    break
            if transcript_obj is None:
                for tr in tlist:
                    code = (getattr(tr, "language_code", "") or "").lower()
                    if code in ("zh-hans", "zh-cn"):
                        transcript_obj = tr
                        break
            if transcript_obj is None:
                for tr in tlist:
                    code = (getattr(tr, "language_code", "") or "").lower()
                    if code.startswith("zh"):
                        transcript_obj = tr
                        break
            if transcript_obj is None:
                return []
            raw_items = transcript_obj.fetch()
        else:
            api = _YouTubeTranscriptApi()
            try:
                raw_items = api.fetch(video_id, languages=simp_langs)
            except Exception:
                raw_items = api.fetch(video_id, languages=all_zh_langs)

        segments = []
        for item in raw_items:
            if isinstance(item, dict):
                txt = item.get("text", "")
                st = float(item.get("start", 0.0))
                dur = float(item.get("duration", 2.0))
            else:
                txt = getattr(item, "text", "")
                st = float(getattr(item, "start", 0.0))
                dur = float(getattr(item, "duration", 2.0))
            cleaned = _clean_subtitle_line(txt)
            if not cleaned or not CHINESE_CHAR_RE.search(cleaned):
                continue
            if segments and segments[-1]["text"] == cleaned:
                segments[-1]["end"] = round(st + dur, 2)
                continue
            segments.append({
                "start": round(st, 2),
                "end": round(st + max(dur, 1.0), 2),
                "text": cleaned,
            })
        return segments
    except Exception:
        return []

def _fetch_transcript_via_ytdlp(
    video_id: str,
    cookie_browser: Optional[str] = None,
    cookie_file: Optional[str] = None,
) -> tuple[list[dict], str]:
    if _yt_dlp is None:
        return [], "yt-dlp not installed"
    url = f"https://www.youtube.com/watch?v={video_id}"

    last_err = ""
    with tempfile.TemporaryDirectory() as tmpdir:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": ["zh-Hans", "zh-CN", "ai-zh", "zh", "zh-Hant", "zh-TW", "zh-HK"],
            "subtitlesformat": "vtt/srt/best",
            "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
        }
        _apply_cookies_to_opts(ydl_opts, cookie_browser, cookie_file)

        try:
            with _yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
        except Exception as e:
            last_err = str(e)

        all_sub_files = sorted(Path(tmpdir).glob("*.vtt")) + sorted(Path(tmpdir).glob("*.srt"))
        simp_sub_files = [
            f for f in all_sub_files
            if any(tag in f.name.lower() for tag in ("zh-hans", "zh-cn", "ai-zh"))
        ]
        other_zh_sub_files = [f for f in all_sub_files if f not in simp_sub_files]
        for sub_file in simp_sub_files + other_zh_sub_files:
            content = sub_file.read_text(encoding="utf-8", errors="ignore")
            segs = _parse_vtt_or_srt_to_segments(content)
            if len(segs) >= 5:
                return segs, ""
    return [], last_err or "no chinese subtitle track found"

def _fetch_transcript_via_timedtext(video_id: str) -> list[dict]:
    list_url = f"https://video.google.com/timedtext?type=list&v={urllib.parse.quote(video_id)}"
    try:
        req = urllib.request.Request(list_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            xml_text = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return []

    tracks = re.findall(r"<track\b([^>]*)>", xml_text)
    chosen_lang = ""
    chosen_name = ""
    parsed_tracks = []
    for attrs in tracks:
        lang_m = re.search(r"lang_code=\"([^\"]+)\"", attrs)
        name_m = re.search(r"name=\"([^\"]*)\"", attrs)
        lang = lang_m.group(1) if lang_m else ""
        name = name_m.group(1) if name_m else ""
        if lang.lower().startswith("zh"):
            parsed_tracks.append((lang, name))
    parsed_tracks.sort(key=lambda item: (
        0 if item[0].lower() in ("zh-hans", "zh-cn") else (1 if item[0].lower() == "zh" else 2)
    ))
    if parsed_tracks:
        chosen_lang, chosen_name = parsed_tracks[0]

    if not chosen_lang:
        return []

    q = urllib.parse.urlencode({"v": video_id, "lang": chosen_lang, "name": chosen_name})
    cap_url = f"https://video.google.com/timedtext?{q}"
    try:
        req = urllib.request.Request(cap_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            cap_xml = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return []

    segments = []
    for m in re.finditer(r"<text\b[^>]*start=\"([0-9.]+)\"[^>]*dur=\"([0-9.]+)\"[^>]*>(.*?)</text>", cap_xml, re.DOTALL):
        st = float(m.group(1))
        dur = float(m.group(2))
        raw_txt = _html.unescape(m.group(3))
        cleaned = _clean_subtitle_line(raw_txt)
        if not cleaned or not CHINESE_CHAR_RE.search(cleaned):
            continue
        segments.append({
            "start": round(st, 2),
            "end": round(st + max(dur, 1.0), 2),
            "text": cleaned,
        })
    return segments

def fetch_bilingual_transcripts(
    video_id: str,
    cookie_browser: Optional[str] = None,
    cookie_file: Optional[str] = None,
) -> tuple[list[dict], list[dict], bool, str]:
    """仅获取中文字幕（不再下载或对齐 YouTube 英文字幕，译文统一由本地翻译库生成）。"""
    zh_segs = _fetch_transcript_via_api(video_id)
    if len(zh_segs) >= 5:
        return zh_segs, [], False, ""

    zh_yt, err_msg = _fetch_transcript_via_ytdlp(
        video_id, cookie_browser=cookie_browser, cookie_file=cookie_file
    )
    if len(zh_yt) >= 5:
        return zh_yt, [], False, ""

    zh_tt = _fetch_transcript_via_timedtext(video_id)
    if len(zh_tt) >= 5:
        return zh_tt, [], False, ""

    return [], [], _is_transient_yt_block(err_msg), err_msg

def fetch_chinese_transcript(
    video_id: str,
    cookie_browser: Optional[str] = None,
    cookie_file: Optional[str] = None,
) -> tuple[list[dict], bool, str]:
    zh_segs, _, transient_block, err_msg = fetch_bilingual_transcripts(
        video_id, cookie_browser=cookie_browser, cookie_file=cookie_file
    )
    return zh_segs, transient_block, err_msg

MIN_CLIP_SEC = 15.0

MAX_CLIP_SEC = 30.0

def _score_window_for_level_and_topic(window: list[dict], level_cfg: dict, topic: Optional[dict] = None) -> float:
    if not window or len(window) < 3:
        return -1e9

    total_span = float(window[-1]["end"]) - float(window[0]["start"])
    if total_span < 7.0 or total_span > MAX_CLIP_SEC:
        return -1e6

    for i in range(len(window) - 1):
        if float(window[i + 1]["start"]) - float(window[i]["end"]) > 4.2:
            return -1e6

    if float(window[0]["start"]) < 30.0:
        return -1e5

    char_counts = [len(CHINESE_CHAR_RE.findall(s["text"])) for s in window]
    if any(c < 2 for c in char_counts):
        return -1e5

    avg_chars = sum(char_counts) / len(char_counts)
    joined_text = "".join(s["text"] for s in window)

    noise_words = ["导演", "编剧", "制片", "出品", "领衔主演", "字幕", "版权", "订阅", "频道", "片尾曲", "插曲", "一键三连", "关注"]
    if any(nw in joined_text for nw in noise_words):
        return -1e6

    ideal_chars = float(level_cfg.get("ideal_chars", 12.0))
    max_speed = float(level_cfg.get("max_speed", 5.0))
    speed = sum(char_counts) / max(total_span, 1.0)
    len_penalty = abs(avg_chars - ideal_chars) * 1.1
    speed_penalty = max(0.0, speed - max_speed) * 2.5

    if MIN_CLIP_SEC <= total_span <= MAX_CLIP_SEC:
        span_bonus = 6.5
    elif 12.0 <= total_span < MIN_CLIP_SEC:
        span_bonus = 2.0
    else:
        span_bonus = -3.0

    turn_markers = sum(1 for s in window if any(p in s["text"] for p in ["？", "?", "吗", "呢", "吧", "呀", "啊", "你", "我", "！"]))
    dialogue_bonus = 2.5 + min(3.5, turn_markers * 0.9)

    lvl_code = level_cfg["code"]
    style_bonus = 0.0
    if lvl_code == "level1":
        style_bonus += sum(1.5 for w in ["你好", "谢谢", "对不起", "没关系", "怎么", "什么", "走吧", "好吃", "喜欢"] if w in joined_text)
    elif lvl_code == "level2":
        style_bonus += sum(1.5 for w in ["因为", "所以", "如果", "比较", "一起", "周末", "打算", "帮忙"] if w in joined_text)
    elif lvl_code == "level3":
        style_bonus += sum(1.8 for w in ["其实", "不过", "虽然", "但是", "到底", "误会", "解释", "公司", "方案"] if w in joined_text)
    elif lvl_code == "level4":
        style_bonus += sum(2.2 for w in ["公子", "姑娘", "在下", "告辞", "客官", "底线", "线索", "真相", "规矩"] if w in joined_text)
    elif lvl_code == "level5":
        style_bonus += sum(2.5 for w in ["陛下", "殿下", "娘娘", "本宫", "朝堂", "天下", "何必", "罢了", "因果", "江湖"] if w in joined_text)

    topic_bonus = 0.0
    if topic:
        for kw in topic.get("keywords") or []:
            if kw in joined_text:
                topic_bonus += 8.0

    return 25.0 - len_penalty - speed_penalty + span_bonus + dialogue_bonus + style_bonus + topic_bonus

def _fit_window_to_target_span(
    segments: list[dict],
    start_idx: int,
    end_idx: int,
    video_id: str,
    registry: dict,
    session_ranges: list[tuple[float, float]],
    min_span: float = MIN_CLIP_SEC,
    max_span: float = MAX_CLIP_SEC,
    max_lines: int = 10,
) -> Optional[list[dict]]:
    cur_start, cur_end = start_idx, end_idx

    while (cur_end - cur_start + 1) > 3 and (float(segments[cur_end]["end"]) - float(segments[cur_start]["start"])) > max_span:
        cur_end -= 1

    while (cur_end - cur_start + 1) < max_lines:
        cur_span = float(segments[cur_end]["end"]) - float(segments[cur_start]["start"])
        if cur_span >= min_span:
            break

        expanded = False
        if cur_end + 1 < len(segments):
            gap_next = float(segments[cur_end + 1]["start"]) - float(segments[cur_end]["end"])
            cand_next = segments[cur_start: cur_end + 2]
            next_span = float(cand_next[-1]["end"]) - float(cand_next[0]["start"])
            if gap_next <= 4.0 and next_span <= max_span:
                if not _is_clip_duplicate(cand_next, video_id, registry, session_ranges):
                    cur_end += 1
                    expanded = True

        if (float(segments[cur_end]["end"]) - float(segments[cur_start]["start"])) < min_span and cur_start - 1 >= 0:
            gap_prev = float(segments[cur_start]["start"]) - float(segments[cur_start - 1]["end"])
            cand_prev = segments[cur_start - 1: cur_end + 1]
            prev_span = float(cand_prev[-1]["end"]) - float(cand_prev[0]["start"])
            if gap_prev <= 4.0 and prev_span <= max_span and float(cand_prev[0]["start"]) >= 30.0:
                if not _is_clip_duplicate(cand_prev, video_id, registry, session_ranges):
                    cur_start -= 1
                    expanded = True

        if not expanded:
            break

    final_win = segments[cur_start: cur_end + 1]
    final_span = float(final_win[-1]["end"]) - float(final_win[0]["start"])
    if final_span < min_span or final_span > max_span or len(final_win) < 3:
        return None
    if _is_clip_duplicate(final_win, video_id, registry, session_ranges):
        return None
    return final_win

def slice_transcript_for_topics(
    segments: list[dict],
    level_cfg: dict,
    topics: list[dict],
    video_id: str,
    registry: dict,
    clips_per_topic: int = 1,
) -> list[tuple[dict, list[dict]]]:
    win_size = int(level_cfg.get("win_size", 4))
    if len(segments) < max(3, win_size):
        return []

    results = []
    session_ranges: list[tuple[float, float]] = []

    for topic in topics:
        scored = []
        for idx in range(0, len(segments) - win_size + 1):
            win = segments[idx: idx + win_size]
            if _is_clip_duplicate(win, video_id, registry, session_ranges):
                continue
            sc = _score_window_for_level_and_topic(win, level_cfg, topic)
            if sc > -1000:
                scored.append((sc, idx, win))
        scored.sort(key=lambda x: -x[0])

        picked_for_topic = 0
        for sc, idx, win in scored:
            chosen_win = _fit_window_to_target_span(
                segments,
                idx,
                idx + win_size - 1,
                video_id=video_id,
                registry=registry,
                session_ranges=session_ranges,
                min_span=MIN_CLIP_SEC,
                max_span=MAX_CLIP_SEC,
                max_lines=10,
            )
            if not chosen_win:
                continue

            st, ed = float(chosen_win[0]["start"]), float(chosen_win[-1]["end"])
            fp = _clip_fingerprint([s.get("text", "") for s in chosen_win])
            results.append((topic, chosen_win))
            session_ranges.append((st, ed))
            registry["fingerprints"].add(fp)
            registry["by_video_id"].setdefault(video_id, []).append({
                "start": st,
                "end": ed,
                "fp": fp,
                "lesson_id": "",
                "level": level_cfg["code"],
                "topic_no": topic["no"],
            })
            picked_for_topic += 1
            if picked_for_topic >= clips_per_topic:
                break

    return results

GENERIC_DRAMA_TITLES = {
    "华语精选剧集", "都市情感剧", "都市爱情剧", "都市爱情", "现代都市剧", "大陆电视剧",
    "国产剧", "热播剧", "最新热播剧", "甜宠剧", "校园剧", "古装剧", "悬疑剧", "家庭剧",
    "职场剧", "爱情剧", "偶像剧", "言情剧", "华语剧场", "精选剧集", "未知剧集",
}

def is_generic_or_bad_drama_title(name: str) -> bool:
    n = re.sub(r"[《》【】\[\]\s]", "", str(name or "")).strip()
    if not n or len(n) < 2:
        return True
    if n in GENERIC_DRAMA_TITLES:
        return True
    if n.lower().startswith("youtube"):
        return True
    return False

def _parse_drama_info_from_title(video_title: str, fallback_zh: str = "", fallback_en: str = "") -> tuple[str, str, int]:
    raw_t = (video_title or "").strip()
    ep_match = re.search(r"(?:EP|E|第)\s*0*(\d{1,3})(?!\d)", raw_t, re.IGNORECASE)
    episode = int(ep_match.group(1)) if ep_match else 1

    if fallback_zh and not is_generic_or_bad_drama_title(fallback_zh):
        return fallback_zh.strip(), (fallback_en or fallback_zh).strip(), episode

    noise_words = (
        "全集", "最新", "热播", "爆剧", "偶像剧", "校园剧", "甜宠剧", "都市剧", "都市情感",
        "古装剧", "悬疑剧", "言情", "霸总", "高清", "中字", "ENG", "SUB", "FULL",
        "Multi", "一口气", "解说", "合集", "第", "集", "EP", "剧场",
    )
    extracted_en = fallback_en.strip()

    for pat in (r"《([^》]{2,24})》", r"【([^】]{2,24})】", r"\[([^\]]{2,32})\]"):
        for m in re.finditer(pat, raw_t):
            cand = m.group(1).strip()
            cand_clean = re.sub(r"^20\d{2}[^\u4e00-\u9fa5A-Za-z0-9]*", "", cand).strip()
            if not cand_clean or is_generic_or_bad_drama_title(cand_clean):
                continue
            if any(nw in cand_clean for nw in noise_words):
                continue
            if len(CHINESE_CHAR_RE.findall(cand_clean)) >= 2:
                return cand_clean, extracted_en or cand_clean, episode
            if re.search(r"[A-Za-z]{3,}", cand_clean) and not extracted_en:
                extracted_en = cand_clean

    en_prefix = re.match(
        r"^([A-Za-z][A-Za-z0-9\s:'\-&]{2,45}?)(?:\s+(?:EP|E)?\s*0*\d{1,3}|\s*\||\s*【|\s*\[|$)",
        raw_t,
        re.IGNORECASE,
    )
    if en_prefix:
        en_cand = en_prefix.group(1).strip(" -:|")
        if len(en_cand) >= 3 and not en_cand.lower().startswith("youtube"):
            extracted_en = extracted_en or en_cand

    for cjk in re.findall(r"[\u4e00-\u9fff]{2,14}", raw_t):
        if not is_generic_or_bad_drama_title(cjk) and not any(nw in cjk for nw in noise_words):
            return cjk, extracted_en or cjk, episode

    if extracted_en:
        return extracted_en, extracted_en, episode
    return "华语精选剧集", extracted_en or "Chinese Drama", episode

def _post_gemini_json(prompt: str, temperature: float = 0.3, timeout: int = 60, level_code: str = "") -> Optional[dict]:
    """统一封装 Gemini JSON API 请求，仅在短暂限流(429/503)时重试一次，超时不重试以避免重复扣费。"""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    model = _get_gemini_model(level_code)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"},
    }).encode("utf-8")

    for attempt in range(2):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            text = payload["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
            return json.loads(text)
        except Exception as e:
            err_s = str(e)
            if attempt == 0 and ("429" in err_s or "503" in err_s):
                time.sleep(1.5)
                continue
            raise
    return None

def extract_drama_metadata_with_gemini(
    video_id: str,
    raw_title: str = "",
    description: str = "",
    channel: str = "",
    segments: Optional[list[dict]] = None,
) -> Optional[dict]:
    """使用 Gemini API 结合视频标题、简介及前25句台词角色名，精准识别真实中英文剧名与集数。"""
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        return None

    sample_lines = [s.get("text", "") for s in (segments or [])[:25] if s.get("text")]
    prompt = (
        "You are a Chinese TV drama (C-Drama / short drama) metadata specialist.\n"
        "Identify the exact, authentic Chinese drama title, English drama title, and episode number from the YouTube video metadata and opening dialogue lines.\n"
        "RULES:\n"
        "1. NEVER return generic category labels like '华语精选剧集', '都市情感剧', '都市爱情', '甜宠剧', '大陆电视剧', or 'YouTube Video'.\n"
        "2. Check character names in the dialogue (e.g., 许子诠 & 唐影 -> 《装腔启示录》 Fake It Till You Make It) to deduce the real drama title even if the uploader used a clickbait title.\n"
        "3. If the title is in English (e.g., 'River of No Return 18'), provide its official Chinese title if known, or keep the exact English title in drama_en and transliterated/translated Chinese title in drama_zh.\n"
        "4. If it is an untitled micro-drama/compilation with no official drama name, create a specific, descriptive 4-8 character Chinese title based on the lead characters or plot (e.g., '许子诠与唐影的职场博弈') so it never collides with generic names.\n"
        f"Video ID: {video_id}\n"
        f"YouTube Title: {raw_title}\n"
        f"Channel: {channel}\n"
        f"Description snippet: {(description or '')[:600]}\n"
        f"Opening subtitle lines: {json.dumps(sample_lines, ensure_ascii=False)}\n\n"
        "Return strictly valid JSON with keys:\n"
        '{"drama_zh": "真实中文剧名（不带书名号）", "drama_en": "Official or natural English title", "episode": 1, "confidence": "high|medium|low"}'
    )

    try:
        res = _post_gemini_json(prompt, temperature=0.1, timeout=20)
        if isinstance(res, dict):
            dzh = re.sub(r"[《》]", "", str(res.get("drama_zh") or "")).strip()
            den = str(res.get("drama_en") or "").strip()
            ep = int(res.get("episode") or 1)
            if dzh and not is_generic_or_bad_drama_title(dzh):
                return {"drama_zh": dzh, "drama_en": den or dzh, "episode": max(1, ep)}
    except Exception as e:
        print(f"ℹ️  Gemini 剧名识别请求未成功（{e}），将使用规则解析")
    return None

def _match_culture_note(clip_text: str, level_cfg: dict, topic: dict) -> dict:
    for kws, title_en, body_en in CULTURE_NOTES_DB:
        if any(k in clip_text for k in kws):
            return {
                "title": {"en": f"🏮 {title_en}", "sv": f"🏮 {title_en}"},
                "body": {"en": body_en, "sv": body_en},
            }

    focus_en = level_cfg.get("culture_focus_en") or (
        "Pay attention to how register, word choice, and pragmatic framing reflect the characters' relationship and social context."
    )
    focus_sv = level_cfg.get("culture_focus_sv") or (
        "Lägg märke till hur stilnivå, ordval och sammanhang speglar rollfigurernas relation och sociala situation."
    )
    return {
        "title": {
            "en": f"🏮 C-Drama Culture Note · {topic['title_en']}",
            "sv": f"🏮 Kulturanteckning · {topic['title_en']}",
        },
        "body": {
            "en": f"In {level_cfg['name_en']} ({topic['title_zh']}): {focus_en}",
            "sv": f"I {level_cfg['name_sv']} ({topic['title_zh']}): {focus_sv}",
        },
    }


def _load_auto_translated_cache() -> dict[str, dict[str, str]]:
    raw = _load_json_dict(AUTO_TRANSLATED_CACHE_PATH)
    out: dict[str, dict[str, str]] = {}
    for k, v in raw.items():
        if isinstance(v, dict) and v.get("en"):
            out[str(k)] = {
                "en": str(v.get("en") or "").strip(),
                "sv": str(v.get("sv") or v.get("en") or "").strip(),
                "pos": str(v.get("pos") or "expression").strip(),
            }
    return out

def _save_auto_translated_cache(cache_map: dict[str, dict[str, str]]) -> None:
    try:
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        AUTO_TRANSLATED_CACHE_PATH.write_text(
            json.dumps(cache_map, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass

def _persist_new_expressions_to_custom_lexicon(
    items: list[dict],
    title_zh: str = "",
    episode: int = 1,
) -> None:
    """将通过边界词剔除提取并获得有效释义的 Non-Expression 核心词增量写入 custom_nouns.json。"""
    if not items:
        return
    try:
        existing = _load_json_dict(CUSTOM_NOUNS_PATH)
        dirty = False
        for it in items:
            w = str(it.get("word") or "").strip()
            en_g = str(it.get("en") or "").strip()
            sv_g = str(it.get("sv") or "").strip()
            if not w or len(w) < 2 or len(w) > 4:
                continue
            if not en_g or en_g.startswith(("Key noun", "Core ", "Expression (")):
                continue
            if w not in existing:
                existing[w] = {
                    "en": en_g,
                    "sv": sv_g or en_g,
                    "pinyin": str(it.get("pinyin") or compute_pinyin(w)).strip(),
                    "category": f"drama:{title_zh}" if title_zh else "drama:extracted",
                }
                dirty = True
        if dirty:
            CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            ordered = dict(sorted(existing.items(), key=lambda kv: kv[0]))
            CUSTOM_NOUNS_PATH.write_text(
                json.dumps(ordered, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            COMMON_NOUN_WORDS.update({k: (v["en"], v["sv"]) for k, v in existing.items() if isinstance(v, dict) and v.get("en")})
    except Exception:
        pass

def _translate_boundary_chunks_with_local_lib(
    chunks: list[str],
    context_lines: Optional[list[str]] = None,
) -> dict[str, dict[str, str]]:
    """使用本地 Python 翻译库翻译所有 2~4 字残余词块并缓存，不调用 Gemini。"""
    if not chunks:
        return {}
    uniq = list(dict.fromkeys([c for c in chunks if 2 <= len(c) <= 4]))
    cleaned: dict[str, dict[str, str]] = {}
    for w in uniq:
        en_tr, sv_tr = _translate_via_python_libs(w)
        if en_tr:
            cleaned[w] = {
                "en": en_tr,
                "sv": sv_tr or en_tr,
                "pos": "expression" if len(w) == 4 else "noun",
            }
    return cleaned

def extract_non_expression_chunks_by_boundary(
    clip: list[dict],
    max_items: Optional[int] = None,
    allow_ai_translate: bool = False,
) -> list[dict]:
    """
    核心：以【剔除边界词】为主的 Non-Expression 提取漏斗：
    1) 将超大边界词表（STOP_TOKENS）与单字边界符（STOP_EDGE_CHARS + BUILTIN_STOP_EDGE_CHARS）作为分隔符切分台词；
    2) 剥离残余块首尾的边界字与动词/趋向/方位后缀（VERB_PHRASE_SUFFIXES）；
    3) 保留所有 2~4 字高信息量紧凑残余词块（不设上限，供后续人工审核/修改/删除/批准）；
    4) 优先查本地词典与翻译缓存，未命中时轻量翻译并持久化入库，避免全量名词表匹配爆炸。
    """
    if not STOP_TOKENS and not COMMON_NOUN_WORDS:
        _sync_lexicons_into_runtime(ensure_files=True)

    all_stops = sorted(
        {s for s in (STOP_TOKENS | BUILTIN_NON_NOUN_WORDS) if len(s) >= 2},
        key=lambda s: (-len(s), s),
    )
    all_edges = "".join(sorted(STOP_EDGE_CHARS | BUILTIN_STOP_EDGE_CHARS | ADV_OR_VERB_PREFIX_CHARS | FUNC_TAIL_CHARS))
    stop_alt = "|".join(re.escape(s) for s in all_stops)
    if stop_alt:
        split_re = re.compile(rf"(?:{stop_alt}|[，。！？、；：“”\"'（）()【】《》\s{re.escape(all_edges)}])+")
    else:
        split_re = re.compile(rf"[，。！？、；：“”\"'（）()【】《》\s{re.escape(all_edges)}]+")

    known_nouns = _all_known_nouns_map()
    auto_cache = _load_auto_translated_cache()

    candidates: list[tuple[int, int, str, str]] = []
    seen_words: set[str] = set()

    for line_idx, seg in enumerate(clip):
        line_txt = str(seg.get("text") or "").strip()
        if not line_txt:
            continue
        # 优先锁定台词中已收录在词库里的完整4字熟语/专名，避免被切碎
        for k_word in sorted(known_nouns.keys(), key=len, reverse=True):
            if 3 <= len(k_word) <= 4 and k_word in line_txt and k_word not in seen_words:
                seen_words.add(k_word)
                candidates.append((-15, line_idx, k_word, line_txt))
        raw_parts = split_re.split(line_txt)
        for part in raw_parts:
            w = re.sub(r"[^\u4e00-\u9fff]", "", part)
            if not w:
                continue
            stripped_w = _strip_non_noun_affixes(w)
            if stripped_w and stripped_w in line_txt:
                w = stripped_w
            changed = True
            while changed and len(w) > 2:
                if w in known_nouns or w in LOCAL_LEXICON or w in auto_cache:
                    break
                changed = False
                if w[0] in STOP_EDGE_CHARS or w[0] in BUILTIN_STOP_EDGE_CHARS or w[0] in ADV_OR_VERB_PREFIX_CHARS:
                    w = w[1:]
                    changed = True
                    continue
                if w[-1] in STOP_EDGE_CHARS or w[-1] in BUILTIN_STOP_EDGE_CHARS or w[-1] in FUNC_TAIL_CHARS:
                    w = w[:-1]
                    changed = True
                    continue
                if len(w) >= 3 and w[-1] in TRAILING_VERB_CHARS and not w.endswith(("老师", "大夫", "律师", "厨师", "技师")):
                    w = w[:-1]
                    changed = True
                    continue
                for suf in VERB_PHRASE_SUFFIXES:
                    if len(suf) >= 1 and w.endswith(suf) and len(w) - len(suf) >= 2:
                        w = w[:-len(suf)]
                        changed = True
                        break

            if len(w) < 2 or len(w) > 4:
                continue
            if w in STOP_TOKENS or w in BUILTIN_NON_NOUN_WORDS:
                continue
            if len(set(w)) == 1:
                continue
            if w in seen_words:
                continue
            seen_words.add(w)

            in_dict = (w in known_nouns) or (w in LOCAL_LEXICON) or (w in auto_cache)
            score = (10 if in_dict else 0) + (4 if len(w) == 4 else (3 if len(w) == 2 else 2))
            candidates.append((-score, line_idx, w, line_txt))

    candidates.sort(key=lambda x: (x[0], x[1]))

    scan_candidates = candidates if max_items is None else candidates[: max_items + 3]
    untranslated = [
        w for _, _, w, _ in scan_candidates
        if w not in known_nouns and w not in LOCAL_LEXICON and w not in auto_cache
    ]
    if untranslated and allow_ai_translate:
        ctx_lines = [str(s.get("text") or "") for s in clip]
        new_trans = _translate_boundary_chunks_with_local_lib(untranslated, ctx_lines)
        if new_trans:
            auto_cache.update(new_trans)
            _save_auto_translated_cache(auto_cache)

    results: list[dict] = []
    for _, _, w, src_line in candidates:
        if any(w in r["word"] or r["word"] in w for r in results):
            continue
        if w in known_nouns:
            en_g, sv_g = known_nouns[w]
            pos_tag = "expression" if len(w) == 4 else "noun"
        elif w in LOCAL_LEXICON:
            en_g, sv_g = LOCAL_LEXICON[w]
            pos_tag = LOCAL_LEXICON_POS.get(w, "expression")
        elif w in auto_cache:
            en_g = auto_cache[w]["en"]
            sv_g = auto_cache[w]["sv"]
            pos_tag = auto_cache[w].get("pos", "expression")
        else:
            en_g = f"Expression ({w})"
            sv_g = f"Uttryck ({w})"
            pos_tag = "expression"

        results.append({
            "word": w,
            "pos": pos_tag,
            "pinyin": compute_pinyin(w),
            "en": en_g,
            "sv": sv_g,
            "_src_line": src_line,
        })
        if max_items is not None and len(results) >= max_items:
            break

    return results

def _single_lesson_schema_instructions() -> str:
    return (
        "CRITICAL QUALITY RULES:\n"
        "1. 'vocabulary' (Key Expressions): Extract ALL standalone content expressions (core nouns, historical/cultural terms, or 4-character idioms like '老太爷', '刚正不阿', '诗礼传家', '门口', '牛奶') that remain after stripping boundary/function words and appear verbatim in the subtitle lines—do NOT cap at 3 items, list all distinct standalone expressions for human review. NEVER attach adjacent pronouns, adverbs, verbs, or particles. Include 'pos' ('noun' or 'expression') and explain exact nuance and register in 'note'.\n"
        "2. 'quiz' (Quick Check): Create a SMART comprehension, pragmatic subtext, or situational usage question testing what the characters really mean, why a specific expression is used in this social context, or how to reply naturally in a real situation. NEVER ask trivial questions like 'Which line is the first line of the clip?'. Randomize 'correct_index' (0, 1, or 2) and make distractors plausible.\n"
        "3. 'culture_tip': Tailor the cultural/pragmatic insight specifically to this Level's pedagogical focus and this exact dialogue—avoid generic boilerplate.\n"
        "Return strictly valid JSON with keys:\n"
        "- title: {en, sv}\n"
        "- subtitle: {en, sv}\n"
        "- context: {en, sv} (Step 1 Video Hook scene setup)\n"
        "- culture_tip: {title: {en, sv}, body: {en, sv}} (Step 3 C-Drama Culture Note)\n"
        "- lines: array matching input lines with keys: speaker_en, speaker_sv, gender ('female'|'male'), en (natural idiomatic translation, NOT stiff literal), sv, acting_cue_en\n"
        "- vocabulary: ALL genuine standalone nouns/expressions from the lines (no count cap), each {word, pos: 'noun'|'expression', pinyin, en, sv, note: {en, sv}}\n"
        "- real_life_transfer: array of 2 real-life prompts {scenario_en, scenario_sv, target_pattern, sample_zh, sample_pinyin}\n"
        "- quiz: {question: {en, sv}, options: [{en, sv}, {en, sv}, {en, sv}], correct_index: 0..2, explanation: {en, sv}, retry_hint: {en, sv}}"
    )

def try_gemini_enrich(
    clip: list[dict],
    level_cfg: dict,
    topic: dict,
    video_meta: dict,
    title_zh: str,
    title_en: str,
    episode: int,
) -> Optional[dict]:
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        return None

    lines_payload = [{"index": i, "start": s["start"], "end": s["end"], "zh": s["text"]} for i, s in enumerate(clip)]
    pedagogy_focus = level_cfg.get("ai_pedagogy_en") or level_cfg.get("culture_focus_en") or ""
    prompt = (
        f"You are designing a C-Drama spoken Chinese lesson for English/Swedish speakers.\n"
        f"Level: {level_cfg['name_en']} ({level_cfg['hsk']})\n"
        f"Level Pedagogical Focus: {pedagogy_focus}\n"
        f"Topic #{topic['no']}: {topic['title_zh']} / {topic['title_en']}\n"
        f"Drama: {title_zh} ({title_en}), Episode {episode}, Video Title: {video_meta.get('title', '')}\n"
        f"Real extracted subtitle lines (DO NOT modify the Chinese 'zh' text):\n{json.dumps(lines_payload, ensure_ascii=False)}\n\n"
        f"Follow the 5-step lesson loop (Video Hook -> Script Breakdown -> C-Drama Culture Note -> Shadowing & Role-play -> Real-life Transfer).\n"
        f"{_single_lesson_schema_instructions()}"
    )

    try:
        res = _post_gemini_json(prompt, temperature=0.4, timeout=60, level_code=level_cfg["code"])
        return res if isinstance(res, dict) else None
    except Exception as e:
        print(f"ℹ️  Gemini 增强请求未成功（{e}），自动回退本地构建")
        return None

def try_gemini_enrich_batch(
    items: list[tuple[dict, list[dict]]],
    level_cfg: dict,
    video_meta: dict,
    title_zh: str,
    title_en: str,
    episode: int,
    batch_size: int = 4,
) -> dict[int, dict]:
    """将同级别多个话题按 batch_size 打包成一次 Gemini 请求，显著减少 API 调用次数与重复 prompt 开销。"""
    if not os.environ.get("GEMINI_API_KEY", "").strip() or not items:
        return {}

    enriched_by_topic_no: dict[int, dict] = {}
    pedagogy_focus = level_cfg.get("ai_pedagogy_en") or level_cfg.get("culture_focus_en") or ""

    for start_i in range(0, len(items), max(1, batch_size)):
        chunk = items[start_i: start_i + max(1, batch_size)]
        if len(chunk) == 1:
            t_only, clip_only = chunk[0]
            single_res = try_gemini_enrich(clip_only, level_cfg, t_only, video_meta, title_zh, title_en, episode)
            if isinstance(single_res, dict):
                enriched_by_topic_no[int(t_only["no"])] = single_res
            continue

        batch_payload = []
        for topic, clip in chunk:
            batch_payload.append({
                "topic_no": int(topic["no"]),
                "topic_zh": topic["title_zh"],
                "topic_en": topic["title_en"],
                "lines": [{"index": i, "start": s["start"], "end": s["end"], "zh": s["text"]} for i, s in enumerate(clip)],
            })

        prompt = (
            f"You are designing {len(chunk)} C-Drama spoken Chinese micro-lessons for English/Swedish speakers in a single batch.\n"
            f"Level: {level_cfg['name_en']} ({level_cfg['hsk']})\n"
            f"Level Pedagogical Focus: {pedagogy_focus}\n"
            f"Drama: {title_zh} ({title_en}), Episode {episode}, Video Title: {video_meta.get('title', '')}\n"
            f"Input topics and extracted subtitle lines (DO NOT modify any Chinese 'zh' text):\n"
            f"{json.dumps(batch_payload, ensure_ascii=False)}\n\n"
            f"For EACH item in the input array, design a complete 5-step lesson following these rules:\n"
            f"{_single_lesson_schema_instructions()}\n\n"
            f"IMPORTANT BATCH OUTPUT FORMAT:\n"
            f"Return strictly valid JSON as an object: {{\"lessons\": [ ... ]}}, where each element includes \"topic_no\" matching the input plus all required lesson keys above."
        )

        try:
            res = _post_gemini_json(prompt, temperature=0.35, timeout=45, level_code=level_cfg["code"])
            lessons_arr = (res or {}).get("lessons") if isinstance(res, dict) else None
            if isinstance(lessons_arr, list):
                for entry in lessons_arr:
                    if isinstance(entry, dict) and entry.get("topic_no") is not None:
                        enriched_by_topic_no[int(entry["topic_no"])] = entry
        except Exception as e:
            print(f"ℹ️  Gemini 批量增强（{len(chunk)} 话题）未成功（{e}），直接回退纯本地构建（避免重复消耗 Token）")

    return enriched_by_topic_no


_LOCAL_PY_CACHE: Optional[dict[str, dict[str, str]]] = None

try:
    import requests as _requests
except ImportError:
    _requests = None

try:
    from deep_translator import (
        GoogleTranslator as _DeepGoogleTranslator,
        MyMemoryTranslator as _DeepMyMemoryTranslator,
    )
except ImportError:
    _DeepGoogleTranslator = None
    _DeepMyMemoryTranslator = None

def _load_local_py_cache() -> dict[str, dict[str, str]]:
    global _LOCAL_PY_CACHE
    if _LOCAL_PY_CACHE is not None:
        return _LOCAL_PY_CACHE
    raw = _load_json_dict(LOCAL_PY_TRANSLATION_CACHE_PATH)
    loaded: dict[str, dict[str, str]] = {}
    for k, v in raw.items():
        if isinstance(v, dict) and v.get("en"):
            loaded[str(k)] = {
                "en": str(v.get("en") or "").strip(),
                "sv": str(v.get("sv") or v.get("en") or "").strip(),
            }
    _LOCAL_PY_CACHE = loaded
    return _LOCAL_PY_CACHE

def _save_local_py_cache() -> None:
    if _LOCAL_PY_CACHE is None:
        return
    try:
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        LOCAL_PY_TRANSLATION_CACHE_PATH.write_text(
            json.dumps(_LOCAL_PY_CACHE, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass

def _translate_single_deepl_rest(text: str, target_lang: str, source_lang: Optional[str] = None) -> str:
    """复用 nordic-news 方案：直接调用 DeepL REST API（支持 Free :fx 与 Pro 密钥）。"""
    api_key = os.environ.get("DEEPL_API_KEY", "").strip()
    if not api_key or not text.strip():
        return ""
    endpoint = (
        "https://api-free.deepl.com/v2/translate"
        if api_key.endswith(":fx")
        else "https://api.deepl.com/v2/translate"
    )
    payload: dict[str, object] = {
        "text": [text.strip()],
        "target_lang": target_lang.upper(),
    }
    if source_lang:
        payload["source_lang"] = source_lang.upper()

    try:
        if _requests is not None:
            resp = _requests.post(
                endpoint,
                headers={
                    "Authorization": f"DeepL-Auth-Key {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=12,
            )
            if resp.status_code == 200:
                data = resp.json()
                translations = data.get("translations") or []
                if translations and translations[0].get("text"):
                    return str(translations[0]["text"]).strip()
        else:
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"DeepL-Auth-Key {api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                translations = data.get("translations") or []
                if translations and translations[0].get("text"):
                    return str(translations[0]["text"]).strip()
    except Exception:
        pass
    return ""

def _translate_single_google_or_mymemory(text: str, source: str, target: str) -> str:
    """二级与三级回退：deep_translator 的 GoogleTranslator -> MyMemoryTranslator。"""
    src = text.strip()
    if not src:
        return ""
    if _DeepGoogleTranslator is not None:
        try:
            res = _DeepGoogleTranslator(source=source, target=target).translate(src)
            if res and str(res).strip():
                return str(res).strip()
        except Exception:
            pass
    if _DeepMyMemoryTranslator is not None:
        mm_src = "zh-CN" if source.startswith("zh") else ("en-GB" if source == "en" else source)
        mm_tgt = "en-GB" if target == "en" else ("sv-SE" if target == "sv" else target)
        try:
            res = _DeepMyMemoryTranslator(source=mm_src, target=mm_tgt).translate(src)
            if res and str(res).strip():
                return str(res).strip()
        except Exception:
            pass
    return ""

def _translate_via_python_libs(text: str, source_hint: str = "zh") -> tuple[str, str]:
    """
    复用 nordic-news 翻译引擎链路（带本地 JSON 缓存）：
    1. DeepL REST API (`DEEPL_API_KEY`, 自动识别 Free `:fx` / Pro 节点)
    2. `deep_translator.GoogleTranslator`
    3. `deep_translator.MyMemoryTranslator`
    """
    src = (text or "").strip()
    if not src:
        return "", ""

    cache_key = f"{source_hint}:{src}"
    cache = _load_local_py_cache()
    if cache_key in cache:
        rec = cache[cache_key]
        return rec.get("en", ""), rec.get("sv", rec.get("en", ""))
    if src in cache:
        rec = cache[src]
        return rec.get("en", ""), rec.get("sv", rec.get("en", ""))

    if source_hint == "en":
        en_out = src
        sv_out = (
            _translate_single_deepl_rest(src, target_lang="SV", source_lang="EN")
            or _translate_single_google_or_mymemory(src, source="en", target="sv")
        )
    else:
        en_out = (
            _translate_single_deepl_rest(src, target_lang="EN", source_lang="ZH")
            or _translate_single_google_or_mymemory(src, source="zh-CN", target="en")
        )
        sv_out = (
            _translate_single_deepl_rest(src, target_lang="SV", source_lang="ZH")
            or (
                _translate_single_google_or_mymemory(en_out, source="en", target="sv")
                if en_out
                else _translate_single_google_or_mymemory(src, source="zh-CN", target="sv")
            )
        )

    if en_out:
        cache[cache_key] = {"en": en_out, "sv": sv_out or en_out}
        _save_local_py_cache()
        return en_out, (sv_out or en_out)

    return "", ""

def _build_local_line_gloss(zh_text: str, topic: dict, start_sec: float) -> tuple[str, str]:
    """当视频既无英文字幕也未调用 Gemini 时，基于词典拼出可读的英文/瑞文词义初稿。"""
    s = (zh_text or "").strip()
    if not s:
        mmss = format_sec_to_mmss(start_sec)
        return f"[{topic['title_en']}] ({mmss})", f"[{topic['title_en']}] ({mmss})"

    merged_map: dict[str, tuple[str, str]] = dict(_COMMON_SPOKEN_GLOSSES)
    merged_map.update(_all_known_nouns_map())
    merged_map.update(LOCAL_LEXICON)

    hits_en: list[str] = []
    hits_sv: list[str] = []
    used_spans: list[tuple[int, int]] = []

    for phrase in sorted(merged_map.keys(), key=len, reverse=True):
        if len(phrase) < 2:
            continue
        start_pos = 0
        while True:
            idx = s.find(phrase, start_pos)
            if idx == -1:
                break
            end_pos = idx + len(phrase)
            if not any(not (end_pos <= u0 or idx >= u1) for u0, u1 in used_spans):
                used_spans.append((idx, end_pos))
                en_g, sv_g = merged_map[phrase]
                en_clean = en_g.split("/")[0].strip()
                sv_clean = sv_g.split("/")[0].strip()
                if en_clean and en_clean not in hits_en:
                    hits_en.append(en_clean)
                if sv_clean and sv_clean not in hits_sv:
                    hits_sv.append(sv_clean)
            start_pos = end_pos

    if hits_en:
        return (
            f"[Draft gloss] {' · '.join(hits_en[:4])}",
            f"[Utkast] {' · '.join(hits_sv[:4])}",
        )

    mmss = format_sec_to_mmss(start_sec)
    return (
        f"[Needs translation · {topic['title_en']}] ({mmss})",
        f"[Behöver översättning · {topic['title_en']}] ({mmss})",
    )

def evaluate_local_lesson_quality(lesson: dict, clip: list[dict], topic: dict) -> tuple[bool, list[str]]:
    """评估纯本地构建的单节微课质量：检查词条切分、片段长度以及是否存在未翻译占位符。"""
    reasons: list[str] = []
    vocab = lesson.get("vocabulary") or []
    bad_tokens = [
        str(v.get("word") or "") for v in vocab
        if str(v.get("word") or "") in BUILTIN_NON_NOUN_WORDS
        or not _is_learnable_vocab_candidate(str(v.get("word") or ""))
    ]
    if bad_tokens:
        reasons.append(f"疑似截断/错切词条: {', '.join(bad_tokens)}")
    if len(vocab) == 0:
        reasons.append("未提取出有效词汇/表达")
    if len(clip) < 3:
        reasons.append(f"对话轮次较少（仅 {len(clip)} 句）")

    dialogue = lesson.get("dialogue") or []
    untranslated_cnt = sum(
        1 for ln in dialogue
        if any(
            marker in str(ln.get("en") or "")
            for marker in ("Authentic line at ", "[Draft gloss]", "[Needs translation")
        )
        or not str(ln.get("en") or "").strip()
    )
    if untranslated_cnt > 0:
        reasons.append(f"有 {untranslated_cnt}/{len(dialogue)} 句台词本地翻译未命中（待精译）")

    return (len(reasons) == 0), reasons

def build_lesson_from_clip(
    clip: list[dict],
    level_cfg: dict,
    topic: dict,
    video_meta: dict,
    drama_zh_hint: str = "",
    drama_en_hint: str = "",
    pre_enriched: Optional[dict] = None,
    resolved_drama_info: Optional[tuple[str, str, int]] = None,
    use_gemini_fallback: bool = False,
    en_segments: Optional[list[dict]] = None,
    batch_distractor_lines: Optional[list[str]] = None,
) -> dict:
    if not LOCAL_LEXICON and not COMMON_NOUN_WORDS:
        _sync_lexicons_into_runtime(ensure_files=True)

    lvl_code = level_cfg["code"]
    vid = video_meta["video_id"]
    vtitle = video_meta.get("title", "")
    if resolved_drama_info is not None:
        title_zh, title_en, episode = resolved_drama_info
    else:
        title_zh, title_en, episode = _parse_drama_info_from_title(vtitle, drama_zh_hint, drama_en_hint)
        if is_generic_or_bad_drama_title(title_zh):
            ai_meta = extract_drama_metadata_with_gemini(
                vid,
                raw_title=vtitle,
                description=video_meta.get("description", ""),
                channel=video_meta.get("channel", ""),
                segments=clip,
            )
            if ai_meta:
                title_zh = ai_meta["drama_zh"]
                title_en = ai_meta["drama_en"]
                if episode == 1 and ai_meta.get("episode", 1) > 1:
                    episode = ai_meta["episode"]

    start_sec = int(clip[0]["start"])
    end_sec = int(round(clip[-1]["end"]))
    ts_str = format_sec_to_mmss(start_sec)
    end_ts_str = format_sec_to_mmss(end_sec)

    seed = f"youtube|{vid}|{lvl_code}|{topic['no']}|{start_sec}|{end_sec}"
    lesson_id = f"{lvl_code}-t{topic['no']:02d}-{topic['slug']}-{hashlib.md5(seed.encode('utf-8')).hexdigest()[:6]}"

    enriched = pre_enriched if isinstance(pre_enriched, dict) else (
        try_gemini_enrich(clip, level_cfg, topic, video_meta, title_zh, title_en, episode)
        if use_gemini_fallback
        else None
    )
    joined_zh = " ".join(s["text"] for s in clip)

    def _find_line_containing(token: str) -> str:
        for s in clip:
            if token in s["text"]:
                return s["text"]
        return clip[0]["text"]

    def _already_covered(cand_word: str, existing: list[dict]) -> bool:
        return any(
            m.get("word") == cand_word
            or (cand_word in m.get("word", "") and len(cand_word) >= 2)
            or (m.get("word", "") in cand_word and len(m.get("word", "")) >= 2)
            for m in existing
        )

    vocab_list: list[dict] = []
    known_nouns = _all_known_nouns_map()

    def _clean_extracted_expr(raw_w: str) -> str:
        cleaned = re.sub(r"[^\u4e00-\u9fff]", "", str(raw_w or ""))
        if not cleaned or cleaned in STOP_TOKENS or cleaned in BUILTIN_NON_NOUN_WORDS:
            return ""
        stripped = _strip_non_noun_affixes(cleaned)
        cand = stripped if (stripped and stripped in joined_zh) else (cleaned if cleaned in joined_zh else "")
        if not cand or len(cand) < 2 or len(cand) > 6 or cand in STOP_TOKENS or cand in BUILTIN_NON_NOUN_WORDS:
            return ""
        return cand

    # 1) 若已有 Gemini 增强结果，优先采用其校验后的所有独立核心词（不设上限，供人工审核筛选）
    if enriched and isinstance(enriched.get("vocabulary"), list):
        for v in enriched["vocabulary"]:
            if not isinstance(v, dict):
                continue
            w = _clean_extracted_expr(str(v.get("word") or ""))
            if not w or _already_covered(w, vocab_list):
                continue
            item = dict(v)
            item["word"] = w
            item["pos"] = str(v.get("pos") or ("expression" if len(w) == 4 else "noun"))
            item["pinyin"] = compute_pinyin(w) or item.get("pinyin", "")
            if w in known_nouns and (not item.get("en") or str(item.get("en")).startswith(("Key noun", "Expression ("))):
                item["en"], item["sv"] = known_nouns[w]
            vocab_list.append(item)

    # 2) 主漏斗：基于超大边界词清单做“减法切分”，提取所有高信息量 Non-Expression 残余核心词并自动翻译入库
    boundary_extracted = extract_non_expression_chunks_by_boundary(
        clip,
        max_items=None,
        allow_ai_translate=True,
    )
    for ext in boundary_extracted:
        w = ext["word"]
        if _already_covered(w, vocab_list):
            continue
        src_line = ext.get("_src_line") or _find_line_containing(w)
        vocab_list.append({
            "word": w,
            "pos": ext.get("pos") or ("expression" if len(w) == 4 else "noun"),
            "pinyin": ext.get("pinyin") or compute_pinyin(w),
            "en": ext["en"],
            "sv": ext["sv"],
            "note": {
                "en": f"Key expression in《{title_zh}》EP{episode:02d}: “{src_line}”",
                "sv": f"Nyckeluttryck i《{title_zh}》avs.{episode:02d}: “{src_line}”",
            },
        })

    # 3) 补充：从已知核心词库匹配台词中遗漏的所有独立核心词（无数量上限）
    noun_hits: list[tuple[int, int, str, tuple[str, str]]] = []
    for word, glosses in known_nouns.items():
        if len(word) < 2 or word in STOP_TOKENS or word in BUILTIN_NON_NOUN_WORDS:
            continue
        pos_idx = joined_zh.find(word)
        if pos_idx != -1:
            noun_hits.append((-len(word), pos_idx, word, glosses))
    noun_hits.sort(key=lambda x: (x[0], x[1]))
    for _, _, word, (w_en, w_sv) in noun_hits:
        if not _already_covered(word, vocab_list):
            src_line = _find_line_containing(word)
            vocab_list.append({
                "word": word,
                "pos": "expression" if len(word) == 4 else "noun",
                "pinyin": compute_pinyin(word),
                "en": w_en,
                "sv": w_sv,
                "note": {
                    "en": f"Used in《{title_zh}》EP{episode:02d}: “{src_line}”",
                    "sv": f"Används i《{title_zh}》avs.{episode:02d}: “{src_line}”",
                },
            })

    # 自动将本课新获得的有效翻译词条增量沉淀进 drama_cache/custom_nouns.json
    _persist_new_expressions_to_custom_lexicon(vocab_list, title_zh=title_zh, episode=episode)

    for seg in clip:
        if "text" in seg:
            seg["text"] = to_simplified_chinese(seg["text"])
    title_zh = to_simplified_chinese(title_zh)
    joined_zh = " ".join(s["text"] for s in clip)

    dialogue_list = []
    ai_lines = (enriched or {}).get("lines") or []
    for idx, seg in enumerate(clip):
        ai_ln = ai_lines[idx] if idx < len(ai_lines) and isinstance(ai_lines[idx], dict) else {}
        role = "Lead A" if idx % 2 == 0 else "Lead B"
        py_en, py_sv = _translate_via_python_libs(seg["text"], source_hint="zh")
        if py_en:
            fallback_en = py_en
            fallback_sv = py_sv or py_en
        else:
            fallback_en, fallback_sv = _build_local_line_gloss(seg["text"], topic, seg["start"])
        dialogue_list.append({
            "speaker": {
                "en": ai_ln.get("speaker_en") or f"{role} ({format_sec_to_mmss(seg['start'])})",
                "sv": ai_ln.get("speaker_sv") or f"{role} ({format_sec_to_mmss(seg['start'])})",
            },
            "gender": ai_ln.get("gender") or ("female" if idx % 2 == 0 else "male"),
            "zh": seg["text"],
            "pinyin": compute_pinyin(seg["text"]),
            "en": ai_ln.get("en") or fallback_en,
            "sv": ai_ln.get("sv") or fallback_sv,
            "acting_cue": ai_ln.get("acting_cue_en") or "Listen to original emotion first, then shadow at 1.0x speed.",
            "start_sec": seg["start"],
            "end_sec": seg["end"],
        })

    culture_tip = (enriched or {}).get("culture_tip") or _match_culture_note(joined_zh, level_cfg, topic)

    transfer_list = (enriched or {}).get("real_life_transfer") or [
        {
            "scenario_en": f"Real-life Situation 1 ({topic['title_en']}): You are chatting with a Chinese friend in a similar situation—adapt the key line from {ts_str}.",
            "scenario_sv": f"Situation 1 ({topic['title_en']}): Du pratar med en kinesisk vän i en liknande situation—anpassa nyckelrepliken från {ts_str}.",
            "target_pattern": vocab_list[0]["word"] if vocab_list else clip[0]["text"],
            "sample_zh": clip[0]["text"],
            "sample_pinyin": compute_pinyin(clip[0]["text"]),
        },
        {
            "scenario_en": f"Real-life Situation 2 ({topic['title_en']}): Respond naturally using the follow-up expression from this scene.",
            "scenario_sv": f"Situation 2 ({topic['title_en']}): Svara naturligt med uppföljningsuttrycket från den här scenen.",
            "target_pattern": vocab_list[-1]["word"] if vocab_list else clip[-1]["text"],
            "sample_zh": clip[-1]["text"],
            "sample_pinyin": compute_pinyin(clip[-1]["text"]),
        },
    ]

    def _build_smart_local_quiz() -> dict:
        variant = int(hashlib.md5(lesson_id.encode("utf-8")).hexdigest()[:4], 16) % 4
        rng = random.Random(lesson_id)
        focus_vocab = vocab_list[0] if vocab_list else None
        q_line_idx = next((i for i, s in enumerate(clip[:-1]) if ("？" in s["text"] or "?" in s["text"] or "吗" in s["text"])), 0)
        prompt_line = clip[q_line_idx]["text"]
        reply_line = clip[min(q_line_idx + 1, len(clip) - 1)]["text"]

        # variant == 0: 核心词释义题
        if variant == 0 and focus_vocab:
            w = focus_vocab["word"]
            w_py = focus_vocab["pinyin"]
            if w in LOCAL_LEXICON:
                w_en, w_sv = LOCAL_LEXICON[w]
            else:
                w_en = str(focus_vocab.get("en") or "").strip()
                w_sv = str(focus_vocab.get("sv") or w_en).strip()

            lex_pool: dict[str, tuple[str, str]] = dict(LOCAL_LEXICON)
            lex_pool.update(_all_known_nouns_map())
            distractors = [
                (en_d, sv_d) for k_d, (en_d, sv_d) in lex_pool.items()
                if k_d != w and en_d and en_d != w_en and not en_d.startswith(("Noun (", "Expression ("))
            ]
            if w_en and not w_en.startswith(("Noun (", "Expression (")) and len(distractors) >= 2:
                picked_d = rng.sample(distractors, 2)
                raw_opts = [
                    ({"en": f"“{w}” ({w_py}) — {w_en}", "sv": f"“{w}” ({w_py}) — {w_sv}"}, True),
                    ({"en": f"“{w}” ({w_py}) — {picked_d[0][0]}", "sv": f"“{w}” ({w_py}) — {picked_d[0][1]}"}, False),
                    ({"en": f"“{w}” ({w_py}) — {picked_d[1][0]}", "sv": f"“{w}” ({w_py}) — {picked_d[1][1]}"}, False),
                ]
                rng.shuffle(raw_opts)
                labels = ["A", "B", "C"]
                opts = [{"en": f"{labels[i]}. {item[0]['en']}", "sv": f"{labels[i]}. {item[0]['sv']}"} for i, item in enumerate(raw_opts)]
                c_idx = next(i for i, item in enumerate(raw_opts) if item[1])
                return {
                    "question": {
                        "en": f"In this《{title_zh}》scene ({topic['title_en']}), what does the key expression “{w}” mean?",
                        "sv": f"Vad betyder nyckeluttrycket “{w}” i den här scenen ur《{title_zh}》({topic['title_en']})?",
                    },
                    "options": opts,
                    "correct_index": c_idx,
                    "explanation": {
                        "en": f"Correct! “{w}” ({w_py}) means “{w_en}” in this context.",
                        "sv": f"Rätt! “{w}” ({w_py}) betyder “{w_sv}” i det här sammanhanget.",
                    },
                    "retry_hint": {
                        "en": f"Check the Key Expressions card for “{w}” and see how it fits the dialogue.",
                        "sv": f"Kolla kortet Viktiga uttryck för “{w}” och hur det används i dialogen.",
                    },
                }

        # variant == 1: 对话轮次回应题（优先使用同批次其他片段台词做干扰项）
        if variant == 1 and len(clip) >= 2 and prompt_line != reply_line:
            clip_texts = {s["text"].strip() for s in clip if s.get("text")}
            batch_pool = [
                ln.strip() for ln in (batch_distractor_lines or [])
                if ln and ln.strip() not in clip_texts and 4 <= len(ln.strip()) <= 28
            ]
            batch_pool = list(dict.fromkeys(batch_pool))
            fallback_pool = [
                "我现在很忙，改天再说吧。",
                "这件事情跟我没有任何关系。",
                "太好了，我们马上出发吧！",
                "不好意思，我刚才没听清楚。",
            ]
            if len(batch_pool) >= 2:
                d_choices = rng.sample(batch_pool, 2)
            else:
                extra = [d for d in fallback_pool if d != reply_line and d not in batch_pool]
                d_choices = (batch_pool + extra)[:2]
            raw_opts = [
                ({"en": f"“{reply_line}”", "sv": f"“{reply_line}”"}, True),
                ({"en": f"“{d_choices[0]}”", "sv": f"“{d_choices[0]}”"}, False),
                ({"en": f"“{d_choices[1]}”", "sv": f"“{d_choices[1]}”"}, False),
            ]
            rng.shuffle(raw_opts)
            labels = ["A", "B", "C"]
            opts = [{"en": f"{labels[i]}. {item[0]['en']}", "sv": f"{labels[i]}. {item[0]['sv']}"} for i, item in enumerate(raw_opts)]
            c_idx = next(i for i, item in enumerate(raw_opts) if item[1])
            return {
                "question": {
                    "en": f"Dialogue Turn Check: When the character says “{prompt_line}”, how does the other person respond in the scene?",
                    "sv": f"Dialogkoll: När rollfiguren säger “{prompt_line}”, hur svarar motparten i scenen?",
                },
                "options": opts,
                "correct_index": c_idx,
                "explanation": {
                    "en": f"Exactly! Right after “{prompt_line}”, the reply is “{reply_line}”.",
                    "sv": f"Precis! Direkt efter “{prompt_line}” kommer svaret “{reply_line}”.",
                },
                "retry_hint": {
                    "en": f"Listen closely to the turn right after “{prompt_line}” in the audio.",
                    "sv": f"Lyssna noga på repliken direkt efter “{prompt_line}” i ljudklippet.",
                },
            }

        # variant == 3: 完形填空（挖掉台词里的关键词或句末/句中语气词让用户选填）
        if variant == 3:
            cloze_target = ""
            cloze_line = ""
            cloze_kind = "keyword"  # "keyword" | "particle"

            # 1) 优先挖掉本课提取出的关键词（且该词在某句台词中仅出现一次，避免歧义）
            for v_item in vocab_list:
                cand_w = str(v_item.get("word") or "").strip()
                if not cand_w or len(cand_w) < 2:
                    continue
                for seg in clip:
                    txt = str(seg.get("text") or "").strip()
                    if txt.count(cand_w) == 1 and len(txt) > len(cand_w) + 1:
                        cloze_target = cand_w
                        cloze_line = txt
                        cloze_kind = "keyword"
                        break
                if cloze_target:
                    break

            # 2) 若无合适关键词，则挖掉高频口语语气词/虚词（吗/呢/吧/啊/呀/嘛/嘛/哦/啦/罢了/岂/何必）
            if not cloze_target:
                particle_candidates = ["难道", "何必", "罢了", "其实", "到底", "吗", "呢", "吧", "啊", "呀", "嘛", "啦", "哦"]
                for seg in clip:
                    txt = str(seg.get("text") or "").strip()
                    if len(txt) < 4:
                        continue
                    for p_tok in particle_candidates:
                        if txt.count(p_tok) == 1 and len(txt) > len(p_tok) + 2:
                            cloze_target = p_tok
                            cloze_line = txt
                            cloze_kind = "particle"
                            break
                    if cloze_target:
                        break

            if cloze_target and cloze_line:
                masked_line = cloze_line.replace(cloze_target, "____", 1)
                if cloze_kind == "particle":
                    if len(cloze_target) == 1:
                        p_pool = ["吗", "呢", "吧", "啊", "呀", "嘛", "啦", "哦"]
                    else:
                        p_pool = ["难道", "何必", "罢了", "其实", "到底", "莫非", "不过", "幸好"]
                    d_tokens = rng.sample([p for p in p_pool if p != cloze_target], 2)
                else:
                    # 从同长度词库/本课其他词汇中挑 2 个干扰词
                    same_len_pool = [
                        k for k in (_all_known_nouns_map().keys() | LOCAL_LEXICON.keys())
                        if k != cloze_target and len(k) == len(cloze_target) and k not in cloze_line
                    ]
                    if len(same_len_pool) < 2:
                        same_len_pool += [
                            k for k in (_all_known_nouns_map().keys() | LOCAL_LEXICON.keys())
                            if k != cloze_target and 2 <= len(k) <= 4 and k not in cloze_line
                        ]
                    same_len_pool = list(dict.fromkeys(same_len_pool))
                    if len(same_len_pool) >= 2:
                        d_tokens = rng.sample(same_len_pool, 2)
                    else:
                        d_tokens = [x for x in ["事情", "办法", "规矩", "真相"] if x != cloze_target][:2]

                t_py = compute_pinyin(cloze_target)
                d0_py = compute_pinyin(d_tokens[0])
                d1_py = compute_pinyin(d_tokens[1])
                raw_opts = [
                    ({"en": f"“{cloze_target}” ({t_py})", "sv": f"“{cloze_target}” ({t_py})"}, True),
                    ({"en": f"“{d_tokens[0]}” ({d0_py})", "sv": f"“{d_tokens[0]}” ({d0_py})"}, False),
                    ({"en": f"“{d_tokens[1]}” ({d1_py})", "sv": f"“{d_tokens[1]}” ({d1_py})"}, False),
                ]
                rng.shuffle(raw_opts)
                labels = ["A", "B", "C"]
                opts = [{"en": f"{labels[i]}. {item[0]['en']}", "sv": f"{labels[i]}. {item[0]['sv']}"} for i, item in enumerate(raw_opts)]
                c_idx = next(i for i, item in enumerate(raw_opts) if item[1])
                focus_label_en = "tone particle / connective" if cloze_kind == "particle" else "key expression"
                focus_label_sv = "tonpartikel / bindeord" if cloze_kind == "particle" else "nyckeluttryck"
                return {
                    "question": {
                        "en": f"Cloze Fill-in ({topic['title_en']}): Choose the missing {focus_label_en} to complete this line from《{title_zh}》: “{masked_line}”",
                        "sv": f"Lucktext ({topic['title_en']}): Välj rätt {focus_label_sv} som saknas i repliken ur《{title_zh}》: “{masked_line}”",
                    },
                    "options": opts,
                    "correct_index": c_idx,
                    "explanation": {
                        "en": f"Spot on! The complete line is “{cloze_line}” — “{cloze_target}” ({t_py}) fits the exact tone and meaning here.",
                        "sv": f"Mitt i prick! Hela repliken är “{cloze_line}” — “{cloze_target}” ({t_py}) ger rätt ton och betydelse.",
                    },
                    "retry_hint": {
                        "en": f"Check the dialogue script and Key Expressions to see which word completes “{masked_line}”.",
                        "sv": f"Kolla dialogmanuset och Viktiga uttryck för att se vilket ord som passar i “{masked_line}”.",
                    },
                }

        # variant == 2 (及上述条件未命中时的默认兜底): 情境贴合题（使用同批次其他片段的真实台词作干扰项）
        core_line = clip[len(clip) // 2]["text"]
        clip_texts = {s["text"].strip() for s in clip if s.get("text")}
        batch_candidates = [
            ln.strip() for ln in (batch_distractor_lines or [])
            if ln and ln.strip() not in clip_texts and 4 <= len(ln.strip()) <= 30
        ]
        batch_candidates = list(dict.fromkeys(batch_candidates))

        if len(batch_candidates) >= 2:
            picked_distractors = rng.sample(batch_candidates, 2)
        else:
            # 若单次仅抓取 1 个片段、同批无其他片段台词，则从已抓取历史课程或通用剧集台词库补充，避免硬编码“地铁站/冰美式”
            hist_lines: list[str] = []
            if OUT_ROOT.exists():
                for lf in sorted(OUT_ROOT.glob("*/*/lesson.json"))[:30]:
                    try:
                        ldata = json.loads(lf.read_text(encoding="utf-8"))
                        for dl in ldata.get("dialogue") or []:
                            zh_l = str(dl.get("zh") or "").strip()
                            if zh_l and zh_l not in clip_texts and 4 <= len(zh_l) <= 30:
                                hist_lines.append(zh_l)
                    except Exception:
                        continue
            hist_lines = list(dict.fromkeys(hist_lines))
            generic_drama_lines = [
                "这件事你先别声张，容我再想想。",
                "话虽如此，可眼下也没有别的法子了。",
                "你放心，我心里自有分寸。",
                "既然话都说到这份上了，我也就不瞒你了。",
            ]
            combined_pool = list(dict.fromkeys(batch_candidates + hist_lines + [g for g in generic_drama_lines if g not in clip_texts]))
            picked_distractors = rng.sample(combined_pool, min(2, len(combined_pool)))

        raw_opts = [
            ({"en": f"“{core_line}”", "sv": f"“{core_line}”"}, True),
            ({"en": f"“{picked_distractors[0]}”", "sv": f"“{picked_distractors[0]}”"}, False),
            ({"en": f"“{picked_distractors[1]}”", "sv": f"“{picked_distractors[1]}”"}, False),
        ]
        rng.shuffle(raw_opts)
        labels = ["A", "B", "C"]
        opts = [{"en": f"{labels[i]}. {item[0]['en']}", "sv": f"{labels[i]}. {item[0]['sv']}"} for i, item in enumerate(raw_opts)]
        c_idx = next(i for i, item in enumerate(raw_opts) if item[1])
        return {
            "question": {
                "en": f"Situational Fit ({topic['title_en']}): Which line from《{title_zh}》fits this scene's emotional exchange?",
                "sv": f"Situationspassning ({topic['title_en']}): Vilken replik ur《{title_zh}》passar in i scenens sammanhang?",
            },
            "options": opts,
            "correct_index": c_idx,
            "explanation": {
                "en": f"Well done! “{core_line}” carries the core communicative intent of this scene.",
                "sv": f"Bra jobbat! “{core_line}” bär scenens huvudsakliga budskap.",
            },
            "retry_hint": {
                "en": "Read the Scene Context and dialogue lines again to match the situation.",
                "sv": "Läs Scenbakgrunden och dialogen igen för att hitta rätt replik.",
            },
        }

    if enriched and isinstance(enriched.get("quiz"), dict) and enriched["quiz"].get("options"):
        quiz_obj = enriched["quiz"]
    else:
        quiz_obj = _build_smart_local_quiz()

    watch_url = f"https://www.youtube.com/watch?v={vid}&t={start_sec}s"
    search_url = build_youtube_search_url(f"{title_zh} {title_en} EP{episode:02d}")

    return {
        "id": lesson_id,
        "level": lvl_code,
        "hsk_level": level_cfg["hsk"],
        "topic_no": topic["no"],
        "topic_slug": topic["slug"],
        "topic_title": {"zh": topic["title_zh"], "en": topic["title_en"]},
        "level_label": {
            "zh": level_cfg["name_zh"],
            "en": level_cfg["name_en"],
            "sv": level_cfg["name_sv"],
        },
        "drama": {
            "platform": "youtube",
            "title": {"en": title_en, "sv": title_en},
            "title_zh": title_zh,
            "episode": episode,
            "timestamp": ts_str,
            "end_timestamp": end_ts_str,
            "youtube_video_id": vid,
            "youtube_start_sec": start_sec,
            "youtube_end_sec": end_sec,
            "youtube_url": watch_url,
            "youtube_search_url": search_url,
            "source_video_title": vtitle,
        },
        "badge": {
            "en": f"{level_cfg['hsk']} · Topic #{topic['no']:02d} {topic['title_en']}",
            "sv": f"{level_cfg['hsk']} · Ämne #{topic['no']:02d} {topic['title_en']}",
        },
        "title": (enriched or {}).get("title") or {
            "en": f"#{topic['no']:02d} {topic['title_zh']} · {topic['title_en']} (《{title_zh}》)",
            "sv": f"#{topic['no']:02d} {topic['title_zh']} · {topic['title_en']} (《{title_zh}》)",
        },
        "subtitle": (enriched or {}).get("subtitle") or {
            "en": f"{level_cfg['name_en']} · Real C-drama clip ({ts_str}–{end_ts_str})",
            "sv": f"{level_cfg['name_sv']} · Riktigt dramaklipp ({ts_str}–{end_ts_str})",
        },
        "duration": {
            "en": f"{max(1, end_sec - start_sec)} sec clip",
            "sv": f"{max(1, end_sec - start_sec)} sek klipp",
        },
        "context": (enriched or {}).get("context") or {
            "en": f"[Step 1 · Video Hook] Watch 《{title_zh}》 EP{episode:02d} ({ts_str}–{end_ts_str}) to see how native speakers handle “{topic['title_en']}”.",
            "sv": f"[Steg 1 · Video Hook] Titta på 《{title_zh}》 avsnitt {episode:02d} ({ts_str}–{end_ts_str}) för att höra autentisk kinesiska kring “{topic['title_en']}”.",
        },
        "culture_tip": culture_tip,
        "dialogue": dialogue_list,
        "vocabulary": vocab_list,
        "lesson_loop": {
            "step1_video_hook": {"youtube_url": watch_url, "start_sec": start_sec, "end_sec": end_sec},
            "step2_script_breakdown": {"line_count": len(dialogue_list), "key_vocab_count": len(vocab_list)},
            "step3_culture_note": culture_tip,
            "step4_shadowing_roleplay": {
                "en": "Mute original audio after 2 listens and voice-act Lead A / Lead B matching their emotional pacing.",
                "sv": "Stäng av originalljudet efter 2 lyssningar och dubba Lead A / Lead B i samma tempo.",
            },
            "step5_real_life_transfer": transfer_list,
        },
        "quiz": quiz_obj,
    }

def normalize_lesson(raw: dict, level: str, source_path: Path) -> dict:
    lesson_id = str(raw.get("id") or source_path.stem).strip()
    drama = raw.get("drama") or {}
    episode = int(drama.get("episode") or 1)
    timestamp = str(drama.get("timestamp") or "00:00").strip()
    start_sec = int(drama.get("youtube_start_sec") or 0)
    end_sec = int(drama.get("youtube_end_sec") or (start_sec + 30))
    vid = str(drama.get("youtube_video_id") or "").strip()
    title_obj = drama.get("title") or {"en": "Chinese Drama", "sv": "Kinesiskt drama"}
    title_zh = str(drama.get("title_zh") or "").strip()
    search_url = str(
        drama.get("youtube_search_url")
        or build_youtube_search_url(f"{title_zh} EP{episode:02d}")
    ).strip()
    default_watch = f"https://www.youtube.com/watch?v={vid}&t={start_sec}s" if vid else search_url
    yt_url = str(drama.get("youtube_url") or default_watch).strip()

    dialogue = []
    for line in raw.get("dialogue", []):
        zh_text = str(line["zh"]).strip()
        existing_py = str(line.get("pinyin") or "").strip()
        entry = {
            "speaker": line["speaker"],
            "gender": line.get("gender", "female"),
            "zh": zh_text,
            "pinyin": existing_py or compute_pinyin(zh_text),
            "en": line["en"],
            "sv": line.get("sv") or line["en"],
        }
        if "acting_cue" in line:
            entry["acting_cue"] = line["acting_cue"]
        if "start_sec" in line:
            entry["start_sec"] = line["start_sec"]
        if "end_sec" in line:
            entry["end_sec"] = line["end_sec"]
        dialogue.append(entry)

    lvl_cfg = CURRICULUM_CATALOG.get(level, {})
    out = {
        "id": lesson_id,
        "level": level,
        "hsk_level": raw.get("hsk_level", "") or lvl_cfg.get("hsk", ""),
        "topic_no": raw.get("topic_no", 1),
        "topic_slug": raw.get("topic_slug", ""),
        "topic_title": raw.get("topic_title", {}),
        "level_label": raw.get("level_label") or {
            "zh": lvl_cfg.get("name_zh", level),
            "en": lvl_cfg.get("name_en", level.capitalize()),
            "sv": lvl_cfg.get("name_sv", level.capitalize()),
        },
        "drama": {
            "platform": "youtube",
            "title": title_obj,
            "title_zh": title_zh,
            "episode": episode,
            "timestamp": timestamp,
            "end_timestamp": str(drama.get("end_timestamp") or format_sec_to_mmss(end_sec)),
            "youtube_video_id": vid,
            "youtube_start_sec": start_sec,
            "youtube_end_sec": end_sec,
            "youtube_url": yt_url,
            "youtube_search_url": search_url,
            "source_video_title": str(drama.get("source_video_title") or ""),
        },
        "badge": raw["badge"],
        "title": raw["title"],
        "subtitle": raw["subtitle"],
        "duration": raw["duration"],
        "context": raw["context"],
        "culture_tip": raw["culture_tip"],
        "dialogue": dialogue,
        "vocabulary": raw["vocabulary"],
        "quiz": raw["quiz"],
        "_meta": {
            "source_file": str(source_path),
            "fetched_level": level,
            "pipeline": "video-first-5level-75topics",
        },
    }
    if "lesson_loop" in raw:
        out["lesson_loop"] = raw["lesson_loop"]
    return out

def _read_single_key() -> str:
    if not sys.stdin.isatty():
        return ""
    try:
        import termios
        import tty
    except ImportError:
        return ""

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            seq = sys.stdin.read(2)
            return ch + seq
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

def prompt_dropdown_choice(title: str, options: list[tuple[str, str]], default_idx: int = 1) -> str:
    selected = max(0, min(len(options) - 1, default_idx - 1))
    if not sys.stdin.isatty():
        return prompt_choice(title, options, default_idx=default_idx)

    print(f"\n{title}（↑/↓ 选择，Enter 确认，或直接输入数字 1-{len(options)}）")
    rendered_lines = 0
    first_draw = True
    while True:
        if not first_draw and rendered_lines > 0:
            sys.stdout.write(f"\x1b[{rendered_lines}A\r")
        first_draw = False

        box_lines = [f"▾ {options[selected][1]}  [{selected + 1}/{len(options)}]"]
        for idx, (_, label) in enumerate(options):
            prefix = "  ▶ " if idx == selected else "    "
            box_lines.append(f"{prefix}[{idx + 1}] {label}")

        output = "\n".join(f"\x1b[2K{line}" for line in box_lines) + "\n"
        sys.stdout.write(output)
        sys.stdout.flush()
        rendered_lines = len(box_lines)

        key = _read_single_key()
        if not key:
            return prompt_choice(title, options, default_idx=selected + 1)
        if key in ("\r", "\n"):
            return options[selected][0]
        if key == "\x1b[A":
            selected = (selected - 1) % len(options)
        elif key == "\x1b[B":
            selected = (selected + 1) % len(options)
        elif key.isdigit() and 1 <= int(key) <= len(options):
            selected = int(key) - 1
            return options[selected][0]
        elif key == "\x03":
            raise KeyboardInterrupt

def prompt_choice(title: str, options: list[tuple[str, str]], default_idx: int = 1) -> str:
    print(f"\n{title}")
    for idx, (_, label) in enumerate(options, start=1):
        default_mark = " (默认)" if idx == default_idx else ""
        print(f"  [{idx}] {label}{default_mark}")
    while True:
        raw = input(f"请输入序号 [1-{len(options)}]（直接回车选 {default_idx}）: ").strip()
        if not raw:
            return options[default_idx - 1][0]
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1][0]
        print(f"⚠️  请输入 1 到 {len(options)} 之间的数字。")

def prompt_text(title: str, default_val: str = "") -> str:
    hint = f"（直接回车默认: {default_val}）" if default_val else "（可直接回车跳过）"
    val = input(f"\n{title} {hint}: ").strip()
    return val if val else default_val

def prompt_topic_selection(level_cfg: dict) -> list[dict]:
    topics = level_cfg["topics"]
    print(f"\n📚 {level_cfg['name_zh']} —— 15 个精选口语话题：")
    for t in topics:
        print(f"  [{t['no']:2d}] {t['title_zh']} ({t['title_en']})")

    while True:
        raw = input("\n请输入话题编号（支持单个如 1，多选如 1,3,5，或范围如 1-5；直接回车默认 1-3）: ").strip()
        if not raw:
            return topics[:3]
        selected_nos = []
        valid = True
        for part in raw.split(","):
            part = part.strip()
            if "-" in part:
                a, b = part.split("-", 1)
                if a.isdigit() and b.isdigit():
                    lo, hi = int(a), int(b)
                    if 1 <= lo <= hi <= len(topics):
                        selected_nos.extend(range(lo, hi + 1))
                        continue
                valid = False
                break
            elif part.isdigit() and 1 <= int(part) <= len(topics):
                selected_nos.append(int(part))
            else:
                valid = False
                break
        if valid and selected_nos:
            seen = set()
            chosen = []
            for n in selected_nos:
                if n not in seen:
                    seen.add(n)
                    chosen.append(topics[n - 1])
            return chosen
        print("⚠️  输入格式有误，请输入 1~15 的数字、逗号列表（1,4,8）或范围（1-5）。")

def resolve_video_with_transcript(params: dict) -> tuple[dict, list[dict], list[dict]]:
    cookie_browser = params.get("cookie_browser", DEFAULT_COOKIE_BROWSER)
    cookie_file = params.get("cookie_file", DEFAULT_COOKIE_FILE)
    candidate_entries: list[dict] = []
    seen_ids = set()

    if params.get("video_url"):
        vid = extract_video_id(params["video_url"])
        if not vid:
            raise RuntimeError(f"无法解析出有效的 YouTube 视频链接或 ID: {params['video_url']}")
        candidate_entries.append({
            "platform": "youtube",
            "video_id": vid,
            "title": f"YouTube ({vid})",
            "channel": "",
            "duration": 0,
            "url": f"https://www.youtube.com/watch?v={vid}",
        })
        seen_ids.add(vid)
    else:
        query = params.get("query") or "大陆电视剧 第1集 FULL"
        print(f"🔎 [1/3] 正在 YouTube 搜索匹配该级别的真实大陆剧视频: “{query}” ...")
        searched = search_candidate_videos(query, max_results=5)
        if not searched:
            searched = _search_youtube_public_html(query, max_results=5)

        for item in searched:
            if not is_official_drama_channel(item.get("channel", ""), item.get("title", "")):
                continue
            vid = item["video_id"]
            if vid not in seen_ids:
                seen_ids.add(vid)
                candidate_entries.append(item)

    for idx, cand in enumerate(candidate_entries):
        vid = cand["video_id"]
        in_cd, cd_reason = is_video_in_cooldown(vid)
        if in_cd and not params.get("video_url"):
            print(f"   ⏭️  跳过近期冷却候选 [youtube:{vid}]（{cd_reason[:60]}）")
            continue

        if idx > 0:
            _polite_sleep(1.8, 3.8)
        meta = cand
        print(f"   ↳ 检查 YouTube 候选 [{vid}] {meta.get('title', '')[:55]} ...")
        segs, en_segs, transient_block, diag_err = fetch_bilingual_transcripts(
            vid, cookie_browser=cookie_browser, cookie_file=cookie_file
        )
        if len(segs) >= 8:
            full_meta = fetch_video_metadata(vid)
            if full_meta.get("title") and not full_meta["title"].startswith("YouTube Video ("):
                meta = full_meta
            print(f"✅ [1/3] 成功获取真实中文字幕：{len(segs)} 条（{meta.get('title', vid)}）")
            return meta, segs, en_segs
        else:
            mark_video_bad(vid, diag_err or "no chinese subtitle track")
            if transient_block:
                backoff = random.uniform(4.5, 7.5)
                print(f"   ⚠️  触发瞬时校验（{diag_err[:80]}），退避等待 {backoff:.1f}s 后尝试下一个候选...")
                time.sleep(backoff)
            else:
                detail = f"（{diag_err[:90]}）" if diag_err else ""
                print(f"   ⚠️  该视频未检测到可用中文字幕轨{detail}，自动尝试下一个候选...")

    raise RuntimeError(
        "未能从当前候选 YouTube 视频中获取到可用中文字幕轨（可能受网络/平台校验影响或视频无字幕轨）。\n"
        "建议：使用 --cookie-file 传入导出的 cookies.txt，或直接粘贴确定带有中文字幕的 YouTube 视频链接/ID 重试。"
    )


# ==============================================================================
# 1. 基础辅助与编号解析
# ==============================================================================
def _is_placeholder_title(title: str, vid: str = "") -> bool:
    t = (title or "").strip()
    if not t:
        return True
    if t.lower().startswith("youtube video") or t.lower().startswith("youtube candidate"):
        return True
    if vid and (t == vid or t == f"YouTube ({vid})"):
        return True
    return False


def _pick_best_full_title(meta_title: str, search_title: str, vid: str) -> str:
    m = (meta_title or "").strip()
    s = (search_title or "").strip()
    if _is_placeholder_title(m, vid) and not _is_placeholder_title(s, vid):
        return s
    if _is_placeholder_title(s, vid) and not _is_placeholder_title(m, vid):
        return m
    if _is_placeholder_title(m, vid) and _is_placeholder_title(s, vid):
        return f"YouTube ({vid})"
    return s if len(s) > len(m) else m


def _parse_selection_indices(raw: str, max_n: int) -> list[int]:
    """解析用户输入的编号（如 '1,3,5'、'1-4'、'all'）。"""
    txt = (raw or "").strip().lower()
    if not txt:
        return []
    if txt in ("all", "a", "*"):
        return list(range(1, max_n + 1))
    out = []
    for part in txt.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            if a.isdigit() and b.isdigit():
                lo, hi = int(a), int(b)
                if lo <= hi:
                    out.extend(range(lo, hi + 1))
        elif part.isdigit():
            out.append(int(part))
    return sorted(set(n for n in out if 1 <= n <= max_n))


def _parse_topic_nos(raw: str) -> list[int]:
    return _parse_selection_indices(raw, 15)


# ==============================================================================
# 2. 双层去重注册表（合并 drama_fetched + drama_staging）与暂存区落盘
# ==============================================================================
def _ingest_root_into_registry(root_dir: Path, reg: dict, staged: bool = False) -> None:
    if not root_dir.exists():
        return
    for lesson_file in sorted(root_dir.glob("*/*/lesson.json")):
        try:
            data = json.loads(lesson_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        lid = str(data.get("id") or lesson_file.parent.name).strip()
        lvl = str(data.get("level") or lesson_file.parent.parent.name).strip()
        topic_no = int(data.get("topic_no") or 0)
        drama = data.get("drama") or {}
        vid = str(drama.get("youtube_video_id") or "").strip()
        st = float(drama.get("youtube_start_sec") or 0.0)
        ed = float(drama.get("youtube_end_sec") or (st + 30.0))
        dlg = data.get("dialogue") or []
        fp = _clip_fingerprint([str(x.get("zh") or "") for x in dlg])

        if lid:
            reg["lesson_ids"].add(lid)
        if fp:
            reg["fingerprints"].add(fp)
        if lvl and topic_no:
            reg["covered_level_topics"].add((lvl, topic_no))
        if vid:
            entry = {
                "start": st,
                "end": ed,
                "fp": fp,
                "lesson_id": lid,
                "level": lvl,
                "topic_no": topic_no,
            }
            if staged:
                entry["staged"] = True
            reg["by_video_id"].setdefault(vid, []).append(entry)


def collect_all_existing_registry() -> dict:
    """合并已发布课程 (drama_fetched) 与暂存待审课程 (drama_staging) 的去重记录。"""
    reg = collect_existing_clips_registry()
    _ingest_root_into_registry(STAGING_ROOT, reg, staged=True)
    return reg


def sync_staging_manifest() -> dict:
    """扫描 drama_staging/ 并更新暂存区清单 staging_manifest.json，供后续 lesson_approve.py 审核使用。"""
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    items = []
    if STAGING_ROOT.exists():
        for lesson_file in sorted(STAGING_ROOT.glob("*/*/lesson.json")):
            try:
                data = json.loads(lesson_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            drama = data.get("drama") or {}
            approval = data.get("_approval") or {}
            items.append({
                "id": data.get("id") or lesson_file.parent.name,
                "level": data.get("level") or lesson_file.parent.parent.name,
                "hsk_level": data.get("hsk_level", ""),
                "topic_no": data.get("topic_no", 1),
                "topic_zh": (data.get("topic_title") or {}).get("zh", ""),
                "topic_en": (data.get("topic_title") or {}).get("en", ""),
                "drama_zh": drama.get("title_zh", ""),
                "drama_en": (drama.get("title") or {}).get("en", ""),
                "episode": drama.get("episode", 1),
                "timestamp": drama.get("timestamp", "00:00"),
                "end_timestamp": drama.get("end_timestamp", "00:00"),
                "youtube_video_id": drama.get("youtube_video_id", ""),
                "youtube_url": drama.get("youtube_url", ""),
                "approval_status": approval.get("status", "pending_confirmation"),
                "approved": bool(approval.get("approved", False)),
                "quality_ok": bool(approval.get("quality_ok", True)),
                "quality_reasons": approval.get("quality_reasons") or [],
                "gemini_enhanced": bool(approval.get("gemini_enhanced", False)),
                "staging_path": str(lesson_file),
            })

    manifest = {
        "updated_at": time.time(),
        "total_staged": len(items),
        "levels": discover_levels(),
        "items": items,
    }
    STAGING_MANIFEST_PATH.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def write_staged_lesson(
    raw_item: dict,
    level: str,
    force: bool = False,
    quality_ok: bool = True,
    quality_reasons: Optional[list[str]] = None,
    gemini_enhanced: bool = False,
) -> tuple[str, Path, Optional[dict]]:
    """
    将原始微课草稿同时保存至 `drama_lessons_src/_staging/` 与 `drama_staging/<level>/<lesson_id>/lesson.json`，
    标记 `approved=False`（待二次确认），绝不写入 `drama_fetched/`。
    """
    lid_raw = str(raw_item.get("id") or "draft").strip()
    draft_src = SRC_ROOT / "_staging" / level / f"{lid_raw}.json"
    normalized = normalize_lesson(raw_item, level, draft_src)
    lid = normalized["id"]
    staged_file = STAGING_ROOT / level / lid / "lesson.json"

    if staged_file.exists() and staged_file.stat().st_size > 0 and not force:
        return "skipped", staged_file, None

    draft_src.parent.mkdir(parents=True, exist_ok=True)
    draft_src.write_text(json.dumps(raw_item, ensure_ascii=False, indent=2), encoding="utf-8")

    normalized["_approval"] = {
        "status": "pending_confirmation",
        "approved": False,
        "approved_at": None,
        "generated_by": "lesson_generator.py",
        "generated_at": time.time(),
        "quality_ok": bool(quality_ok),
        "quality_reasons": list(quality_reasons or []),
        "gemini_enhanced": bool(gemini_enhanced),
    }
    staged_file.parent.mkdir(parents=True, exist_ok=True)
    staged_file.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")

    meta = {
        "id": lid,
        "level": level,
        "topic_no": normalized.get("topic_no", 1),
        "drama_zh": normalized["drama"]["title_zh"],
        "timestamp": normalized["drama"]["timestamp"],
        "end_timestamp": normalized["drama"]["end_timestamp"],
        "staging_path": str(staged_file),
    }
    return "staged", staged_file, meta


# ==============================================================================
# 3. 永久黑名单与剧集索引库（用于选剧、缓存字幕与5大类75小类适配分析）
# ==============================================================================
def load_blacklist() -> dict:
    if not DRAMA_BLACKLIST_PATH.exists():
        return {}
    try:
        data = json.loads(DRAMA_BLACKLIST_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_blacklist(bl: dict) -> None:
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    DRAMA_BLACKLIST_PATH.write_text(
        json.dumps(bl, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def add_to_permanent_blacklist(video_id: str, title: str = "", reason: str = "no_subtitles") -> None:
    """将无可用中文字幕的视频永久加入黑名单，并从剧集索引库中剔除。"""
    vid = (video_id or "").strip()
    if not vid:
        return
    bl = load_blacklist()
    bl[vid] = {
        "video_id": vid,
        "title": title,
        "reason": reason,
        "blacklisted_at": time.time(),
    }
    save_blacklist(bl)
    mark_video_bad(vid, f"permanent_blacklist: {reason}")

    store = load_drama_index()
    if vid in store.get("dramas", {}):
        store["dramas"].pop(vid, None)
        save_drama_index(store)


def _smart_parse_drama_info(
    title: str,
    fallback_zh: str = "",
    video_id: str = "",
    description: str = "",
    channel: str = "",
    segments: Optional[list[dict]] = None,
    use_gemini: bool = False,
) -> tuple[str, str, int]:
    drama_zh, drama_en, episode = _parse_drama_info_from_title(title, fallback_zh=fallback_zh)
    if drama_zh and not is_generic_or_bad_drama_title(drama_zh):
        return drama_zh, drama_en, episode
    if drama_en and not is_generic_or_bad_drama_title(drama_en):
        return drama_en, drama_en, episode

    if use_gemini and video_id:
        ai_res = extract_drama_metadata_with_gemini(
            video_id=video_id,
            raw_title=title,
            description=description,
            channel=channel,
            segments=segments,
        )
        if ai_res:
            ep_final = episode if episode > 1 else ai_res.get("episode", 1)
            return ai_res["drama_zh"], ai_res["drama_en"], ep_final

    return drama_zh, drama_en, episode


def load_drama_index() -> dict:
    if not DRAMA_CATALOG_INDEX_PATH.exists():
        return {"updated_at": 0, "dramas": {}}
    try:
        data = json.loads(DRAMA_CATALOG_INDEX_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("dramas"), dict):
            bl = load_blacklist()
            cleaned = {}
            dirty = False
            for vid, d in data["dramas"].items():
                if vid in bl:
                    dirty = True
                    continue
                d.setdefault("enabled", True)
                if d.get("title"):
                    s_title = to_simplified_chinese(d["title"])
                    if s_title != d["title"]:
                        d["title"] = s_title
                        dirty = True
                if d.get("drama_zh"):
                    s_dzh = to_simplified_chinese(d["drama_zh"])
                    if s_dzh != d["drama_zh"]:
                        d["drama_zh"] = s_dzh
                        dirty = True
                if isinstance(d.get("segments"), list):
                    for s_item in d["segments"]:
                        if isinstance(s_item, dict) and s_item.get("text"):
                            s_txt = to_simplified_chinese(s_item["text"])
                            if s_txt != s_item["text"]:
                                s_item["text"] = s_txt
                                dirty = True
                stitle = (d.get("search_title") or "").strip()
                if _is_placeholder_title(d.get("title", ""), vid) and stitle and not _is_placeholder_title(stitle, vid):
                    d["title"] = stitle
                    dirty = True
                if is_generic_or_bad_drama_title(d.get("drama_zh", "")):
                    parsed_zh, parsed_en, parsed_ep = _smart_parse_drama_info(
                        d.get("title", ""),
                        video_id=vid,
                        description=d.get("description", ""),
                        channel=d.get("channel", ""),
                        segments=d.get("segments") or [],
                        use_gemini=False,
                    )
                    if parsed_zh and not is_generic_or_bad_drama_title(parsed_zh):
                        d["drama_zh"] = parsed_zh
                        if parsed_en and not d.get("drama_en"):
                            d["drama_en"] = parsed_en
                        if parsed_ep:
                            d["episode"] = parsed_ep
                        dirty = True
                cleaned[vid] = d
            data["dramas"] = cleaned
            if dirty:
                save_drama_index(data)
            return data
    except Exception as e:
        print(f"⚠️  读取剧集索引文件失败 ({DRAMA_CATALOG_INDEX_PATH}): {e}")
    return {"updated_at": 0, "dramas": {}}


def save_drama_index(store: dict) -> None:
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    store["updated_at"] = time.time()
    DRAMA_CATALOG_INDEX_PATH.write_text(
        json.dumps(store, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def analyze_drama_curriculum_fit(segments: list[dict], video_title: str = "") -> dict:
    """评估剧集字幕与 5大类 × 75小类 的匹配度、语速及可切片段数。"""
    if not segments:
        return {"best_levels": [], "levels": {}}

    total_chars = sum(len(CHINESE_CHAR_RE.findall(s.get("text", ""))) for s in segments)
    total_dur = max(1.0, float(segments[-1]["end"]) - float(segments[0]["start"]))
    avg_speed = round(total_chars / total_dur, 2)
    avg_line_chars = round(total_chars / max(1, len(segments)), 2)
    full_text = "\n".join(s.get("text", "") for s in segments)

    level_summaries = {}
    ranking = []

    for lvl_code, lvl_cfg in CURRICULUM_CATALOG.items():
        win_size = int(lvl_cfg.get("win_size", 4))
        ideal_chars = float(lvl_cfg.get("ideal_chars", 12.0))
        max_speed = float(lvl_cfg.get("max_speed", 5.0))

        speed_diff = max(0.0, avg_speed - max_speed)
        len_diff = abs(avg_line_chars - ideal_chars)
        pacing_score = max(0.0, 30.0 - speed_diff * 8.0 - len_diff * 1.1)

        genre_bonus = 0.0
        if lvl_code == "level1" and any(k in video_title for k in ("校园", "甜宠", "青春", "日常")):
            genre_bonus = 8.0
        elif lvl_code == "level2" and any(k in video_title for k in ("都市", "爱情", "生活", "合租")):
            genre_bonus = 8.0
        elif lvl_code == "level3" and any(k in video_title for k in ("职场", "家庭", "婚姻", "悬疑")):
            genre_bonus = 8.0
        elif lvl_code == "level4" and any(k in video_title for k in ("古装", "探案", "律政", "医疗", "轻喜")):
            genre_bonus = 10.0
        elif lvl_code == "level5" and any(k in video_title for k in ("权谋", "历史", "仙侠", "武侠", "宫斗", "年代")):
            genre_bonus = 12.0

        topics_fit = []
        total_kw_hits = 0
        matched_topic_count = 0

        for topic in lvl_cfg["topics"]:
            kws = topic.get("keywords") or []
            hit_details = {}
            topic_hits = 0
            for kw in kws:
                cnt = full_text.count(kw)
                if cnt > 0:
                    hit_details[kw] = cnt
                    topic_hits += cnt

            est_clips = 0
            if topic_hits > 0 and len(segments) >= win_size:
                last_end = -999.0
                step = max(1, win_size // 2)
                for idx in range(0, len(segments) - win_size + 1, step):
                    win = segments[idx: idx + win_size]
                    if float(win[0]["start"]) < last_end + 15.0:
                        continue
                    w_txt = "".join(x["text"] for x in win)
                    if any(k in w_txt for k in hit_details):
                        sc = _score_window_for_level_and_topic(win, lvl_cfg, topic)
                        if sc > -1000:
                            est_clips += 1
                            last_end = float(win[-1]["end"])

            if topic_hits > 0:
                matched_topic_count += 1
                total_kw_hits += topic_hits

            topics_fit.append({
                "no": topic["no"],
                "slug": topic["slug"],
                "title_zh": topic["title_zh"],
                "title_en": topic["title_en"],
                "keyword_hits": topic_hits,
                "matched_keywords": hit_details,
                "est_clips": est_clips,
            })

        topics_fit_sorted = sorted(
            topics_fit,
            key=lambda x: (-x["est_clips"], -x["keyword_hits"], x["no"]),
        )
        level_score = round(pacing_score + genre_bonus + matched_topic_count * 2.5 + min(25.0, total_kw_hits * 0.4), 1)
        level_summaries[lvl_code] = {
            "code": lvl_code,
            "hsk": lvl_cfg["hsk"],
            "short_zh": lvl_cfg["short_zh"],
            "score": level_score,
            "matched_topic_count": matched_topic_count,
            "total_kw_hits": total_kw_hits,
            "topics": topics_fit,
            "top_topics": [t for t in topics_fit_sorted if t["keyword_hits"] > 0][:6],
        }
        ranking.append((level_score, lvl_code))

    ranking.sort(key=lambda x: -x[0])
    best_levels = [lvl for sc, lvl in ranking if sc >= 25.0][:3] or [ranking[0][1]]

    return {
        "total_chars": total_chars,
        "avg_speed": avg_speed,
        "avg_line_chars": avg_line_chars,
        "best_levels": best_levels,
        "levels": level_summaries,
    }


def search_and_index_dramas(
    target_new_count: int,
    custom_seed: str = "",
    interactive_pick: bool = True,
    cookie_browser: str = DEFAULT_COOKIE_BROWSER,
    cookie_file: str = DEFAULT_COOKIE_FILE,
) -> int:
    """搜剧并挑选候选剧集抓取字幕入库（无有效中文字幕自动进永久黑名单）。"""
    store = load_drama_index()
    dramas_map: dict = store.setdefault("dramas", {})
    bl = load_blacklist()
    existing_vids = set(dramas_map.keys())

    seed_pool = []
    if custom_seed.strip():
        seed_pool.append(custom_seed.strip())
    for lvl_cfg in CURRICULUM_CATALOG.values():
        seed_pool.extend(lvl_cfg.get("discovery_seeds") or [])
    seed_pool.extend([
        "NewTV热播剧场 第1集 FULL",
        "华语情感剧场 第1集 FULL",
        "陆剧经典 第1集 FULL",
        "腾讯视频 爱奇艺 优酷 芒果TV 大陆电视剧 第1集 FULL",
        "大陆电视剧 甜宠 校园 第1集 FULL 华语情感剧场",
        "大陆电视剧 都市 职场 第1集 FULL NewTV热播剧场",
        "大陆电视剧 家庭 情感 第1集 FULL 芒果TV 腾讯视频",
        "大陆电视剧 古装 轻喜 第1集 FULL 陆剧经典",
        "大陆电视剧 权谋 历史 第1集 FULL 优酷 爱奇艺",
        "大陆电视剧 悬疑 探案 第1集 FULL 腾讯视频 优酷",
    ])

    added = 0
    tried_vids = set(existing_vids) | set(bl.keys())
    print(f"\n🔎 目标新增索引 {target_new_count} 部电视剧（当前索引库 {len(existing_vids)} 部，永久黑名单 {len(bl)} 部）...")

    for s_idx, seed in enumerate(seed_pool):
        if added >= target_new_count:
            break
        if s_idx > 0:
            _polite_sleep(1.0, 2.0)
        print(f"\n📡 检索种子 [{s_idx + 1}/{len(seed_pool)}]: “{seed}”")
        raw_candidates = search_candidate_videos(seed, max_results=10)
        if not raw_candidates:
            raw_candidates = _search_youtube_public_html(seed, max_results=10)

        filtered_cands = []
        for cand in raw_candidates:
            vid = cand.get("video_id", "").strip()
            if not vid or vid in tried_vids:
                continue
            in_cd, _ = is_video_in_cooldown(vid)
            if in_cd:
                tried_vids.add(vid)
                continue
            is_recap, _ = is_recap_or_short_clip_candidate(cand, min_duration_sec=MIN_FULL_EPISODE_SEC)
            if is_recap:
                tried_vids.add(vid)
                continue
            cand["_official"] = is_official_drama_channel(cand.get("channel", ""), cand.get("title", ""))
            if not cand["_official"]:
                tried_vids.add(vid)
                continue
            filtered_cands.append(cand)

        if not filtered_cands:
            print("   （本组种子暂无新的合格候选视频，自动切换下一组...）")
            continue

        if interactive_pick:
            print("\n📋 本轮搜到以下候选剧集（请决定哪些剧集要抓取字幕入库）：")
            for i, c in enumerate(filtered_cands, start=1):
                dur_s = int(c.get("duration") or 0)
                dur_str = f"{dur_s // 60}分钟" if dur_s > 0 else "未知时长"
                ch = c.get("channel") or "未知频道"
                full_c_title = (c.get("title") or "").strip()
                print(f"   [{i:2d}] 【官方/大剧分发】{full_c_title}")
                print(f"        频道: {ch} | 时长: {dur_str} | https://www.youtube.com/watch?v={c['video_id']}")

            pick_raw = prompt_text(
                "请输入要抓取入库的剧集编号（如 1,3,5 或 1-4；输入 all 全选；直接回车跳过本批；输入 q 结束搜索）",
                "",
            )
            if pick_raw.strip().lower() in ("q", "quit", "exit"):
                print("⏹️  已手动结束本轮检索。")
                break

            picked_idxs = _parse_selection_indices(pick_raw, len(filtered_cands))
            for i, c in enumerate(filtered_cands, start=1):
                if i not in picked_idxs:
                    tried_vids.add(c["video_id"])
            chosen_cands = [filtered_cands[i - 1] for i in picked_idxs]
            if not chosen_cands:
                print("   ⏭️  已跳过本批候选，继续下一组种子...")
                continue
        else:
            chosen_cands = filtered_cands

        for cand in chosen_cands:
            if added >= target_new_count:
                break
            vid = cand["video_id"].strip()
            tried_vids.add(vid)
            vtitle = (cand.get("title") or "").strip()

            _polite_sleep(1.2, 2.5)
            print(f"   ↳ 正在抓取字幕 [{vid}] {vtitle}...")
            segs, en_segs, transient_block, diag_err = fetch_bilingual_transcripts(
                vid, cookie_browser=cookie_browser, cookie_file=cookie_file
            )
            if len(segs) < 25:
                if transient_block:
                    mark_video_bad(vid, diag_err or "transient_block")
                    backoff = random.uniform(4.0, 6.0)
                    print(f"   ⚠️  触发瞬时校验，退避 {backoff:.1f}s（暂未拉黑，稍后可重试）...")
                    time.sleep(backoff)
                else:
                    reason_msg = diag_err or f"无可用中文字幕轨 (segments={len(segs)})"
                    add_to_permanent_blacklist(vid, title=vtitle, reason=reason_msg)
                    print(f"   🚫 无法下载任何有效中文字幕，已永久列入黑名单并移除: [{vid}] {vtitle}")
                continue

            full_meta = fetch_video_metadata(vid)
            final_title = _pick_best_full_title(full_meta.get("title", ""), vtitle, vid)
            ch_final = full_meta.get("channel") or cand.get("channel", "")
            desc_final = full_meta.get("description", "")
            drama_zh, drama_en, episode = _smart_parse_drama_info(
                final_title,
                video_id=vid,
                description=desc_final,
                channel=ch_final,
                segments=segs,
                use_gemini=False,
            )
            fit_report = analyze_drama_curriculum_fit(segs, final_title)

            dramas_map[vid] = {
                "video_id": vid,
                "title": final_title,
                "search_title": vtitle,
                "description": desc_final,
                "drama_zh": drama_zh,
                "drama_en": drama_en,
                "episode": episode,
                "channel": ch_final,
                "duration": int(full_meta.get("duration") or cand.get("duration") or 0),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "enabled": True,
                "indexed_at": time.time(),
                "segment_count": len(segs),
                "segments": segs,
                "en_segment_count": len(en_segs),
                "en_segments": en_segs,
                "fit": fit_report,
            }
            save_drama_index(store)
            added += 1

            best_lvls = ", ".join(
                f"{lv}({CURRICULUM_CATALOG[lv]['short_zh']})"
                for lv in fit_report.get("best_levels", [])
                if lv in CURRICULUM_CATALOG
            )
            print(f"   ✅ [{added}/{target_new_count}] 已入库《{drama_zh}》EP{episode:02d} [{vid}] | 契合大类: {best_lvls}")

    print(f"\n📦 索引完成：本次新增 {added} 部，索引库总计 {len(dramas_map)} 部电视剧。")
    return added


def index_single_drama_by_url(
    video_url: str,
    drama_zh_hint: str = "",
    cookie_browser: str = DEFAULT_COOKIE_BROWSER,
    cookie_file: str = DEFAULT_COOKIE_FILE,
) -> Optional[str]:
    vid = extract_video_id(video_url)
    if not vid:
        print(f"⚠️  无法解析有效的 YouTube 视频 ID: {video_url}")
        return None

    bl = load_blacklist()
    if vid in bl:
        print(f"🚫 视频 [{vid}] 已在永久黑名单中（原因: {bl[vid].get('reason', '无可用字幕')}），已跳过。")
        return None

    store = load_drama_index()
    dramas_map = store.setdefault("dramas", {})
    print(f"🔎 正在抓取引索指定视频 [{vid}] ...")
    segs, en_segs, transient_block, diag_err = fetch_bilingual_transcripts(
        vid, cookie_browser=cookie_browser, cookie_file=cookie_file
    )
    if len(segs) < 8:
        if transient_block:
            print(f"⚠️  触发 YouTube 瞬时校验，未能获取字幕（{diag_err}），请稍后重试。")
        else:
            add_to_permanent_blacklist(vid, title=drama_zh_hint or vid, reason=diag_err or "no_subtitles")
            print(f"🚫 无法下载任何有效中文字幕（{diag_err or '无中文字幕轨'}），已永久列入黑名单。")
        return None

    full_meta = fetch_video_metadata(vid)
    final_title = _pick_best_full_title(full_meta.get("title", ""), drama_zh_hint, vid)
    ch_final = full_meta.get("channel", "")
    desc_final = full_meta.get("description", "")
    drama_zh, drama_en, episode = _smart_parse_drama_info(
        final_title,
        fallback_zh=drama_zh_hint,
        video_id=vid,
        description=desc_final,
        channel=ch_final,
        segments=segs,
        use_gemini=False,
    )
    fit_report = analyze_drama_curriculum_fit(segs, final_title)

    dramas_map[vid] = {
        "video_id": vid,
        "title": final_title,
        "search_title": final_title,
        "description": desc_final,
        "drama_zh": drama_zh,
        "drama_en": drama_en,
        "episode": episode,
        "channel": ch_final,
        "duration": int(full_meta.get("duration") or 0),
        "url": f"https://www.youtube.com/watch?v={vid}",
        "enabled": True,
        "indexed_at": time.time(),
        "segment_count": len(segs),
        "segments": segs,
        "en_segment_count": len(en_segs),
        "en_segments": en_segs,
        "fit": fit_report,
    }
    save_drama_index(store)
    print(f"✅ 已将《{drama_zh}》EP{episode:02d} [{vid}] 加入剧集索引库（中文字幕 {len(segs)} 条）。")
    return vid


def get_drama_progress_summary(drama_rec: dict, registry: dict) -> dict:
    """统计某部剧已建话题数（含已发布与暂存区）与剩余可建话题列表。"""
    vid = drama_rec["video_id"]
    hist_list = registry.get("by_video_id", {}).get(vid) or []
    built_pairs = set()
    for h in hist_list:
        lvl = str(h.get("level") or "")
        tno = int(h.get("topic_no") or 0)
        if lvl and tno:
            built_pairs.add((lvl, tno))

    fit_levels = (drama_rec.get("fit") or {}).get("levels") or {}
    remaining_tasks = []
    for lvl_code, lvl_cfg in CURRICULUM_CATALOG.items():
        lvl_fit = fit_levels.get(lvl_code) or {}
        for t_info in lvl_fit.get("topics") or []:
            tno = int(t_info["no"])
            if (lvl_code, tno) in built_pairs:
                continue
            if int(t_info.get("est_clips", 0)) > 0 or int(t_info.get("keyword_hits", 0)) > 0:
                remaining_tasks.append({
                    "level": lvl_code,
                    "topic_no": tno,
                    "title_zh": t_info["title_zh"],
                    "est_clips": int(t_info.get("est_clips", 0)),
                    "keyword_hits": int(t_info.get("keyword_hits", 0)),
                })

    remaining_tasks.sort(key=lambda x: (-x["est_clips"], -x["keyword_hits"], x["level"], x["topic_no"]))
    return {
        "built_pairs": sorted(built_pairs),
        "built_count": len(built_pairs),
        "remaining_tasks": remaining_tasks,
        "remaining_count": len(remaining_tasks),
    }


def list_indexed_dramas_overview(store: dict, registry: dict) -> list[dict]:
    dramas_dict = store.get("dramas") or {}
    invalid_vids = [vid for vid, d in dramas_dict.items() if len(d.get("segments") or []) < 8]
    if invalid_vids:
        for vid in invalid_vids:
            bad_d = dramas_dict.pop(vid)
            add_to_permanent_blacklist(vid, title=bad_d.get("title", ""), reason="empty_segments_in_index")
        save_drama_index(store)

    dramas = list((store.get("dramas") or {}).values())
    dramas.sort(key=lambda d: float(d.get("indexed_at", 0)))

    enabled_cnt = sum(1 for d in dramas if d.get("enabled", True))
    bl_cnt = len(load_blacklist())
    print("\n" + "=" * 96)
    print(
        f"📺 已索引电视剧总览（共 {len(dramas)} 部：✅启用 {enabled_cnt} 部 / 🚫排除 {len(dramas) - enabled_cnt} 部 "
        f"| 永久黑名单 {bl_cnt} 部）"
    )
    print("=" * 96)
    if not dramas:
        print("  （当前索引库为空，可先搜索并挑选新电视剧或直接粘贴链接生成课草稿。）")
        return []

    for idx, d in enumerate(dramas, start=1):
        prog = get_drama_progress_summary(d, registry)
        fit = d.get("fit") or {}
        best_lvls = fit.get("best_levels") or []
        best_str = " / ".join(
            f"{lv}({CURRICULUM_CATALOG[lv]['short_zh']})"
            for lv in best_lvls
            if lv in CURRICULUM_CATALOG
        ) or "未评估"

        top_t_strs = []
        for lv in best_lvls[:2]:
            lv_data = (fit.get("levels") or {}).get(lv) or {}
            for t in (lv_data.get("top_topics") or [])[:2]:
                mark = "✓" if (lv, t["no"]) in set(prog["built_pairs"]) else f"可切{t['est_clips']}段"
                top_t_strs.append(f"{lv}#{t['no']:02d}{t['title_zh']}({mark})")
        top_preview = "，".join(top_t_strs[:3]) if top_t_strs else "暂无高命中关键词"

        status_icon = "✅启用" if d.get("enabled", True) else "🚫排除"
        full_title_str = (d.get("title") or d.get("search_title") or "").strip()
        ch_str = (d.get("channel") or "").strip()
        print(
            f"  [{idx:2d}] {status_icon} 《{d['drama_zh']}》EP{int(d.get('episode', 1)):02d} [{d['video_id']}] "
            f"| 字幕:{d.get('segment_count', 0)}条 | 已建(含暂存):{prog['built_count']}个 | 剩余:{prog['remaining_count']}个"
        )
        print(f"       ↳ 完整标题: {full_title_str}" + (f" ({ch_str})" if ch_str else ""))
        print(f"       ↳ 契合大类: {best_str} | 热点小类: {top_preview}")
    print("=" * 96)
    return dramas


def inspect_single_drama_matrix(drama_rec: dict, registry: dict) -> None:
    prog = get_drama_progress_summary(drama_rec, registry)
    built_set = set(prog["built_pairs"])
    fit = drama_rec.get("fit") or {}
    levels_fit = fit.get("levels") or {}
    status_icon = "✅ 启用（参与建课）" if drama_rec.get("enabled", True) else "🚫 已排除（不参与建课）"
    full_title = (drama_rec.get("title") or drama_rec.get("search_title") or "").strip()
    channel = (drama_rec.get("channel") or "").strip()
    url = drama_rec.get("url") or f"https://www.youtube.com/watch?v={drama_rec['video_id']}"

    print("\n" + "-" * 96)
    print(
        f"🎬 剧集详情：《{drama_rec['drama_zh']}》EP{int(drama_rec.get('episode', 1)):02d} "
        f"[{drama_rec['video_id']}] | 状态: {status_icon}"
    )
    print(
        f"   完整标题: {full_title}\n"
        f"   频道链接: {channel or '未知频道'} | {url}\n"
        f"   语速: {fit.get('avg_speed', 0)} 字/秒 | 平均句长: {fit.get('avg_line_chars', 0)} 字 | "
        f"已建(含暂存): {prog['built_count']} 个 | 剩余可补: {prog['remaining_count']} 个"
    )
    print("-" * 96)

    for lvl_code, lvl_cfg in CURRICULUM_CATALOG.items():
        lfit = levels_fit.get(lvl_code) or {}
        is_best = "⭐推荐" if lvl_code in (fit.get("best_levels") or []) else ""
        print(
            f"\n📂 {lvl_cfg['name_zh']} {is_best} "
            f"(适配分: {lfit.get('score', 0)} | 命中话题: {lfit.get('matched_topic_count', 0)}/15)"
        )
        for t in (lfit.get("topics") or []):
            tno = int(t["no"])
            done = (lvl_code, tno) in built_set
            hits = int(t.get("keyword_hits", 0))
            est = int(t.get("est_clips", 0))
            if not done and hits == 0 and est == 0:
                continue
            status_tag = "✅ 已建/暂存" if done else f"⬜ 待建 (可切~{est}段, 词频{hits})"
            kws_preview = ", ".join(f"{k}×{v}" for k, v in list((t.get("matched_keywords") or {}).items())[:4])
            print(f"   #{tno:02d} {t['title_zh']:<14} | {status_tag:<20} | 命中词: {kws_preview}")


# ==============================================================================
# 4. 本地质检 + 二次确认调用 Gemini 单条增强（写入 drama_staging/）
# ==============================================================================
def interactive_gemini_enhance_staged(
    flagged_records: list[dict],
    level_cfg: dict,
    video_meta: dict,
    title_zh: str,
    title_en: str,
    episode: int,
) -> int:
    """
    先以纯本地生成完毕并写入暂存区；若检测到质量欠佳条目且配置了 GEMINI_API_KEY，
    在终端列出清单与预估 Token 并二次确认；确认后逐条单发请求增强并覆盖暂存区草稿。
    """
    if not flagged_records:
        return 0

    has_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    print(f"\n🔍 本地质检报告：发现 {len(flagged_records)} 个质量欠佳话题：")
    for idx, rec in enumerate(flagged_records, start=1):
        t = rec["topic"]
        reasons_str = "；".join(rec["reasons"])
        print(f"   [{idx}] #{t['no']:02d}《{t['title_zh']}》 -> {reasons_str}")

    if not has_key:
        print("ℹ️  当前未检测到 GEMINI_API_KEY，已保留纯本地生成的暂存草稿。")
        return 0

    est_tokens = len(flagged_records) * 950
    model_name = _get_gemini_model(level_cfg["code"])
    print(
        f"\n💡 建议仅对上述 {len(flagged_records)} 个欠佳话题逐条调用 Gemini ({model_name}) 进行润色"
        f"（预计总消耗 ~{est_tokens} tokens，润色后仍保存在 {STAGING_ROOT}/ 等待二次审核批准）。"
    )

    if not sys.stdin.isatty():
        print("⏭️  当前为非交互终端，默认跳过 Gemini 增强，保留本地暂存草稿。")
        return 0

    ans = input(f"是否确认使用 Gemini 增强这 {len(flagged_records)} 个话题？[y/N]: ").strip().lower()
    if ans not in ("y", "yes"):
        print("⏭️  已取消 Gemini 调用，保留本地生成草稿（0 Token 消耗）。")
        return 0

    enhanced_count = 0
    for idx, rec in enumerate(flagged_records, start=1):
        topic = rec["topic"]
        clip = rec["clip"]
        print(f"   ✨ [{idx}/{len(flagged_records)}] 正在单条增强 #{topic['no']:02d}《{topic['title_zh']}》...", end="", flush=True)
        enriched = try_gemini_enrich(clip, level_cfg, topic, video_meta, title_zh, title_en, episode)
        if isinstance(enriched, dict):
            enhanced_lesson = build_lesson_from_clip(
                clip,
                level_cfg,
                topic,
                video_meta,
                drama_zh_hint=title_zh,
                drama_en_hint=title_en,
                pre_enriched=enriched,
                resolved_drama_info=(title_zh, title_en, episode),
                use_gemini_fallback=False,
                en_segments=rec.get("en_segments") or [],
                batch_distractor_lines=rec.get("batch_distractor_lines"),
            )
            is_ok2, reasons2 = evaluate_local_lesson_quality(enhanced_lesson, clip, topic)
            write_staged_lesson(
                enhanced_lesson,
                level_cfg["code"],
                force=True,
                quality_ok=is_ok2,
                quality_reasons=reasons2,
                gemini_enhanced=True,
            )
            enhanced_count += 1
            print(" ✅ 已更新暂存草稿")
        else:
            print(" ⚠️ 未成功，保留本地版本")

    return enhanced_count


# ==============================================================================
# 5. 核心建课流水线（从已索引剧集 OR 从搜索/直链抓字幕 -> 写入 drama_staging/）
# ==============================================================================
def _generate_clips_to_staging(
    transcript_segs: list[dict],
    en_transcript_segs: list[dict],
    video_meta: dict,
    level_cfg: dict,
    chosen_topics: list[dict],
    title_zh: str,
    title_en: str,
    episode: int,
    registry: dict,
    force: bool = False,
) -> tuple[int, int, int]:
    """公共内部建课引擎：切片 -> 本地构建 -> 写入 drama_staging -> 质检门禁 -> 二次确认 Gemini 增强。"""
    lvl_code = level_cfg["code"]
    vid = video_meta["video_id"]

    topic_clips = slice_transcript_for_topics(
        transcript_segs,
        level_cfg,
        chosen_topics,
        video_id=vid,
        registry=registry,
        clips_per_topic=1,
    )
    matched_nos = {t["no"] for t, _ in topic_clips}
    no_clip_count = 0
    for t in chosen_topics:
        if t["no"] not in matched_nos:
            no_clip_count += 1
            print(f"   ⚠️  话题 #{t['no']:02d}《{t['title_zh']}》未找到满足时长(15-30s)且不重复的合格片段，已跳过。")

    pending_items: list[tuple[dict, list[dict], str]] = []
    skipped_count = 0
    for topic, clip in topic_clips:
        start_sec = int(clip[0]["start"])
        end_sec = int(round(clip[-1]["end"]))
        seed = f"youtube|{vid}|{lvl_code}|{topic['no']}|{start_sec}|{end_sec}"
        lid = f"{lvl_code}-t{topic['no']:02d}-{topic['slug']}-{hashlib.md5(seed.encode('utf-8')).hexdigest()[:6]}"
        staged_file = STAGING_ROOT / lvl_code / lid / "lesson.json"
        pub_file = OUT_ROOT / lvl_code / lid / "lesson.json"
        if (
            lid in registry["lesson_ids"]
            or (staged_file.exists() and staged_file.stat().st_size > 0)
            or (pub_file.exists() and pub_file.stat().st_size > 0)
        ) and not force:
            skipped_count += 1
            print(f"   ⏭️  [已存在/已暂存跳过] {lid}")
            continue
        pending_items.append((topic, clip, lid))

    batch_all_lines = list(dict.fromkeys(
        to_simplified_chinese(str(seg.get("text") or "")).strip()
        for _, b_clip in topic_clips
        for seg in b_clip
        if str(seg.get("text") or "").strip()
    ))

    staged_count = 0
    flagged_for_ai: list[dict] = []
    for topic, clip, _ in pending_items:
        raw_lesson = build_lesson_from_clip(
            clip,
            level_cfg,
            topic,
            video_meta,
            drama_zh_hint=title_zh,
            drama_en_hint=title_en,
            pre_enriched=None,
            resolved_drama_info=(title_zh, title_en, episode),
            use_gemini_fallback=False,
            en_segments=en_transcript_segs,
            batch_distractor_lines=batch_all_lines,
        )
        is_ok, reasons = evaluate_local_lesson_quality(raw_lesson, clip, topic)
        status, out_path, meta = write_staged_lesson(
            raw_lesson,
            lvl_code,
            force=force,
            quality_ok=is_ok,
            quality_reasons=reasons,
            gemini_enhanced=False,
        )
        if status == "skipped":
            skipped_count += 1
            print(f"   ⏭️  [已存在跳过] {raw_lesson['id']}")
        elif meta:
            registry["lesson_ids"].add(raw_lesson["id"])
            staged_count += 1
            q_tag = "✅ 本地达标" if is_ok else f"⚠️ 待确认增强({'; '.join(reasons)})"
            print(
                f"   📝 已写入暂存区 [{lvl_code}] 话题#{topic['no']:02d}《{topic['title_zh']}》"
                f"({meta['timestamp']}–{meta['end_timestamp']}) | {q_tag}"
            )
            if not is_ok:
                flagged_for_ai.append({
                    "topic": topic,
                    "clip": clip,
                    "reasons": reasons,
                    "en_segments": en_transcript_segs,
                    "batch_distractor_lines": batch_all_lines,
                })

    if flagged_for_ai:
        interactive_gemini_enhance_staged(
            flagged_for_ai,
            level_cfg=level_cfg,
            video_meta=video_meta,
            title_zh=title_zh,
            title_en=title_en,
            episode=episode,
        )

    return staged_count, skipped_count, no_clip_count


def build_staged_topics_for_drama(
    drama_rec: dict,
    tasks: list[tuple[str, int]],
    force: bool = False,
) -> tuple[int, int]:
    """基于已索引剧集生成指定 (level, topic_no) 课程草稿到 drama_staging/。"""
    _sync_lexicons_into_runtime(ensure_files=True)
    registry = collect_all_existing_registry()

    vid = drama_rec["video_id"]
    segments = drama_rec.get("segments") or []
    en_segments = drama_rec.get("en_segments") or []
    if len(segments) < 8:
        add_to_permanent_blacklist(vid, title=drama_rec.get("title", ""), reason="no_segments_at_build")
        print(f"🚫 剧集 [{vid}] 无有效字幕片段，已永久拉黑并从列表中删除。")
        return 0, 0

    video_meta = {
        "platform": "youtube",
        "video_id": vid,
        "title": drama_rec.get("title", ""),
        "channel": drama_rec.get("channel", ""),
        "description": drama_rec.get("description", ""),
        "duration": int(drama_rec.get("duration") or 0),
        "url": drama_rec.get("url") or f"https://www.youtube.com/watch?v={vid}",
    }
    title_zh = drama_rec.get("drama_zh", "")
    title_en = drama_rec.get("drama_en", "") or title_zh
    episode = int(drama_rec.get("episode", 1) or 1)

    by_level: dict[str, list[int]] = {}
    for lvl_code, tno in tasks:
        if lvl_code in CURRICULUM_CATALOG and 1 <= int(tno) <= 15:
            by_level.setdefault(lvl_code, [])
            if int(tno) not in by_level[lvl_code]:
                by_level[lvl_code].append(int(tno))

    total_staged = 0
    total_skipped = 0
    total_no_clip = 0

    for lvl_code, tnos in by_level.items():
        level_cfg = CURRICULUM_CATALOG[lvl_code]
        chosen_topics = [t for t in level_cfg["topics"] if t["no"] in set(tnos)]
        if not chosen_topics:
            continue

        print(f"\n✂️  正在为《{title_zh}》生成 [{level_cfg['name_zh']}] 的 {len(chosen_topics)} 个话题草稿...")
        st_c, sk_c, nc_c = _generate_clips_to_staging(
            transcript_segs=segments,
            en_transcript_segs=en_segments,
            video_meta=video_meta,
            level_cfg=level_cfg,
            chosen_topics=chosen_topics,
            title_zh=title_zh,
            title_en=title_en,
            episode=episode,
            registry=registry,
            force=force,
        )
        total_staged += st_c
        total_skipped += sk_c
        total_no_clip += nc_c

    manifest = sync_staging_manifest()
    print(
        f"\n📦 建课草稿完成：本次新增暂存 {total_staged} 节，跳过 {total_skipped} 节，无合适片段 {total_no_clip} 节。"
        f"当前暂存区总计 {manifest['total_staged']} 节（保存于 {STAGING_ROOT}/，需由 lesson_approve.py 二次确认后才可发布）。"
    )
    return total_staged, total_skipped


def generate_staging_from_search_or_url(params: dict) -> int:
    """兼容原有 Topic-First 流程：直接按关键词搜索或指定 YouTube 链接抓字幕 -> 写入 drama_staging/。"""
    _sync_lexicons_into_runtime(ensure_files=True)
    registry = collect_all_existing_registry()

    level_code = params["level"]
    if level_code not in CURRICULUM_CATALOG:
        raise ValueError(f"未知级别: {level_code}，可选: {', '.join(CURRICULUM_CATALOG.keys())}")

    level_cfg = CURRICULUM_CATALOG[level_code]
    topic_nos = set(params.get("topic_nos") or [1, 2, 3])
    chosen_topics = [t for t in level_cfg["topics"] if t["no"] in topic_nos]
    if not chosen_topics:
        chosen_topics = level_cfg["topics"][:3]

    video_meta, transcript_segs, en_transcript_segs = resolve_video_with_transcript(params)
    vid = video_meta["video_id"]
    vtitle = video_meta.get("title", "")

    title_zh, title_en, episode = _parse_drama_info_from_title(vtitle, params.get("drama_zh", ""), "")
    if is_generic_or_bad_drama_title(title_zh):
        ai_meta = extract_drama_metadata_with_gemini(
            vid,
            raw_title=vtitle,
            description=video_meta.get("description", ""),
            channel=video_meta.get("channel", ""),
            segments=transcript_segs[:25],
        )
        if ai_meta:
            title_zh = ai_meta["drama_zh"]
            title_en = ai_meta["drama_en"]
            if episode == 1 and ai_meta.get("episode", 1) > 1:
                episode = ai_meta["episode"]

    print(f"✂️  正在按 [{level_cfg['name_zh']}] 规则为 {len(chosen_topics)} 个话题生成暂存草稿...")
    total_staged, total_skipped, total_no_clip = _generate_clips_to_staging(
        transcript_segs=transcript_segs,
        en_transcript_segs=en_transcript_segs,
        video_meta=video_meta,
        level_cfg=level_cfg,
        chosen_topics=chosen_topics,
        title_zh=title_zh,
        title_en=title_en,
        episode=episode,
        registry=registry,
        force=bool(params.get("force", False)),
    )

    manifest = sync_staging_manifest()
    print(
        f"\n📦 生成完毕：本次新增暂存 {total_staged} 节，跳过 {total_skipped} 节，无合适片段 {total_no_clip} 节。"
        f"当前暂存区总计 {manifest['total_staged']} 节（请运行 lesson_approve.py 进行审核、编辑或批准发布）。"
    )
    return total_staged


# ==============================================================================
# 6. 交互式主控制台（涵盖选剧入库、单剧建课/补全、多剧联合建课、直接搜索建课）
# ==============================================================================
def run_topic_first_wizard() -> None:
    """原 fetch_lessons.py 风格的按级别+话题向导（输出至 drama_staging/）。"""
    level_options = [
        (k, f"Level {idx}：{format_level_description(v, lang='zh')}")
        for idx, (k, v) in enumerate(CURRICULUM_CATALOG.items(), start=1)
    ]
    level_code = prompt_dropdown_choice("第 1 步：请选择目标课程级别", level_options, default_idx=1)
    level_cfg = CURRICULUM_CATALOG[level_code]
    print(f"\n🎯 教学目标：{level_cfg['goal_zh']}")
    print(f"🎞️  选材建议：{level_cfg['genre_zh']}")

    chosen_topics = prompt_topic_selection(level_cfg)

    print("\n🌐 正在获取匹配该级别的大陆电视剧候选列表...")
    dynamic_dramas = discover_latest_cdramas_dynamic(level_code, refresh=False, max_per_level=4)
    src_options = []
    for idx, d in enumerate(dynamic_dramas):
        label = f"动态推荐剧集 #{idx + 1}：{d['query']}"
        if d.get("sample_title") and d["sample_title"] != d["query"]:
            label += f"  [{d['sample_title'][:32]}]"
        src_options.append((f"dyn:{idx}", label))
    src_options.extend([
        ("refresh_dyn", "🔄 刷新最新大陆电视剧列表"),
        ("custom_query", "自定义搜索剧名/关键词"),
        ("direct_url", "直接粘贴指定 YouTube 链接 / 11位 Video ID"),
    ])

    src_pick = prompt_choice("第 2 步：请选择真实剧集视频来源（YouTube）", src_options, default_idx=1)
    if src_pick == "refresh_dyn":
        dynamic_dramas = discover_latest_cdramas_dynamic(level_code, refresh=True, max_per_level=4)
        src_pick = "dyn:0"

    query = dynamic_dramas[0]["query"] if dynamic_dramas else "大陆电视剧 第1集 FULL"
    video_url = ""
    drama_zh = ""

    if src_pick.startswith("dyn:"):
        d_idx = int(src_pick.split(":", 1)[1])
        query = dynamic_dramas[min(d_idx, len(dynamic_dramas) - 1)]["query"]
    elif src_pick == "custom_query":
        query = prompt_text("请输入 YouTube 搜索关键词", query)
    elif src_pick == "direct_url":
        video_url = prompt_text("请输入 YouTube URL 或 11位 Video ID")
        drama_zh = prompt_text("可选：输入中文剧名（留空则自动识别）", "")

    generate_staging_from_search_or_url({
        "level": level_code,
        "topic_nos": [t["no"] for t in chosen_topics],
        "cookie_browser": DEFAULT_COOKIE_BROWSER,
        "cookie_file": DEFAULT_COOKIE_FILE,
        "query": query,
        "video_url": video_url,
        "drama_zh": drama_zh,
        "force": False,
    })


def run_interactive_loop() -> None:
    _sync_lexicons_into_runtime(ensure_files=True)
    has_gemini = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    model_name = _get_gemini_model()

    print("=" * 96)
    print("🎬 C-Drama 追剧口语课程 · 统一课程草稿生产工作台（输出至 drama_staging/ 待二次确认）")
    print("=" * 96)
    print(
        f"🔧 加工模式: {'本地优先 + 质检门禁（欠佳条目二次确认调用 Gemini: ' + model_name + '）' if has_gemini else '纯本地零 API 模式'}"
    )
    print("🔒 发布隔离: 本脚本仅写入 drama_staging/，审核/编辑/删除/批准发布请运行 lesson_approve.py")

    while True:
        store = load_drama_index()
        registry = collect_all_existing_registry()
        dramas = list_indexed_dramas_overview(store, registry)

        action = prompt_choice(
            "请选择下一步课程生产操作",
            [
                ("index_more", "🔍 搜索并挑选新电视剧加入剧集索引库（无中文字幕自动进永久黑名单）"),
                ("select_drama", "🎯 选择单部已索引剧集 -> 查看5大类75小类匹配矩阵、改剧名/启用排除、建课或一键补全"),
                ("multi_drama_build", "📚 多剧联合建课 -> 指定多部剧联合生成目标大类/小类课程草稿"),
                ("topic_wizard", "🧭 按级别与话题向导直接建课（动态推荐剧 / 自定义搜索 / 粘贴链接）"),
                ("add_url", "🔗 粘贴指定 YouTube 链接/ID 加入剧集索引库"),
                ("reanalyze", "🔄 用最新边界词与词库规则重新评估所有已索引剧集的匹配度"),
                ("exit", "退出"),
            ],
            default_idx=2 if dramas else 1,
        )

        if action == "exit":
            break

        if action == "index_more":
            raw_n = prompt_text("请输入本次最多要新增入库的电视剧数量 N", "5")
            count_n = int(raw_n) if raw_n.isdigit() and int(raw_n) > 0 else 5
            custom_kw = prompt_text("可选：输入特定搜索关键词（留空则自动轮询五大类热门剧种子）", "")
            search_and_index_dramas(target_new_count=count_n, custom_seed=custom_kw, interactive_pick=True)
            continue

        if action == "add_url":
            url_in = prompt_text("请输入 YouTube 视频链接或 11位 Video ID")
            zh_in = prompt_text("可选：输入中文剧名（强烈建议填写，方便后续识别）", "")
            if url_in:
                index_single_drama_by_url(url_in, drama_zh_hint=zh_in)
            continue

        if action == "topic_wizard":
            run_topic_first_wizard()
            continue

        if action == "reanalyze":
            for vid, d in (store.get("dramas") or {}).items():
                d["fit"] = analyze_drama_curriculum_fit(d.get("segments") or [], d.get("title", ""))
            save_drama_index(store)
            print("✅ 已重新评估所有已索引电视剧与五大类 75 小类的匹配度。")
            continue

        if action == "multi_drama_build":
            if not dramas:
                print("⚠️  当前索引库为空，请先搜索挑选剧集或使用“按级别与话题向导直接建课”。")
                continue
            enabled_indices = [str(i) for i, d in enumerate(dramas, start=1) if d.get("enabled", True)]
            default_pick = ",".join(enabled_indices) if enabled_indices else "1"
            raw_dpick = prompt_text(
                f"请选择要参与本次建课的剧集编号（如 1,3,5；默认全部✅启用剧: {default_pick}）",
                default_pick,
            )
            dpicks = _parse_selection_indices(raw_dpick, len(dramas))
            chosen_list = [dramas[i - 1] for i in dpicks]
            if not chosen_list:
                print("⚠️  未选中任何剧集。")
                continue

            lvl_opts = [
                (k, f"{k} — {format_level_description(v, lang='zh')}")
                for k, v in CURRICULUM_CATALOG.items()
            ]
            lvl_code = prompt_choice("请选择目标大类", lvl_opts, default_idx=1)
            raw_t = prompt_text("请输入要建立的小类编号（支持单个如 2、多选如 1,3,5、范围如 1-15）", "1-5")
            tnos = _parse_topic_nos(raw_t)
            if not tnos:
                print("⚠️  未识别到有效的小类编号。")
                continue

            tasks = [(lvl_code, n) for n in tnos]
            print(f"\n🚀 将仅使用你选定的 {len(chosen_list)} 部剧，依次生成 [{lvl_code}] 的 {len(tnos)} 个话题草稿...")
            for d in chosen_list:
                build_staged_topics_for_drama(d, tasks, force=False)
            continue

        if action == "select_drama":
            if not dramas:
                print("⚠️  当前索引库还没有电视剧，请先搜剧入库或粘贴链接。")
                continue
            raw_idx = prompt_text(f"请输入剧集序号 [1-{len(dramas)}]（或直接粘贴 video_id）", "1")
            chosen_drama = None
            if raw_idx.isdigit() and 1 <= int(raw_idx) <= len(dramas):
                chosen_drama = dramas[int(raw_idx) - 1]
            else:
                chosen_drama = (store.get("dramas") or {}).get(raw_idx.strip())

            if not chosen_drama:
                print("⚠️  未找到对应的剧集，请重新选择。")
                continue

            while True:
                registry = collect_all_existing_registry()
                inspect_single_drama_matrix(chosen_drama, registry)
                prog = get_drama_progress_summary(chosen_drama, registry)
                cur_enabled = chosen_drama.get("enabled", True)

                sub_act = prompt_choice(
                    f"针对《{chosen_drama['drama_zh']}》请选择操作（已建/暂存 {prog['built_count']} 个，剩余可补 {prog['remaining_count']} 个）",
                    [
                        ("complete_all", f"⚡ 一键补全该剧所有剩余可建话题草稿（共 {prog['remaining_count']} 个）"),
                        ("pick_level_topics", "📝 指定某个大类（level1~level5）与小类编号，一次性或分批生成草稿"),
                        ("batch_top_n", "🎯 按匹配度从高到低，分批补建前 N 个剩余话题草稿"),
                        ("rename", "✏️  修改该剧的中文剧名 / 集数（建课前纠正识别剧名）"),
                        ("toggle_enable", f"{'🚫 将该剧标记为【排除】（不参与联合建课）' if cur_enabled else '✅ 将该剧恢复为【启用】（允许参与联合建课）'}"),
                        ("back", "⬅️  返回剧集总览列表"),
                    ],
                    default_idx=1 if prog["remaining_count"] > 0 else 6,
                )

                if sub_act == "back":
                    break

                if sub_act == "rename":
                    new_zh = prompt_text("请输入新的中文剧名", chosen_drama.get("drama_zh", ""))
                    new_ep = prompt_text("请输入集数编号", str(chosen_drama.get("episode", 1)))
                    if new_zh.strip():
                        chosen_drama["drama_zh"] = to_simplified_chinese(new_zh.strip())
                    if new_ep.isdigit() and int(new_ep) > 0:
                        chosen_drama["episode"] = int(new_ep)
                    save_drama_index(store)
                    print(f"✅ 已更新为《{chosen_drama['drama_zh']}》EP{chosen_drama['episode']:02d}")
                    continue

                if sub_act == "toggle_enable":
                    chosen_drama["enabled"] = not cur_enabled
                    save_drama_index(store)
                    print(f"✅ 状态已切换为：{'✅ 启用' if chosen_drama['enabled'] else '🚫 排除'}")
                    continue

                if sub_act == "complete_all":
                    if not prog["remaining_tasks"]:
                        print("🎉 该剧所有匹配话题均已建立或暂存完毕，没有剩余可补话题！")
                        continue
                    tasks = [(t["level"], t["topic_no"]) for t in prog["remaining_tasks"]]
                    build_staged_topics_for_drama(chosen_drama, tasks, force=False)

                elif sub_act == "batch_top_n":
                    if not prog["remaining_tasks"]:
                        print("🎉 该剧所有匹配话题均已建立或暂存完毕！")
                        continue
                    raw_k = prompt_text(f"请输入本批次要建立的话题数量（1-{prog['remaining_count']}）", "3")
                    k = int(raw_k) if raw_k.isdigit() and int(raw_k) > 0 else 3
                    picked = prog["remaining_tasks"][:k]
                    tasks = [(t["level"], t["topic_no"]) for t in picked]
                    build_staged_topics_for_drama(chosen_drama, tasks, force=False)

                elif sub_act == "pick_level_topics":
                    lvl_opts = [
                        (k, f"{k} — {format_level_description(v, lang='zh')}")
                        for k, v in CURRICULUM_CATALOG.items()
                    ]
                    best_default = 1
                    best_lvls = (chosen_drama.get("fit") or {}).get("best_levels") or []
                    if best_lvls and best_lvls[0] in CURRICULUM_CATALOG:
                        best_default = list(CURRICULUM_CATALOG.keys()).index(best_lvls[0]) + 1

                    lvl_code = prompt_choice("请选择目标大类", lvl_opts, default_idx=best_default)
                    raw_t = prompt_text("请输入要建立的小类编号（支持单个如 2、多选如 1,3,5、范围如 1-8）", "1-3")
                    tnos = _parse_topic_nos(raw_t)
                    if not tnos:
                        print("⚠️  未识别到有效的小类编号（1-15）。")
                        continue
                    tasks = [(lvl_code, n) for n in tnos]
                    build_staged_topics_for_drama(chosen_drama, tasks, force=False)


# ==============================================================================
# 7. CLI 命令行入口（支持 Drama-First 与 Topic-First 两种无交互自动化模式）
# ==============================================================================
def main():
    if len(sys.argv) == 1:
        run_interactive_loop()
        return

    parser = argparse.ArgumentParser(
        description="C-Drama 统一课程草稿生成器（涵盖剧集索引选剧 + 5大类75小类切片建课 + Gemini质检确认 -> 写入 drama_staging/）"
    )
    # 剧集索引相关
    parser.add_argument("--index-count", type=int, default=0, help="搜索并新增索引 N 部电视剧")
    parser.add_argument("--no-pick", action="store_true", help="非交互全自动抓取搜索到的候选剧集")
    parser.add_argument("--add-url", default="", help="直接将指定 YouTube 链接/ID 加入剧集索引库")
    parser.add_argument("--list", action="store_true", help="列出所有已索引电视剧及已建/暂存/剩余话题统计")

    # 建课目标相关
    parser.add_argument("--drama", default="", help="指定已索引剧集序号（1起）或 11位 video_id（走 Drama-First 建课）")
    parser.add_argument("--complete-remaining", action="store_true", help="一键补全指定剧集的所有剩余可建话题草稿")
    parser.add_argument("--level", choices=list(CURRICULUM_CATALOG.keys()), default="", help="目标级别 level1 ~ level5")
    parser.add_argument("--topics", default="", help="话题编号（如 1、1,4,8 或 1-5）")

    # 直接搜索/链接建课相关（Topic-First 兼容）
    parser.add_argument("--query", default="", help="搜索关键词")
    parser.add_argument("--video-url", default="", help="直接指定 YouTube 链接/ID 进行切片建课（不入索引库）")
    parser.add_argument("--drama-zh", default="", help="可选：指定中文剧名")
    parser.add_argument("--refresh-dramas", action="store_true", help="强制刷新动态大陆电视剧候选缓存")

    # 通用参数
    parser.add_argument("--cookie-browser", default=DEFAULT_COOKIE_BROWSER, help="浏览器 Cookie 来源")
    parser.add_argument("--cookie-file", default=DEFAULT_COOKIE_FILE, help="cookies.txt 路径")
    parser.add_argument("--force", action="store_true", help="强制覆盖暂存区已存在的同 ID 课程草稿")
    args = parser.parse_args()

    _sync_lexicons_into_runtime(ensure_files=True)

    if args.index_count > 0:
        search_and_index_dramas(
            target_new_count=args.index_count,
            custom_seed=args.query,
            interactive_pick=not args.no_pick,
            cookie_browser=args.cookie_browser,
            cookie_file=args.cookie_file,
        )

    if args.add_url:
        index_single_drama_by_url(
            args.add_url,
            drama_zh_hint=args.drama_zh,
            cookie_browser=args.cookie_browser,
            cookie_file=args.cookie_file,
        )

    store = load_drama_index()
    registry = collect_all_existing_registry()
    dramas = (
        list_indexed_dramas_overview(store, registry)
        if (args.list or args.index_count > 0 or args.add_url)
        else list((store.get("dramas") or {}).values())
    )
    dramas.sort(key=lambda d: float(d.get("indexed_at", 0)))

    # 模式 A：指定了已索引剧集 --drama
    if args.drama:
        target = None
        if args.drama.isdigit() and 1 <= int(args.drama) <= len(dramas):
            target = dramas[int(args.drama) - 1]
        else:
            target = (store.get("dramas") or {}).get(args.drama.strip())

        if not target:
            raise ValueError(f"在索引库中未找到剧集: {args.drama}")

        inspect_single_drama_matrix(target, registry)

        if args.complete_remaining:
            prog = get_drama_progress_summary(target, registry)
            tasks = [(t["level"], t["topic_no"]) for t in prog["remaining_tasks"]]
            build_staged_topics_for_drama(target, tasks, force=args.force)
        elif args.level and args.topics:
            tnos = _parse_topic_nos(args.topics)
            tasks = [(args.level, n) for n in tnos]
            build_staged_topics_for_drama(target, tasks, force=args.force)
        return

    # 模式 B：未指定 --drama，但指定了 --level / --topics / --video-url / --query（走直接建课）
    if args.level or args.topics or args.video_url or (args.query and args.index_count == 0):
        lvl = args.level or "level1"
        tnos = _parse_topic_nos(args.topics) if args.topics else [1, 2, 3]
        fallback_q = args.query
        if not fallback_q and not args.video_url:
            dyn = discover_latest_cdramas_dynamic(lvl, refresh=args.refresh_dramas, max_per_level=4)
            fallback_q = dyn[0]["query"] if dyn else "大陆电视剧 第1集 FULL"

        generate_staging_from_search_or_url({
            "level": lvl,
            "topic_nos": tnos,
            "cookie_browser": args.cookie_browser,
            "cookie_file": args.cookie_file,
            "query": fallback_q,
            "video_url": args.video_url,
            "drama_zh": args.drama_zh,
            "force": args.force,
        })


if __name__ == "__main__":
    main()
