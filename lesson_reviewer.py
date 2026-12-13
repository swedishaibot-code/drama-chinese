#!/usr/bin/env python3
"""
lesson_reviewer.py
完全独立的一体化课程审核与管理脚本：集「查看、筛选、精细修改、二次确认批准发布、二次确认删除」于一体。
已内置所需的全部路径常量、拼音转换、简繁转换、级别发现、清单读写与交互工具函数，无需依赖 `fetch_lessons.py`。

目录权限与安全规则：
1. 暂存待审目录 (`drama_staging/`)：
   - 支持 查看全文、精细编辑、批量修改、批准发布（移入 `drama_fetched/` 并同步更新双端 manifest）、删除废稿（含二次确认 + 明确展示所属目录）。
2. 已发布目录 (`drama_fetched/`)：
   - 仅支持 查看全文、精细编辑、批量修改、删除课程（禁止重复批准；所有删除均强制二次确认并明确提示所属目录为 `drama_fetched/`，同步清理 `drama_fetched/manifest.json` 与 `drama_lessons_src/`）。
"""

import argparse
import datetime
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

try:
    from pypinyin import Style, pinyin as _pypinyin
except ImportError:
    Style = None  # type: ignore
    _pypinyin = None  # type: ignore

try:
    from opencc import OpenCC as _OpenCC
    _T2S_CONVERTER = _OpenCC("t2s")
except Exception:
    _T2S_CONVERTER = None


# ==============================================================================
# 内置常量与基础工具函数（原来自 fetch_lessons.py，现已完全自包含）
# ==============================================================================

OUT_ROOT = Path("drama_fetched")
SRC_ROOT = Path("drama_lessons_src")
STAGING_ROOT = Path("drama_staging")
STAGING_MANIFEST_PATH = STAGING_ROOT / "staging_manifest.json"


def to_simplified_chinese(text: str) -> str:
    """将繁体中文转为简体中文（若安装 opencc 则使用标准词库转换，否则保留原文）。"""
    if not text:
        return ""
    if _T2S_CONVERTER is not None:
        try:
            return _T2S_CONVERTER.convert(text)
        except Exception:
            return text
    return text


def compute_pinyin(text: str) -> str:
    """为中文文本生成带声调的空格分隔拼音（未安装 pypinyin 时安全降级为空字符串）。"""
    clean = (text or "").strip()
    if not clean or _pypinyin is None or Style is None:
        return ""
    try:
        syllables = _pypinyin(clean, style=Style.TONE, heteronym=False, errors="default")
        tokens = [item[0].strip() for item in syllables if item and item[0].strip()]
        raw = " ".join(tokens)
        # 清理标点前多余空格
        raw = re.sub(r"\s+([，。！？；：、,.!?;:])", r"\1", raw)
        return raw
    except Exception:
        return ""


def discover_levels() -> list[str]:
    """自动扫描当前项目中已有的级别目录（如 level1, level2, level3），按数字升序排列。"""
    found: set[str] = set()
    for base in (OUT_ROOT, STAGING_ROOT, SRC_ROOT, SRC_ROOT / "_staging"):
        if not base.exists():
            continue
        for child in base.iterdir():
            if child.is_dir() and re.fullmatch(r"level\d+", child.name, flags=re.IGNORECASE):
                found.add(child.name.lower())
    if not found:
        return ["level1", "level2", "level3"]
    return sorted(found, key=lambda s: int(re.sub(r"\D+", "", s) or "0"))


def load_existing_manifest_items() -> list[dict]:
    """读取已发布目录 `drama_fetched/manifest.json` 中的现有课程条目。"""
    manifest_path = OUT_ROOT / "manifest.json"
    if not manifest_path.exists():
        return []
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        items = raw.get("items")
        return items if isinstance(items, list) else []
    except Exception:
        return []


def prompt_text(label: str, default: str = "") -> str:
    """带默认值的终端文本输入提示，直接回车返回默认值。"""
    suffix = f" [默认: {default}]" if default != "" else ""
    try:
        val = input(f"{label}{suffix}: ").strip()
    except EOFError:
        return default
    return val if val != "" else default


def prompt_choice(title: str, options: list[tuple[str, str]], default_idx: int = 1) -> str:
    """终端编号单选菜单，返回选中项的 key。"""
    print(f"\n{title}：")
    for idx, (_, desc) in enumerate(options, start=1):
        mark = " (默认)" if idx == default_idx else ""
        print(f"  [{idx}] {desc}{mark}")
    while True:
        try:
            raw = input(f"请输入选项编号 [1-{len(options)}，回车默认 {default_idx}]: ").strip()
        except EOFError:
            return options[default_idx - 1][0]
        if not raw:
            return options[default_idx - 1][0]
        if raw.isdigit():
            n = int(raw)
            if 1 <= n <= len(options):
                return options[n - 1][0]
        for key, _ in options:
            if raw.lower() == key.lower():
                return key
        print(f"⚠️  无效选择，请输入 1 到 {len(options)} 之间的数字。")


# ==============================================================================
# 课程检索、清单同步与展示逻辑
# ==============================================================================

def _parse_indices(raw: str, max_n: int) -> list[int]:
    """解析序号表达式，支持 '1'、'1,3'、'1-4'、'all'。"""
    txt = (raw or "").strip().lower()
    if not txt:
        return []
    if txt in ("all", "a", "*"):
        return list(range(1, max_n + 1))
    out: list[int] = []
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


def _is_staging_path(p: Path) -> bool:
    return STAGING_ROOT.resolve() in p.resolve().parents


def _is_fetched_path(p: Path) -> bool:
    return OUT_ROOT.resolve() in p.resolve().parents


def _dir_label(root_dir: Path) -> str:
    if root_dir.resolve() == STAGING_ROOT.resolve():
        return f"暂存待审目录 ({STAGING_ROOT}/)"
    return f"已发布目录 ({OUT_ROOT}/)"


def find_lesson_files(
    root_dir: Path,
    lesson_id: str = "",
    level: str = "",
    drama_zh: str = "",
    video_id: str = "",
) -> list[Path]:
    if not root_dir.exists():
        return []
    pattern = f"{level}/*/lesson.json" if level else "*/*/lesson.json"
    matched: list[Path] = []
    for p in sorted(root_dir.glob(pattern)):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        lid = str(data.get("id") or p.parent.name).strip()
        drama = data.get("drama") or {}
        dzh = str(drama.get("title_zh") or "").strip()
        vid = str(drama.get("youtube_video_id") or "").strip()

        if lesson_id and lid != lesson_id.strip():
            continue
        if drama_zh and drama_zh.strip() not in dzh:
            continue
        if video_id and vid != video_id.strip():
            continue
        matched.append(p)
    return matched


def sync_staging_manifest() -> dict:
    """全量重建 drama_staging/staging_manifest.json，确保增删改批后清单完全一致。"""
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    items = []
    for lf in sorted(STAGING_ROOT.glob("*/*/lesson.json")):
        try:
            d = json.loads(lf.read_text(encoding="utf-8"))
        except Exception:
            continue
        drama = d.get("drama") or {}
        ap = d.get("_approval") or {}
        items.append({
            "id": d.get("id") or lf.parent.name,
            "level": d.get("level") or lf.parent.parent.name,
            "hsk_level": d.get("hsk_level", ""),
            "topic_no": d.get("topic_no", 1),
            "topic_zh": (d.get("topic_title") or {}).get("zh", ""),
            "topic_en": (d.get("topic_title") or {}).get("en", ""),
            "drama_zh": drama.get("title_zh", ""),
            "drama_en": (drama.get("title") or {}).get("en", ""),
            "episode": drama.get("episode", 1),
            "timestamp": drama.get("timestamp", "00:00"),
            "end_timestamp": drama.get("end_timestamp", "00:00"),
            "youtube_video_id": drama.get("youtube_video_id", ""),
            "youtube_url": drama.get("youtube_url", ""),
            "approval_status": ap.get("status", "pending_confirmation"),
            "approved": bool(ap.get("approved", False)),
            "quality_ok": bool(ap.get("quality_ok", True)),
            "quality_reasons": ap.get("quality_reasons") or [],
            "gemini_enhanced": bool(ap.get("gemini_enhanced", False)),
            "staging_path": str(lf),
        })
    manifest = {
        "updated_at": time.time(),
        "total_staged": len(items),
        "levels": discover_levels(),
        "items": items,
    }
    STAGING_MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def _build_fetched_manifest_entry(data: dict, dest_file: Path) -> dict:
    drama = data.get("drama") or {}
    return {
        "id": data.get("id", dest_file.parent.name),
        "level": data.get("level", dest_file.parent.parent.name),
        "hsk_level": data.get("hsk_level", ""),
        "topic_no": data.get("topic_no", 1),
        "topic_zh": (data.get("topic_title") or {}).get("zh", ""),
        "topic_en": (data.get("topic_title") or {}).get("en", ""),
        "drama_zh": drama.get("title_zh", ""),
        "drama_en": (drama.get("title") or {}).get("en", ""),
        "episode": drama.get("episode", 1),
        "timestamp": drama.get("timestamp", "00:00"),
        "end_timestamp": drama.get("end_timestamp", "00:30"),
        "platform": "youtube",
        "youtube_video_id": drama.get("youtube_video_id", ""),
        "youtube_url": drama.get("youtube_url", ""),
        "output_path": str(dest_file),
    }


def sync_manifest_for_lesson(data: dict, lesson_path: Path) -> None:
    """同步更新 drama_fetched/manifest.json 或 drama_staging/staging_manifest.json。"""
    if _is_fetched_path(lesson_path):
        manifest_path = OUT_ROOT / "manifest.json"
        if not manifest_path.exists():
            return
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
            items = mdata.get("items") or []
            lid = str(data.get("id") or lesson_path.parent.name).strip()
            lvl = str(data.get("level") or lesson_path.parent.parent.name).strip()
            drama = data.get("drama") or {}
            changed = False
            for it in items:
                if str(it.get("id")) == lid and str(it.get("level")) == lvl:
                    it["drama_zh"] = drama.get("title_zh", it.get("drama_zh", ""))
                    it["drama_en"] = (drama.get("title") or {}).get("en", it.get("drama_en", ""))
                    it["episode"] = drama.get("episode", it.get("episode", 1))
                    it["timestamp"] = drama.get("timestamp", it.get("timestamp", "00:00"))
                    it["end_timestamp"] = drama.get("end_timestamp", it.get("end_timestamp", "00:30"))
                    changed = True
            if changed:
                manifest_path.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"⚠️  同步 manifest.json 时出现警告: {e}")

    elif _is_staging_path(lesson_path):
        try:
            sync_staging_manifest()
        except Exception as e:
            print(f"⚠️  同步 staging_manifest.json 时出现警告: {e}")


def sync_src_file_for_lesson(data: dict) -> None:
    lid = str(data.get("id") or "").strip()
    lvl = str(data.get("level") or "").strip()
    if not lid or not lvl:
        return
    for candidate in (SRC_ROOT / lvl / f"{lid}.json", SRC_ROOT / "_staging" / lvl / f"{lid}.json"):
        if candidate.exists():
            try:
                src_raw = json.loads(candidate.read_text(encoding="utf-8"))
                for k in ("drama", "title", "subtitle", "context", "culture_tip", "dialogue", "vocabulary", "quiz"):
                    if k in data:
                        src_raw[k] = data[k]
                candidate.write_text(json.dumps(src_raw, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass


def display_lesson_full_detail(lesson_path: Path, data: dict) -> None:
    """在修改/批准/删除前完整打印单个 lesson.json 的当前全部内容，供核对判断。"""
    drama = data.get("drama") or {}
    d_title = drama.get("title") or {}
    tt = data.get("topic_title") or {}
    title_obj = data.get("title") or {}
    ctx_obj = data.get("context") or {}
    ctip = data.get("culture_tip") or {}
    ap = data.get("_approval") or {}
    dir_tag = "暂存待审目录 (drama_staging/)" if _is_staging_path(lesson_path) else "已发布目录 (drama_fetched/)"

    print("\n" + "=" * 100)
    print(f"📄 当前课程完整内容检查: {data.get('id', lesson_path.parent.name)}")
    print(f"   所属目录: {dir_tag}")
    print(f"   文件路径: {lesson_path}")
    print("=" * 100)

    print("🎬 【1. 剧集与视频元数据 (drama)】")
    print(f"   • 中文剧名 (title_zh) : {drama.get('title_zh', '')}")
    print(f"   • 英文剧名 (title.en) : {d_title.get('en', '')}")
    print(f"   • 集数 (episode)      : 第 {drama.get('episode', 1)} 集")
    print(f"   • 时间切片            : {drama.get('timestamp', '00:00')} -> {drama.get('end_timestamp', '00:30')}")
    print(f"   • 视频链接            : {drama.get('youtube_url', '')} (ID: {drama.get('youtube_video_id', '')})")
    if ap:
        q_ok = ap.get("quality_ok", True)
        reasons = "; ".join(ap.get("quality_reasons") or [])
        print(f"   • 审核/质检状态       : status={ap.get('status')} | quality_ok={q_ok}" + (f" ({reasons})" if reasons else ""))

    print("\n🏷️  【2. 话题、标题与场景 (topic / title / context)】")
    print(f"   • 级别与话题          : {data.get('level')} ({data.get('hsk_level', '')}) | #{data.get('topic_no')} {tt.get('zh', '')} / {tt.get('en', '')}")
    print(f"   • 课程标题 (title)    : EN: {title_obj.get('en', '')}  |  SV: {title_obj.get('sv', '')}")
    print(f"   • 场景描述 (context)  : EN: {ctx_obj.get('en', '')}")
    if ctx_obj.get("sv"):
        print(f"                         : SV: {ctx_obj.get('sv', '')}")

    dlg = data.get("dialogue") or []
    print(f"\n🗣️  【3. 台词对话 (dialogue，共 {len(dlg)} 句)】")
    if not dlg:
        print("   （暂无台词）")
    for idx, line in enumerate(dlg, start=1):
        ts = line.get("timestamp", "")
        spk = line.get("speaker", "")
        zh = line.get("zh", "")
        py = line.get("pinyin", "")
        en = line.get("en", "")
        sv = line.get("sv", "")
        ts_str = f"[{ts}] " if ts else ""
        print(f"   [{idx:2d}] {ts_str}{spk}: {zh}")
        if py:
            print(f"        拼音: {py}")
        if en:
            print(f"        英文: {en}")
        if sv and sv != en:
            print(f"        瑞文: {sv}")

    vocab = data.get("vocabulary") or []
    print(f"\n📚 【4. 核心词汇 (vocabulary，共 {len(vocab)} 个)】")
    if not vocab:
        print("   （暂无核心词汇）")
    for idx, v in enumerate(vocab, start=1):
        w = v.get("word") or v.get("zh", "")
        pos = v.get("pos", "")
        py = v.get("pinyin", "")
        en = v.get("en") or v.get("meaning_en", "")
        sv = v.get("sv", "")
        note = v.get("note") or {}
        note_en = note.get("en", "") if isinstance(note, dict) else str(note)
        pos_str = f"[{pos}] " if pos else ""
        print(f"   [{idx:2d}] {w} ({py}) {pos_str}— EN: {en}" + (f" | SV: {sv}" if sv and sv != en else ""))
        if note_en:
            print(f"        备注: {note_en}")

    print("\n💡 【5. 文化与语用贴士 (culture_tip)】")
    if isinstance(ctip, dict) and (ctip.get("zh") or ctip.get("en") or ctip.get("sv")):
        if ctip.get("zh"):
            print(f"   • 中文: {ctip.get('zh')}")
        if ctip.get("en"):
            print(f"   • 英文: {ctip.get('en')}")
        if ctip.get("sv"):
            print(f"   • 瑞文: {ctip.get('sv')}")
    else:
        print("   （暂无文化贴士）")

    quiz = data.get("quiz") or {}
    print("\n📝 【6. 课后测验题 (quiz)】")
    if isinstance(quiz, dict) and quiz.get("question"):
        q_obj = quiz.get("question")
        q_en = q_obj.get("en", "") if isinstance(q_obj, dict) else str(q_obj)
        q_zh = q_obj.get("zh", "") if isinstance(q_obj, dict) else ""
        print(f"   • 题目: {q_zh or q_en}" + (f" ({q_en})" if q_zh and q_en else ""))
        opts = quiz.get("options") or []
        ans_idx = quiz.get("answer_index", 0)
        for oi, opt in enumerate(opts):
            if isinstance(opt, dict):
                o_txt = opt.get("zh") or opt.get("en") or str(opt)
            else:
                o_txt = str(opt)
            mark = " ✅ [正确答案]" if oi == ans_idx else ""
            print(f"     ({oi + 1}) {o_txt}{mark}")
        exp = quiz.get("explanation") or {}
        if isinstance(exp, dict) and (exp.get("en") or exp.get("zh")):
            print(f"   • 解析: {exp.get('zh') or exp.get('en')}")
    else:
        print("   （暂无测验题）")
    print("=" * 100)


# ==============================================================================
# 批准发布与安全删除逻辑
# ==============================================================================

def approve_lesson_files(files: list[Path], auto_yes: bool = False) -> int:
    """
    批准待审目录 (`drama_staging/`) 中的课程并发布到 `drama_fetched/`。
    若传入已发布目录的文件，会自动跳过并提示禁止重复批准。
    """
    staging_targets: list[tuple[Path, dict]] = []
    for lf in files:
        if not _is_staging_path(lf):
            print(f"⚠️  跳过非待审目录文件（已发布目录不可执行批准操作）: {lf}")
            continue
        if not lf.exists():
            continue
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
            staging_targets.append((lf, data))
        except Exception as e:
            print(f"⚠️  读取失败，跳过 {lf}: {e}")

    if not staging_targets:
        print("ℹ️  没有可批准的暂存课程（仅支持批准 drama_staging/ 目录下的课程）。")
        return 0

    print("\n" + "-" * 90)
    print(f"🚀 准备从【暂存待审目录 ({STAGING_ROOT}/)】批准以下 {len(staging_targets)} 节课程发布到【已发布目录 ({OUT_ROOT}/)】：")
    for idx, (p, d) in enumerate(staging_targets, start=1):
        dr = d.get("drama") or {}
        tt = (d.get("topic_title") or {}).get("zh", "")
        print(
            f"  ({idx:2d}) {d.get('id', p.parent.name)} | 《{dr.get('title_zh', '')}》"
            f"EP{int(dr.get('episode') or 1):02d} | 话题:{tt} | 来源: {p}"
        )
    print("-" * 90)

    if not auto_yes:
        ans = input(f"\n请进行二次确认：输入 y 正式批准并发布到 {OUT_ROOT}/（供 build_page.py 读取），其他键取消: ").strip().lower()
        if ans not in ("y", "yes"):
            print(f"⏹️  已取消批准，课程继续保留在 {STAGING_ROOT}/ 中。")
            return 0

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    merged_by_key: dict[tuple[str, str], dict] = {}
    for old_item in load_existing_manifest_items():
        merged_by_key[(str(old_item.get("level") or ""), str(old_item.get("id") or ""))] = old_item

    approved_count = 0
    now_iso = datetime.datetime.now().isoformat(timespec="seconds")

    for staged_file, data in staging_targets:
        lvl = str(data.get("level") or staged_file.parent.parent.name).strip()
        lid = str(data.get("id") or staged_file.parent.name).strip()

        prev_ap = data.get("_approval") or {}
        data["_approval"] = {
            "status": "approved",
            "approved": True,
            "approved_at": now_iso,
            "approved_by": "lesson_reviewer.py",
            "quality_ok": bool(prev_ap.get("quality_ok", True)),
            "gemini_enhanced": bool(prev_ap.get("gemini_enhanced", False)),
        }

        dest_dir = OUT_ROOT / lvl / lid
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / "lesson.json"
        dest_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        if staged_file.parent.exists():
            shutil.rmtree(staged_file.parent, ignore_errors=True)
        src_staging_draft = SRC_ROOT / "_staging" / lvl / f"{lid}.json"
        if src_staging_draft.exists():
            src_pub_dir = SRC_ROOT / lvl
            src_pub_dir.mkdir(parents=True, exist_ok=True)
            (src_pub_dir / f"{lid}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            src_staging_draft.unlink(missing_ok=True)

        merged_by_key[(lvl, lid)] = _build_fetched_manifest_entry(data, dest_file)
        approved_count += 1
        print(f"✅ 已批准并发布: {dest_file}")

    manifest_path = OUT_ROOT / "manifest.json"
    manifest_path.write_text(
        json.dumps({"levels": discover_levels(), "items": list(merged_by_key.values())}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    sync_staging_manifest()
    print(f"\n🎉 批准完成：共发布 {approved_count} 节课程至 {OUT_ROOT}/，可运行 build_page.py 更新网页。")
    return approved_count


def delete_lesson_files(files: list[Path], auto_yes: bool = False) -> int:
    """
    删除课程文件及其所在 `<lesson_id>/` 目录（同时支持 drama_staging/ 与 drama_fetched/）。
    强制二次确认，并明确展示所在目录警告，防止误删已发布内容。
    """
    valid_targets: list[tuple[Path, dict]] = []
    for lf in files:
        if not lf.exists():
            continue
        try:
            d = json.loads(lf.read_text(encoding="utf-8"))
        except Exception:
            d = {"id": lf.parent.name, "level": lf.parent.parent.name}
        valid_targets.append((lf, d))

    if not valid_targets:
        print("ℹ️  没有可删除的有效课程文件。")
        return 0

    has_fetched = any(_is_fetched_path(lf) for lf, _ in valid_targets)
    has_staging = any(_is_staging_path(lf) for lf, _ in valid_targets)

    print("\n" + "!" * 90)
    print(f"🗑️  【删除操作二次确认】即将永久删除以下 {len(valid_targets)} 节课程：")
    if has_fetched and not has_staging:
        print(f"   ⚠️  警告：你正在操作的是【已发布目录: {OUT_ROOT}/】！删除后将从正式站点清单中移除！")
    elif has_staging and not has_fetched:
        print(f"   📂 确认目录：你正在操作的是【暂存待审目录: {STAGING_ROOT}/】（不影响 {OUT_ROOT}/ 已发布课程）。")
    else:
        print(f"   ⚠️  警告：目标同时包含【{STAGING_ROOT}/】与【{OUT_ROOT}/】目录下的课程！")

    for idx, (lf, d) in enumerate(valid_targets, start=1):
        dr = d.get("drama") or {}
        tt = (d.get("topic_title") or {}).get("zh", "")
        dir_badge = "已发布目录 drama_fetched/" if _is_fetched_path(lf) else "暂存待审目录 drama_staging/"
        print(
            f"   ({idx:2d}) [{dir_badge}] {d.get('id', lf.parent.name)} | 《{dr.get('title_zh', '')}》"
            f"EP{int(dr.get('episode') or 1):02d} | 话题:{tt}"
        )
        print(f"        路径: {lf.parent}/")
    print("!" * 90)

    if not auto_yes:
        prompt_msg = (
            "\n⚠️  请再次确认：以上课程均位于上述目录中，删除后不可恢复！输入 y 确认永久删除，其他键取消: "
        )
        ans = input(prompt_msg).strip().lower()
        if ans not in ("y", "yes"):
            print("⏹️  已取消删除，所有文件保持原样。")
            return 0

    deleted_count = 0
    removed_fetched_keys: set[tuple[str, str]] = set()
    touched_staging = False

    for lf, d in valid_targets:
        lvl = str(d.get("level") or lf.parent.parent.name).strip()
        lid = str(d.get("id") or lf.parent.name).strip()
        is_fetched = _is_fetched_path(lf)
        is_staging = _is_staging_path(lf)

        if lf.parent.exists():
            shutil.rmtree(lf.parent, ignore_errors=True)

        if is_fetched:
            removed_fetched_keys.add((lvl, lid))
            src_pub = SRC_ROOT / lvl / f"{lid}.json"
            if src_pub.exists():
                src_pub.unlink(missing_ok=True)
            print(f"🗑️  已从【已发布目录 {OUT_ROOT}/】删除: {lvl}/{lid}")
        elif is_staging:
            touched_staging = True
            src_stg = SRC_ROOT / "_staging" / lvl / f"{lid}.json"
            if src_stg.exists():
                src_stg.unlink(missing_ok=True)
            print(f"🗑️  已从【暂存待审目录 {STAGING_ROOT}/】删除: {lvl}/{lid}")
        else:
            print(f"🗑️  已删除: {lf.parent}")

        deleted_count += 1

    if removed_fetched_keys:
        manifest_path = OUT_ROOT / "manifest.json"
        if manifest_path.exists():
            try:
                old_items = load_existing_manifest_items()
                kept_items = [
                    it for it in old_items
                    if (str(it.get("level") or ""), str(it.get("id") or "")) not in removed_fetched_keys
                ]
                manifest_path.write_text(
                    json.dumps({"levels": discover_levels(), "items": kept_items}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                print(f"🔄 已同步更新 {manifest_path}（移除 {len(removed_fetched_keys)} 条已删记录）。")
            except Exception as e:
                print(f"⚠️  更新 {manifest_path} 失败: {e}")

    if touched_staging:
        sync_staging_manifest()

    print(f"\n✅ 删除完成：共永久删除 {deleted_count} 节课程。")
    return deleted_count


# ==============================================================================
# 字段修改与同步回写逻辑
# ==============================================================================

def apply_mutations_to_lesson_data(
    data: dict,
    new_drama_zh: Optional[str] = None,
    new_drama_en: Optional[str] = None,
    new_episode: Optional[int] = None,
    new_timestamp: Optional[str] = None,
    new_end_timestamp: Optional[str] = None,
    new_title_en: Optional[str] = None,
    new_title_sv: Optional[str] = None,
    new_context_en: Optional[str] = None,
    new_context_sv: Optional[str] = None,
    new_culture_zh: Optional[str] = None,
    new_culture_en: Optional[str] = None,
    new_culture_sv: Optional[str] = None,
    line_index: Optional[int] = None,
    line_speaker: Optional[str] = None,
    line_zh: Optional[str] = None,
    line_en: Optional[str] = None,
    line_sv: Optional[str] = None,
    add_vocab_word: Optional[str] = None,
    add_vocab_en: Optional[str] = None,
    add_vocab_sv: Optional[str] = None,
    remove_vocab_word: Optional[str] = None,
    json_patch_path: Optional[str] = None,
) -> bool:
    """实际修改内存中的 lesson.json 字典结构，返回是否有变更。"""
    mutated = False
    drama = data.setdefault("drama", {})

    if new_drama_zh is not None and new_drama_zh.strip():
        old_zh = str(drama.get("title_zh") or "")
        target_zh = to_simplified_chinese(new_drama_zh.strip())
        if old_zh != target_zh:
            drama["title_zh"] = target_zh
            d_title = drama.setdefault("title", {})
            d_title["zh"] = target_zh
            for field_name in ("title", "context", "subtitle"):
                if isinstance(data.get(field_name), dict):
                    for lang_k in ("zh", "en", "sv"):
                        val = str(data[field_name].get(lang_k) or "")
                        if old_zh and old_zh in val:
                            data[field_name][lang_k] = val.replace(old_zh, target_zh)
            mutated = True

    if new_drama_en is not None and new_drama_en.strip():
        d_title = drama.setdefault("title", {})
        if d_title.get("en") != new_drama_en.strip():
            d_title["en"] = new_drama_en.strip()
            mutated = True

    if new_episode is not None and new_episode > 0:
        if int(drama.get("episode") or 1) != int(new_episode):
            drama["episode"] = int(new_episode)
            mutated = True

    if new_timestamp is not None and new_timestamp.strip():
        if drama.get("timestamp") != new_timestamp.strip():
            drama["timestamp"] = new_timestamp.strip()
            mutated = True

    if new_end_timestamp is not None and new_end_timestamp.strip():
        if drama.get("end_timestamp") != new_end_timestamp.strip():
            drama["end_timestamp"] = new_end_timestamp.strip()
            mutated = True

    if new_title_en is not None and new_title_en.strip():
        t_obj = data.setdefault("title", {})
        t_obj["en"] = new_title_en.strip()
        if not t_obj.get("sv"):
            t_obj["sv"] = new_title_en.strip()
        mutated = True

    if new_title_sv is not None and new_title_sv.strip():
        t_obj = data.setdefault("title", {})
        t_obj["sv"] = new_title_sv.strip()
        mutated = True

    if new_context_en is not None and new_context_en.strip():
        ctx = data.setdefault("context", {})
        ctx["en"] = new_context_en.strip()
        if not ctx.get("sv"):
            ctx["sv"] = new_context_en.strip()
        mutated = True

    if new_context_sv is not None and new_context_sv.strip():
        ctx = data.setdefault("context", {})
        ctx["sv"] = new_context_sv.strip()
        mutated = True

    if any(x is not None and x.strip() for x in (new_culture_zh, new_culture_en, new_culture_sv)):
        ctip = data.setdefault("culture_tip", {})
        if new_culture_zh and new_culture_zh.strip():
            ctip["zh"] = to_simplified_chinese(new_culture_zh.strip())
        if new_culture_en and new_culture_en.strip():
            ctip["en"] = new_culture_en.strip()
        if new_culture_sv and new_culture_sv.strip():
            ctip["sv"] = new_culture_sv.strip()
        mutated = True

    dialogue = data.get("dialogue") or []
    if line_index is not None and 0 <= line_index < len(dialogue):
        target_line = dialogue[line_index]
        if line_speaker is not None and line_speaker.strip():
            target_line["speaker"] = line_speaker.strip()
            mutated = True
        if line_zh is not None and line_zh.strip():
            s_zh = to_simplified_chinese(line_zh.strip())
            target_line["zh"] = s_zh
            target_line["pinyin"] = compute_pinyin(s_zh) or target_line.get("pinyin", "")
            mutated = True
        if line_en is not None and line_en.strip():
            target_line["en"] = line_en.strip()
            mutated = True
        if line_sv is not None and line_sv.strip():
            target_line["sv"] = line_sv.strip()
            mutated = True

    vocab = data.setdefault("vocabulary", [])
    if remove_vocab_word and remove_vocab_word.strip():
        rm_w = remove_vocab_word.strip()
        before_len = len(vocab)
        data["vocabulary"] = [
            v for v in vocab if str(v.get("word") or v.get("zh") or "").strip() != rm_w
        ]
        vocab = data["vocabulary"]
        if len(vocab) != before_len:
            mutated = True

    if add_vocab_word and add_vocab_word.strip():
        aw = to_simplified_chinese(add_vocab_word.strip())
        aen = (add_vocab_en or f"Expression ({aw})").strip()
        asv = (add_vocab_sv or aen).strip()
        replaced = False
        for v in vocab:
            if str(v.get("word") or v.get("zh") or "").strip() == aw:
                v["en"] = aen
                v["sv"] = asv
                v["pinyin"] = compute_pinyin(aw) or v.get("pinyin", "")
                replaced = True
                break
        if not replaced:
            vocab.append({
                "word": aw,
                "pos": "expression" if len(aw) == 4 else "noun",
                "pinyin": compute_pinyin(aw),
                "en": aen,
                "sv": asv,
                "note": {"en": f"Edited manually: {aw}", "sv": f"Manuellt redigerad: {aw}"},
            })
        mutated = True

    if json_patch_path:
        patch_obj = json.loads(Path(json_patch_path).read_text(encoding="utf-8"))
        if isinstance(patch_obj, dict):
            for k, v in patch_obj.items():
                if k == "drama" and isinstance(v, dict):
                    data.setdefault("drama", {}).update(v)
                else:
                    data[k] = v
            mutated = True

    return mutated


def save_lesson_and_sync(lesson_path: Path, data: dict) -> None:
    """持久化写入 lesson.json 并同步更新 manifest 和 src 草稿。"""
    lesson_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    sync_manifest_for_lesson(data, lesson_path)
    sync_src_file_for_lesson(data)


def modify_lessons(
    files: list[Path],
    new_drama_zh: Optional[str] = None,
    new_drama_en: Optional[str] = None,
    new_episode: Optional[int] = None,
    new_timestamp: Optional[str] = None,
    new_end_timestamp: Optional[str] = None,
    new_title_en: Optional[str] = None,
    new_title_sv: Optional[str] = None,
    new_context_en: Optional[str] = None,
    new_context_sv: Optional[str] = None,
    new_culture_zh: Optional[str] = None,
    new_culture_en: Optional[str] = None,
    new_culture_sv: Optional[str] = None,
    line_index: Optional[int] = None,
    line_speaker: Optional[str] = None,
    line_zh: Optional[str] = None,
    line_en: Optional[str] = None,
    line_sv: Optional[str] = None,
    add_vocab_word: Optional[str] = None,
    add_vocab_en: Optional[str] = None,
    add_vocab_sv: Optional[str] = None,
    remove_vocab_word: Optional[str] = None,
    json_patch_path: Optional[str] = None,
) -> int:
    modified_count = 0
    for lf in files:
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"⚠️  读取失败，跳过 {lf}: {e}")
            continue

        changed = apply_mutations_to_lesson_data(
            data,
            new_drama_zh=new_drama_zh,
            new_drama_en=new_drama_en,
            new_episode=new_episode,
            new_timestamp=new_timestamp,
            new_end_timestamp=new_end_timestamp,
            new_title_en=new_title_en,
            new_title_sv=new_title_sv,
            new_context_en=new_context_en,
            new_context_sv=new_context_sv,
            new_culture_zh=new_culture_zh,
            new_culture_en=new_culture_en,
            new_culture_sv=new_culture_sv,
            line_index=line_index,
            line_speaker=line_speaker,
            line_zh=line_zh,
            line_en=line_en,
            line_sv=line_sv,
            add_vocab_word=add_vocab_word,
            add_vocab_en=add_vocab_en,
            add_vocab_sv=add_vocab_sv,
            remove_vocab_word=remove_vocab_word,
            json_patch_path=json_patch_path,
        )
        if changed:
            save_lesson_and_sync(lf, data)
            modified_count += 1
            print(f"✏️  已修改并回写: {lf}")
        else:
            print(f"ℹ️  无字段变更，未修改: {lf}")

    print(f"\n✅ 修改执行完成：共实际修改 {modified_count} 个 lesson.json。")
    return modified_count


# ==============================================================================
# 交互式审核与编辑界面
# ==============================================================================

def interactive_single_lesson_editor(lesson_path: Path) -> None:
    """
    单节课程深度编辑器：
    - 先完整展示当前内容；
    - 暂存待审目录支持：修改 + 批准发布 + 删除；
    - 已发布目录支持：修改 + 删除（不提供批准选项）。
    """
    try:
        data = json.loads(lesson_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"⚠️  无法读取文件 {lesson_path}: {e}")
        return

    is_staging = _is_staging_path(lesson_path)
    display_lesson_full_detail(lesson_path, data)

    while True:
        if not lesson_path.exists():
            break

        drama = data.setdefault("drama", {})
        title_obj = data.setdefault("title", {})
        ctx_obj = data.setdefault("context", {})
        ctip = data.setdefault("culture_tip", {})
        dlg = data.setdefault("dialogue", [])
        vocab = data.setdefault("vocabulary", [])
        quiz = data.setdefault("quiz", {})

        dir_hint = f"暂存待审目录: {STAGING_ROOT}/" if is_staging else f"已发布目录: {OUT_ROOT}/"
        print(f"\n🛠️  操作菜单 — {data.get('id', lesson_path.parent.name)} [{dir_hint}]（直接回车返回列表）")
        print("  [1] 修改剧集信息 (中文剧名 / 英文剧名 / 集数 / 起止时间)")
        print("  [2] 修改课程标题与场景描述 (title / context)")
        print(f"  [3] 修改或删除台词句子 (dialogue，当前 {len(dlg)} 句)")
        print(f"  [4] 新增、修改或删除核心词汇 (vocabulary，当前 {len(vocab)} 个)")
        print("  [5] 修改文化与语用贴士 (culture_tip)")
        print("  [6] 修改课后测验题与解析 (quiz)")
        print("  [v] 重新完整查看当前全部内容")
        if is_staging:
            print(f"  [a] ✅ 批准并发布此课程到 {OUT_ROOT}/（二次确认后移出暂存区）")
            print("  [d] 🗑️  删除此暂存课程（二次确认后永久移除）")
        else:
            print(f"  [d] 🗑️  删除此已发布课程（二次确认后从 {OUT_ROOT}/ 永久移除）")
        print("  [0] 完成并返回课程列表")

        prompt_hint = "请选择操作 [0-6 / v / a / d]: " if is_staging else "请选择操作 [0-6 / v / d]: "
        choice = input(prompt_hint).strip().lower()
        if choice in ("0", "q", ""):
            break

        if choice == "v":
            display_lesson_full_detail(lesson_path, data)
            continue

        if choice == "a":
            if not is_staging:
                print(f"⚠️  当前课程已在【已发布目录 {OUT_ROOT}/】中，无需重复批准。")
                continue
            approved = approve_lesson_files([lesson_path], auto_yes=False)
            if approved > 0:
                break
            continue

        if choice == "d":
            deleted = delete_lesson_files([lesson_path], auto_yes=False)
            if deleted > 0:
                break
            continue

        if choice == "1":
            d_title = drama.setdefault("title", {})
            print(
                f"\n当前剧集信息：中文剧名=《{drama.get('title_zh', '')}》 | 英文剧名={d_title.get('en', '')} "
                f"| 集数={drama.get('episode', 1)} | 时间={drama.get('timestamp', '00:00')}-{drama.get('end_timestamp', '00:30')}"
            )
            new_zh = prompt_text("新的中文剧名", drama.get("title_zh", ""))
            new_en = prompt_text("新的英文剧名", d_title.get("en", ""))
            new_ep_s = prompt_text("新的集数", str(drama.get("episode", 1)))
            new_ts = prompt_text("开始时间 (MM:SS)", drama.get("timestamp", "00:00"))
            new_end_ts = prompt_text("结束时间 (MM:SS)", drama.get("end_timestamp", "00:30"))

            changed = apply_mutations_to_lesson_data(
                data,
                new_drama_zh=new_zh if new_zh != drama.get("title_zh", "") else None,
                new_drama_en=new_en if new_en != d_title.get("en", "") else None,
                new_episode=int(new_ep_s) if new_ep_s.isdigit() and int(new_ep_s) > 0 else None,
                new_timestamp=new_ts if new_ts != drama.get("timestamp", "") else None,
                new_end_timestamp=new_end_ts if new_end_ts != drama.get("end_timestamp", "") else None,
            )
            if changed:
                save_lesson_and_sync(lesson_path, data)
                print("💾 已保存剧集信息修改。")

        elif choice == "2":
            print(f"\n当前标题 EN: {title_obj.get('en', '')}")
            print(f"当前标题 SV: {title_obj.get('sv', '')}")
            print(f"当前场景 EN: {ctx_obj.get('en', '')}")
            print(f"当前场景 SV: {ctx_obj.get('sv', '')}")
            nt_en = prompt_text("课程标题 (EN)", title_obj.get("en", ""))
            nt_sv = prompt_text("课程标题 (SV)", title_obj.get("sv", ""))
            nc_en = prompt_text("场景描述 (EN)", ctx_obj.get("en", ""))
            nc_sv = prompt_text("场景描述 (SV)", ctx_obj.get("sv", ""))
            changed = apply_mutations_to_lesson_data(
                data,
                new_title_en=nt_en if nt_en != title_obj.get("en", "") else None,
                new_title_sv=nt_sv if nt_sv != title_obj.get("sv", "") else None,
                new_context_en=nc_en if nc_en != ctx_obj.get("en", "") else None,
                new_context_sv=nc_sv if nc_sv != ctx_obj.get("sv", "") else None,
            )
            if changed:
                save_lesson_and_sync(lesson_path, data)
                print("💾 已保存标题与场景修改。")

        elif choice == "3":
            if not dlg:
                print("⚠️  当前课程暂无台词。")
                continue
            print("\n当前台词列表：")
            for i, line in enumerate(dlg, start=1):
                print(f"  [{i:2d}] [{line.get('speaker', '')}] {line.get('zh', '')}")
                print(f"       拼音: {line.get('pinyin', '')} | EN: {line.get('en', '')}")
            act = input("输入要修改的台词编号（如 2），或输入 'd 2' 删除第 2 句（回车返回）: ").strip()
            if not act:
                continue
            if act.lower().startswith("d "):
                idx_s = act.split(None, 1)[1].strip()
                if idx_s.isdigit() and 1 <= int(idx_s) <= len(dlg):
                    removed = dlg.pop(int(idx_s) - 1)
                    save_lesson_and_sync(lesson_path, data)
                    print(f"🗑️  已删除台词: {removed.get('zh', '')}")
            elif act.isdigit() and 1 <= int(act) <= len(dlg):
                idx0 = int(act) - 1
                line = dlg[idx0]
                print(f"\n正在编辑第 {act} 句：")
                print(f"  说话人: {line.get('speaker', '')}")
                print(f"  中文  : {line.get('zh', '')}")
                print(f"  拼音  : {line.get('pinyin', '')}")
                print(f"  英文  : {line.get('en', '')}")
                print(f"  瑞文  : {line.get('sv', '')}")
                n_spk = prompt_text("说话人", line.get("speaker", ""))
                n_zh = prompt_text("中文台词（修改后会自动重算拼音）", line.get("zh", ""))
                n_en = prompt_text("英文翻译", line.get("en", ""))
                n_sv = prompt_text("瑞文翻译", line.get("sv", ""))
                changed = apply_mutations_to_lesson_data(
                    data,
                    line_index=idx0,
                    line_speaker=n_spk if n_spk != line.get("speaker", "") else None,
                    line_zh=n_zh if n_zh != line.get("zh", "") else None,
                    line_en=n_en if n_en != line.get("en", "") else None,
                    line_sv=n_sv if n_sv != line.get("sv", "") else None,
                )
                if changed:
                    save_lesson_and_sync(lesson_path, data)
                    print("💾 已保存该句台词修改。")

        elif choice == "4":
            print("\n当前核心词汇列表：")
            for i, v in enumerate(vocab, start=1):
                w = v.get("word") or v.get("zh", "")
                print(f"  [{i:2d}] {w} ({v.get('pinyin', '')}) — EN: {v.get('en', '')} | SV: {v.get('sv', '')}")
            v_act = input("输入编号修改该词（如 1）、'd 1' 删除该词、'a' 新增词汇（回车返回）: ").strip()
            if not v_act:
                continue
            if v_act.lower().startswith("d "):
                idx_s = v_act.split(None, 1)[1].strip()
                if idx_s.isdigit() and 1 <= int(idx_s) <= len(vocab):
                    removed = vocab.pop(int(idx_s) - 1)
                    save_lesson_and_sync(lesson_path, data)
                    print(f"🗑️  已删除词汇: {removed.get('word') or removed.get('zh', '')}")
            elif v_act.lower() in ("a", "add"):
                nw = prompt_text("新增中文词汇", "")
                if nw.strip():
                    nen = prompt_text("英文释义 (EN)", "")
                    nsv = prompt_text("瑞文释义 (SV)", nen)
                    apply_mutations_to_lesson_data(
                        data,
                        add_vocab_word=nw.strip(),
                        add_vocab_en=nen.strip() or None,
                        add_vocab_sv=nsv.strip() or None,
                    )
                    save_lesson_and_sync(lesson_path, data)
                    print(f"💾 已新增词汇: {nw.strip()}")
            elif v_act.isdigit() and 1 <= int(v_act) <= len(vocab):
                item = vocab[int(v_act) - 1]
                w_key = "word" if "word" in item else "zh"
                print(f"\n正在编辑词汇 [{v_act}]: {item.get(w_key, '')} ({item.get('pinyin', '')})")
                nw = prompt_text("词条中文", item.get(w_key, ""))
                np = prompt_text("拼音", item.get("pinyin", ""))
                nen = prompt_text("英文释义 (EN)", item.get("en", ""))
                nsv = prompt_text("瑞文释义 (SV)", item.get("sv", ""))
                if nw.strip():
                    s_w = to_simplified_chinese(nw.strip())
                    item[w_key] = s_w
                    if np.strip() == item.get("pinyin", ""):
                        item["pinyin"] = compute_pinyin(s_w) or item.get("pinyin", "")
                if np.strip():
                    item["pinyin"] = np.strip()
                if nen.strip():
                    item["en"] = nen.strip()
                if nsv.strip():
                    item["sv"] = nsv.strip()
                save_lesson_and_sync(lesson_path, data)
                print("💾 已保存词汇修改。")

        elif choice == "5":
            print("\n当前文化贴士：")
            print(f"  中文: {ctip.get('zh', '')}")
            print(f"  英文: {ctip.get('en', '')}")
            print(f"  瑞文: {ctip.get('sv', '')}")
            n_czh = prompt_text("文化贴士 (中文)", ctip.get("zh", ""))
            n_cen = prompt_text("文化贴士 (英文)", ctip.get("en", ""))
            n_csv = prompt_text("文化贴士 (瑞文)", ctip.get("sv", ""))
            changed = apply_mutations_to_lesson_data(
                data,
                new_culture_zh=n_czh if n_czh != ctip.get("zh", "") else None,
                new_culture_en=n_cen if n_cen != ctip.get("en", "") else None,
                new_culture_sv=n_csv if n_csv != ctip.get("sv", "") else None,
            )
            if changed:
                save_lesson_and_sync(lesson_path, data)
                print("💾 已保存文化贴士修改。")

        elif choice == "6":
            if not isinstance(quiz, dict) or not quiz.get("question"):
                print("⚠️  当前课程暂无测验题结构。")
                continue
            q_obj = quiz.setdefault("question", {})
            opts = quiz.setdefault("options", [])
            exp_obj = quiz.setdefault("explanation", {})
            quiz_changed = False

            while True:
                print("\n当前测验题详情：")
                if isinstance(q_obj, dict):
                    print(f"  题目 EN: {q_obj.get('en', '')}")
                    if q_obj.get("zh"):
                        print(f"  题目 ZH: {q_obj.get('zh', '')}")
                else:
                    print(f"  题目: {q_obj}")
                for oi, opt in enumerate(opts):
                    mark = " ✅" if oi == quiz.get("answer_index", 0) else ""
                    if isinstance(opt, dict):
                        o_disp = f"EN: {opt.get('en', '')}" + (f" | SV: {opt.get('sv', '')}" if opt.get("sv") else "")
                    else:
                        o_disp = str(opt)
                    print(f"  选项 ({oi + 1}): {o_disp}{mark}")
                if isinstance(exp_obj, dict):
                    print(f"  解析 EN: {exp_obj.get('en', '')}")
                    if exp_obj.get("zh"):
                        print(f"  解析 ZH: {exp_obj.get('zh', '')}")
                else:
                    print(f"  解析: {exp_obj}")

                print("\n测验题编辑选项：")
                print("  [q] 修改题目 (EN / ZH)")
                print(f"  [o] 修改某个选项内容（输入 o 或 o 1，当前共 {len(opts)} 个选项）")
                print(f"  [a] 修改正确答案序号 [1-{len(opts)}]")
                print("  [e] 修改解析 (EN / ZH)")
                print("  [0] 完成测验题修改并返回")

                q_act = input("请选择测验题操作 [q / o / a / e / 0]: ").strip().lower()
                if q_act in ("0", "back", "b", ""):
                    break

                if q_act in ("q", "question"):
                    if isinstance(q_obj, dict):
                        nq_en = prompt_text("修改题目 (EN)", q_obj.get("en", ""))
                        if nq_en != q_obj.get("en", ""):
                            q_obj["en"] = nq_en
                            quiz_changed = True
                        if "zh" in q_obj or prompt_text("是否设置/修改中文题目 ZH? (y/回车跳过)", "").lower() in ("y", "yes"):
                            nq_zh = prompt_text("修改题目 (ZH)", q_obj.get("zh", ""))
                            if nq_zh != q_obj.get("zh", ""):
                                q_obj["zh"] = nq_zh
                                quiz_changed = True
                    else:
                        nq_txt = prompt_text("修改题目", str(q_obj))
                        if nq_txt != str(q_obj):
                            quiz["question"] = nq_txt
                            q_obj = quiz["question"]
                            quiz_changed = True

                elif q_act == "o" or q_act.startswith("o "):
                    if not opts:
                        print("⚠️  当前没有可修改的选项。")
                        continue
                    parts = q_act.split(None, 1)
                    if len(parts) == 2 and parts[1].strip().isdigit():
                        opt_pick = parts[1].strip()
                    else:
                        opt_pick = prompt_text(f"要修改第几个选项 [1-{len(opts)}]", "1")
                    if not (opt_pick.isdigit() and 1 <= int(opt_pick) <= len(opts)):
                        print(f"⚠️  无效选项编号，请输入 1 到 {len(opts)}。")
                        continue
                    oi0 = int(opt_pick) - 1
                    cur_opt = opts[oi0]
                    if isinstance(cur_opt, dict):
                        cur_en = str(cur_opt.get("en") or "")
                        cur_sv = str(cur_opt.get("sv") or "")
                        n_oen = prompt_text(f"选项 ({oi0 + 1}) 英文 (EN)", cur_en)
                        n_osv = prompt_text(f"选项 ({oi0 + 1}) 瑞文 (SV)", cur_sv)
                        if n_oen != cur_en:
                            cur_opt["en"] = n_oen
                            quiz_changed = True
                        if n_osv != cur_sv or "sv" in cur_opt:
                            cur_opt["sv"] = n_osv
                            quiz_changed = True
                    else:
                        cur_s = str(cur_opt)
                        n_os = prompt_text(f"选项 ({oi0 + 1}) 内容", cur_s)
                        if n_os != cur_s:
                            opts[oi0] = n_os
                            quiz_changed = True

                elif q_act in ("a", "ans", "answer"):
                    cur_ans = int(quiz.get("answer_index", 0)) + 1
                    ans_s = prompt_text(f"修改正确答案序号 [1-{len(opts)}]", str(cur_ans))
                    if ans_s.isdigit() and 1 <= int(ans_s) <= len(opts):
                        new_idx0 = int(ans_s) - 1
                        if new_idx0 != quiz.get("answer_index", 0):
                            quiz["answer_index"] = new_idx0
                            quiz_changed = True
                    else:
                        print(f"⚠️  无效序号，请输入 1 到 {len(opts)}。")

                elif q_act in ("e", "exp", "explanation"):
                    if isinstance(exp_obj, dict):
                        cur_een = str(exp_obj.get("en") or "")
                        nexp_en = prompt_text("修改解析 (EN)", cur_een)
                        if nexp_en != cur_een:
                            exp_obj["en"] = nexp_en
                            quiz_changed = True
                        if "zh" in exp_obj or prompt_text("是否设置/修改中文解析 ZH? (y/回车跳过)", "").lower() in ("y", "yes"):
                            cur_ezh = str(exp_obj.get("zh") or "")
                            nexp_zh = prompt_text("修改解析 (ZH)", cur_ezh)
                            if nexp_zh != cur_ezh:
                                exp_obj["zh"] = nexp_zh
                                quiz_changed = True
                    else:
                        cur_es = str(exp_obj)
                        nexp_s = prompt_text("修改解析", cur_es)
                        if nexp_s != cur_es:
                            quiz["explanation"] = nexp_s
                            exp_obj = quiz["explanation"]
                            quiz_changed = True
                else:
                    print("⚠️  无效输入，请输入 q、o、a、e 或 0。")

            if quiz_changed:
                save_lesson_and_sync(lesson_path, data)
                print("💾 已保存测验题修改。")
            else:
                print("ℹ️  测验题无修改。")


def interactive_review() -> None:
    while True:
        root_choice = prompt_choice(
            "请选择要审核/管理哪个目录下的 lesson.json",
            [
                ("staging", f"暂存待审目录 ({STAGING_ROOT}/) — 支持查看 / 修改 / 批准发布 / 删除"),
                ("fetched", f"已发布目录 ({OUT_ROOT}/) — 支持查看 / 修改 / 删除"),
            ],
            default_idx=1,
        )
        is_staging = root_choice == "staging"
        root_dir = STAGING_ROOT if is_staging else OUT_ROOT
        dir_title = _dir_label(root_dir)

        while True:
            all_files = find_lesson_files(root_dir)
            if not all_files:
                print(f"\nℹ️  当前【{dir_title}】下没有 lesson.json。")
                break

            print("\n" + "=" * 100)
            print(f"📂 当前所在目录：【{dir_title}】 | 共 {len(all_files)} 个 lesson.json：")
            print("=" * 100)
            for idx, p in enumerate(all_files, start=1):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    drama = d.get("drama") or {}
                    dzh = drama.get("title_zh", "")
                    ep = int(drama.get("episode") or 1)
                    tt = (d.get("topic_title") or {}).get("zh", "")
                    dlg_n = len(d.get("dialogue") or [])
                    voc_n = len(d.get("vocabulary") or [])
                    ap = d.get("_approval") or {}
                    q_tag = ""
                    if is_staging:
                        q_tag = " | ✅达标" if ap.get("quality_ok", True) else " | ⚠️待关注"
                    print(
                        f"  [{idx:2d}] {d.get('id', p.parent.name)} | 《{dzh}》EP{ep:02d} | {tt} "
                        f"(台词{dlg_n}句/词{voc_n}个{q_tag})"
                    )
                except Exception:
                    print(f"  [{idx:2d}] {p}")
            print("=" * 100)

            print("快捷指令说明：")
            print("  • 输入单个序号（如 1）         ：查看该课完整详情，并进入修改 / 批准 / 删除菜单")
            print("  • 输入多个序号（如 1,3 或 1-5） ：批量对比，执行批量修改 / 批量批准 / 批量删除")
            if is_staging:
                print(f"  • 直接批量批准（如 a 1,3 或 a all）：二次确认后批准发布到 {OUT_ROOT}/")
                print(f"  • 直接批量删除（如 d 2 或 d 1-4）  ：二次确认后从 {STAGING_ROOT}/ 删除")
            else:
                print(f"  • 直接批量删除（如 d 2 或 d 1-4）  ：二次确认后从 {OUT_ROOT}/ 删除")
            print("  • 切换目录（sw） / 退出程序（q）")

            raw_pick = input(f"\n[{dir_title}] 请输入操作指令或课程序号: ").strip()
            if not raw_pick or raw_pick.lower() in ("q", "quit", "exit"):
                print("👋 已退出课程审核与管理工具。")
                return
            if raw_pick.lower() in ("sw", "switch", "back", "b"):
                break

            low = raw_pick.lower()

            if low.startswith("a ") or low.startswith("approve "):
                if not is_staging:
                    print(f"⚠️  当前处于【{dir_title}】，已发布课程不支持批准操作，仅支持查看、修改或删除。")
                    continue
                arg = raw_pick.split(None, 1)[1].strip()
                idxs = _parse_indices(arg, len(all_files))
                if not idxs:
                    print("⚠️  请指定有效的课程序号，例如: a 1,3 或 a all")
                    continue
                approve_lesson_files([all_files[i - 1] for i in idxs], auto_yes=False)
                continue

            if low.startswith("d ") or low.startswith("del ") or low.startswith("delete "):
                arg = raw_pick.split(None, 1)[1].strip()
                idxs = _parse_indices(arg, len(all_files))
                if not idxs:
                    print("⚠️  请指定要删除的课程序号，例如: d 2 或 d 1-4")
                    continue
                delete_lesson_files([all_files[i - 1] for i in idxs], auto_yes=False)
                continue

            idxs = _parse_indices(raw_pick, len(all_files))
            if not idxs:
                print("⚠️  未识别有效序号或指令，请输入如 1、1,3、1-5、d 2" + ("、a 1-3" if is_staging else "") + "、sw 或 q。")
                continue

            target_files = [all_files[i - 1] for i in idxs]

            if len(target_files) == 1:
                interactive_single_lesson_editor(target_files[0])
                continue

            print(f"\n📋 已在【{dir_title}】中选中 {len(target_files)} 节课程，当前状态如下：")
            for i, lf in enumerate(target_files, start=1):
                try:
                    d = json.loads(lf.read_text(encoding="utf-8"))
                    dr = d.get("drama") or {}
                    tt = (d.get("topic_title") or {}).get("zh", "")
                    vocs = [v.get("word") or v.get("zh", "") for v in (d.get("vocabulary") or [])]
                    print(
                        f"  ({i:2d}) {d.get('id', lf.parent.name)} | 当前剧名:《{dr.get('title_zh', '')}》 "
                        f"| EP{int(dr.get('episode') or 1):02d} | 话题:{tt} | 词汇:{', '.join(vocs)}"
                    )
                except Exception:
                    print(f"  ({i:2d}) {lf}")

            if is_staging:
                batch_act = input(
                    "\n请选择批量操作：[m] 批量修改字段  [a] 批量批准发布  [d] 批量删除  [v] 逐节查看全文  [回车取消]: "
                ).strip().lower()
            else:
                batch_act = input(
                    "\n请选择批量操作：[m] 批量修改字段  [d] 批量删除  [v] 逐节查看全文  [回车取消]: "
                ).strip().lower()

            if not batch_act or batch_act in ("c", "cancel", "n", "no"):
                continue

            if batch_act == "v":
                for lf in target_files:
                    try:
                        display_lesson_full_detail(lf, json.loads(lf.read_text(encoding="utf-8")))
                    except Exception:
                        pass
                input("按回车返回...")
                continue

            if batch_act == "a":
                if not is_staging:
                    print(f"⚠️  当前处于【{dir_title}】，不可执行批准操作。")
                    continue
                approve_lesson_files(target_files, auto_yes=False)
                continue

            if batch_act == "d":
                delete_lesson_files(target_files, auto_yes=False)
                continue

            if batch_act in ("m", "y", "yes"):
                new_zh = prompt_text("批量修改中文剧名 drama.title_zh（直接回车跳过）", "")
                new_en = prompt_text("批量修改英文剧名 drama.title.en（直接回车跳过）", "")
                new_ep_s = prompt_text("批量修改集数 drama.episode（直接回车跳过）", "")
                new_ep = int(new_ep_s) if new_ep_s.isdigit() and int(new_ep_s) > 0 else None
                add_w = prompt_text("批量新增或覆盖核心词 word（直接回车跳过）", "")
                add_en = prompt_text("该词英文释义 en", "") if add_w.strip() else ""
                add_sv = prompt_text("该词瑞文释义 sv", add_en) if add_w.strip() else ""
                rm_w = prompt_text("批量删除的核心词 word（直接回车跳过）", "")

                modify_lessons(
                    target_files,
                    new_drama_zh=new_zh or None,
                    new_drama_en=new_en or None,
                    new_episode=new_ep,
                    add_vocab_word=add_w or None,
                    add_vocab_en=add_en or None,
                    add_vocab_sv=add_sv or None,
                    remove_vocab_word=rm_w or None,
                )


def main():
    if len(sys.argv) == 1:
        interactive_review()
        return

    parser = argparse.ArgumentParser(
        description="完全独立的课程审核与管理脚本：查看、修改、二次确认批准发布与二次确认删除"
    )
    parser.add_argument("--staging", action="store_true", help="作用于 drama_staging/ 而非 drama_fetched/")
    parser.add_argument("--show", action="store_true", help="仅展示匹配课程的完整详细内容，不执行修改")
    parser.add_argument("--approve", action="store_true", help="批准匹配的暂存课程发布到 drama_fetched/（需二次确认，除非加 --yes）")
    parser.add_argument("--delete", action="store_true", help="删除匹配的课程（需二次确认，除非加 --yes）")
    parser.add_argument("--yes", action="store_true", help="配合 --approve 或 --delete 跳过二次确认提示")
    parser.add_argument("--lesson-id", default="", help="指定单个 lesson_id")
    parser.add_argument("--level", default="", help="按级别过滤（如 level1）")
    parser.add_argument("--drama-zh", default="", help="按中文剧名子串过滤")
    parser.add_argument("--video-id", default="", help="按 YouTube video_id 过滤")
    parser.add_argument("--drama-zh-new", default="", help="修改后的中文剧名 drama.title_zh")
    parser.add_argument("--drama-en-new", default="", help="修改后的英文剧名 drama.title.en")
    parser.add_argument("--episode-new", type=int, default=0, help="修改后的集数 drama.episode")
    parser.add_argument("--title-en-new", default="", help="修改后的课程英文标题 title.en")
    parser.add_argument("--context-en-new", default="", help="修改后的场景英文描述 context.en")
    parser.add_argument("--culture-zh-new", default="", help="修改后的文化贴士中文 culture_tip.zh")
    parser.add_argument("--culture-en-new", default="", help="修改后的文化贴士英文 culture_tip.en")
    parser.add_argument("--line-index", type=int, default=-1, help="要修改的台词行号（0起）")
    parser.add_argument("--line-zh", default="", help="修改该行台词中文 zh")
    parser.add_argument("--line-en", default="", help="修改该行台词英文 en")
    parser.add_argument("--line-sv", default="", help="修改该行台词瑞文 sv")
    parser.add_argument("--add-vocab", default="", help="新增或更新核心词 word")
    parser.add_argument("--vocab-en", default="", help="新增/更新核心词英文释义")
    parser.add_argument("--vocab-sv", default="", help="新增/更新核心词瑞文释义")
    parser.add_argument("--remove-vocab", default="", help="删除指定核心词 word")
    parser.add_argument("--patch-json", default="", help="传入 JSON 补丁文件覆盖指定字段")
    args = parser.parse_args()

    root_dir = STAGING_ROOT if args.staging else OUT_ROOT
    files = find_lesson_files(
        root_dir,
        lesson_id=args.lesson_id,
        level=args.level,
        drama_zh=args.drama_zh,
        video_id=args.video_id,
    )
    if not files:
        print(f"⚠️  在 {root_dir} 中未匹配到任何 lesson.json。")
        return

    if args.show:
        for lf in files:
            try:
                display_lesson_full_detail(lf, json.loads(lf.read_text(encoding="utf-8")))
            except Exception as e:
                print(f"⚠️  读取失败 {lf}: {e}")
        return

    if args.approve:
        if not args.staging:
            print("⚠️  --approve 仅适用于暂存待审目录，请加上 --staging 参数。")
            return
        approve_lesson_files(files, auto_yes=args.yes)
        return

    if args.delete:
        delete_lesson_files(files, auto_yes=args.yes)
        return

    modify_lessons(
        files,
        new_drama_zh=args.drama_zh_new or None,
        new_drama_en=args.drama_en_new or None,
        new_episode=args.episode_new if args.episode_new > 0 else None,
        new_title_en=args.title_en_new or None,
        new_context_en=args.context_en_new or None,
        new_culture_zh=args.culture_zh_new or None,
        new_culture_en=args.culture_en_new or None,
        line_index=args.line_index if args.line_index >= 0 else None,
        line_zh=args.line_zh if args.line_zh != "" else None,
        line_en=args.line_en if args.line_en != "" else None,
        line_sv=args.line_sv if args.line_sv != "" else None,
        add_vocab_word=args.add_vocab or None,
        add_vocab_en=args.vocab_en or None,
        add_vocab_sv=args.vocab_sv or None,
        remove_vocab_word=args.remove_vocab or None,
        json_patch_path=args.patch_json or None,
    )


if __name__ == "__main__":
    main()
