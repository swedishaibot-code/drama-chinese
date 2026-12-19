#!/usr/bin/env python3
"""
Streamlit 后台管理系统入口 (`admin_app.py`)
===========================================
集成：
1. 密钥与 GitHub 持久化同步（每次保存/审核/删除/发布/撤回/迁移大类小类自动提交变更回 GitHub 仓库）
2. 自动构建静态站点与未同步 HTML 差异检测（追踪 `drama_fetched/` 与 `site_sync_state.json` 的快照差异，提示有多少节课程新增/修改/撤回尚未构建进 HTML）
3. 批准发布持久横幅与一键撤回（跨 `st.rerun()` 保留最近一次发布结果，支持原地一键撤回放回待审暂存区）
4. 剧集索引与课程生成（调用 `lesson_generator` 搜索/添加 YouTube 剧集并按级别/话题切片生成草稿）
5. 课程审核、精细编辑（含修改所属大类 Level 与小类 Topic 并自动迁移目录）、待审区安全删除（确认框自动消失）与发布
6. 词库与缓存检查（查看 `drama_cache/` 状态与在线词条管理）
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import streamlit as st

# 将 st.secrets 自动注入 os.environ（适配 Streamlit Community Cloud）
try:
    for _k, _v in st.secrets.items():
        if isinstance(_v, (str, int, float)) and _k not in os.environ:
            os.environ[_k] = str(_v)
except Exception:
    pass

import lesson_generator as lg
import lesson_reviewer as lr

st.set_page_config(
    page_title="C-Drama 中文微课后台管理系统",
    page_icon="🎬",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    /* 绿色按钮：批准发布此课 & 保存修改 */
    .st-key-btn_green_approve button,
    div[data-testid="stFormSubmitButton"] button {
        background-color: #16a34a !important;
        border-color: #16a34a !important;
        color: #ffffff !important;
    }
    .st-key-btn_green_approve button:hover,
    div[data-testid="stFormSubmitButton"] button:hover {
        background-color: #15803d !important;
        border-color: #15803d !important;
        color: #ffffff !important;
    }

    /* 红色按钮：删除此课程 & 确认永久删除 */
    .st-key-btn_red_delete button,
    .st-key-btn_red_confirm_delete button {
        background-color: #dc2626 !important;
        border-color: #dc2626 !important;
        color: #ffffff !important;
    }
    .st-key-btn_red_delete button:hover,
    .st-key-btn_red_confirm_delete button:hover {
        background-color: #b91c1c !important;
        border-color: #b91c1c !important;
        color: #ffffff !important;
    }
    /* 让单节课程选择器标签更醒目 */
    div[class*="st-key-lesson_picker_"] label p {
        font-size: 1.08rem !important;
        font-weight: 800 !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

SITE_SYNC_STATE_PATH = Path("drama_cache") / "site_sync_state.json"
APP_VERSION = "v21"
APP_RELEASE_TIME = "2026-12-19 10:46 CET"


def _get_app_release_info() -> tuple[str, str]:
    """返回后台版本号与发布时间（优先读取环境变量/文件时间戳，回退内置常量）。"""
    ver = os.environ.get("ADMIN_APP_VERSION", "").strip() or APP_VERSION
    rel_env = os.environ.get("ADMIN_APP_RELEASE_TIME", "").strip()
    if rel_env:
        return ver, rel_env
    try:
        mtime = Path(__file__).stat().st_mtime
        from datetime import datetime, timezone, timedelta
        dt_cet = datetime.fromtimestamp(mtime, tz=timezone(timedelta(hours=1)))
        return ver, f"{dt_cet.strftime('%Y-%m-%d %H:%M')} CET"
    except Exception:
        return ver, APP_RELEASE_TIME


# ==============================================================================
# 1. GitHub 仓库持久化同步与静态站点构建/差异检测工具
# ==============================================================================
def _github_config() -> tuple[str, str, str]:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPO", "").strip()  # 格式: "owner/repo"
    branch = os.environ.get("GITHUB_BRANCH", "main").strip() or "main"
    return token, repo, branch


def github_sync_enabled() -> bool:
    token, repo, _ = _github_config()
    return bool(token and repo and "/" in repo)


def _github_api_request(
    method: str,
    api_path: str,
    payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    token, repo, _ = _github_config()
    url = f"https://api.github.com/repos/{repo}/{api_path.lstrip('/')}"
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data_bytes,
        method=method.upper(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "drama-chinese-admin",
        },
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def github_upsert_file(repo_rel_path: str, local_path: Path, commit_msg: str) -> tuple[bool, str]:
    """将本地文件新增或更新到 GitHub 仓库指定路径。"""
    if not github_sync_enabled():
        return False, "未配置 GITHUB_TOKEN / GITHUB_REPO，仅保存在当前容器本地"
    if not local_path.exists():
        return False, f"本地文件不存在: {local_path}"

    _, _, branch = _github_config()
    rel = repo_rel_path.replace("\\", "/").lstrip("/")
    encoded_path = "/".join(urllib.parse.quote(p) for p in rel.split("/"))

    sha = None
    try:
        existing = _github_api_request(
            "GET",
            f"contents/{encoded_path}?ref={urllib.parse.quote(branch)}",
        )
        if isinstance(existing, dict):
            sha = existing.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"查询 GitHub 文件失败 ({e.code}): {e.reason}"
    except Exception as e:
        return False, f"查询 GitHub 文件异常: {e}"

    content_b64 = base64.b64encode(local_path.read_bytes()).decode("ascii")
    body: dict[str, Any] = {
        "message": commit_msg,
        "content": content_b64,
        "branch": branch,
    }
    if sha:
        body["sha"] = sha

    try:
        _github_api_request("PUT", f"contents/{encoded_path}", payload=body)
        return True, f"已同步到 GitHub: {rel}"
    except Exception as e:
        return False, f"写入 GitHub 失败 ({rel}): {e}"


def github_delete_file(repo_rel_path: str, commit_msg: str) -> tuple[bool, str]:
    """从 GitHub 仓库删除指定路径的文件（若不存在则跳过）。"""
    if not github_sync_enabled():
        return False, "未配置 GitHub 同步"

    _, _, branch = _github_config()
    rel = repo_rel_path.replace("\\", "/").lstrip("/")
    encoded_path = "/".join(urllib.parse.quote(p) for p in rel.split("/"))

    try:
        existing = _github_api_request(
            "GET",
            f"contents/{encoded_path}?ref={urllib.parse.quote(branch)}",
        )
        sha = existing.get("sha") if isinstance(existing, dict) else None
        if not sha:
            return True, f"GitHub 远端无此文件，跳过: {rel}"
        _github_api_request(
            "DELETE",
            f"contents/{encoded_path}",
            payload={"message": commit_msg, "sha": sha, "branch": branch},
        )
        return True, f"已从 GitHub 删除: {rel}"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return True, f"GitHub 远端无此文件: {rel}"
        return False, f"删除 GitHub 文件失败 ({e.code}): {e.reason}"
    except Exception as e:
        return False, f"删除 GitHub 文件异常: {e}"


def _normalize_repo_rel_path(p: Path) -> str:
    """将本地 Path（绝对或相对）规范化为相对仓库根目录的 POSIX 路径。"""
    s = p.as_posix().lstrip("./")
    cwd_posix = Path.cwd().resolve().as_posix().rstrip("/")
    p_posix = p.resolve().as_posix() if p.is_absolute() else (Path.cwd() / p).resolve().as_posix()
    if p_posix.startswith(cwd_posix + "/"):
        return p_posix[len(cwd_posix) + 1:]
    return s


def sync_paths_to_github(paths: list[Path], action_label: str) -> list[str]:
    """批量同步存在的文件并清理已删除文件（优先同步 index.html/json/css/js，避免大音频阻塞）。"""
    if not github_sync_enabled():
        return ["⚠️ 未配置 GITHUB_TOKEN 或 GITHUB_REPO，仅写入当前容器临时目录，不会推送到 GitHub。"]
    logs: list[str] = []
    seen: set[str] = set()

    ordered_paths: list[Path] = []
    audio_paths: list[Path] = []
    for raw_p in paths:
        p = Path(raw_p)
        if p.suffix.lower() in {".mp3", ".wav", ".ogg", ".m4a"}:
            audio_paths.append(p)
        else:
            ordered_paths.append(p)
    ordered_paths.extend(audio_paths)

    ok_cnt = 0
    fail_cnt = 0
    failed_items: list[str] = []

    for raw_p in ordered_paths:
        p = Path(raw_p)
        rel = _normalize_repo_rel_path(p)
        if not rel or rel in seen:
            continue
        seen.add(rel)
        local_candidate = p if p.exists() else Path(rel)
        if local_candidate.exists() and local_candidate.is_file():
            # 跳过超过 25MB 的单文件，防止 GitHub Contents API 拒绝
            if local_candidate.stat().st_size > 25 * 1024 * 1024:
                fail_cnt += 1
                failed_items.append(f"{rel} (>25MB)")
                logs.append(f"⚠️ 跳过超大文件 (>25MB): {rel}")
                continue
            ok, msg = github_upsert_file(rel, local_candidate, f"chore(admin): {action_label} - {rel}")
        else:
            ok, msg = github_delete_file(rel, f"chore(admin): delete {rel}")
        if ok:
            ok_cnt += 1
        else:
            fail_cnt += 1
            failed_items.append(rel)
        logs.append(("✅ " if ok else "⚠️ ") + msg)

    summary = f"📊 GitHub 同步汇总：成功 {ok_cnt} 个，失败/跳过 {fail_cnt} 个"
    if failed_items:
        summary += f"（{', '.join(failed_items[:5])}）"
    logs.insert(0, summary)
    return logs


def _count_drama_subtitles(drama_rec: Any) -> int:
    """兼容多种常见字幕字段名与嵌套结构，准确统计已索引剧集的字幕条数。"""
    if not isinstance(drama_rec, dict):
        return 0

    direct_keys = (
        "zh_segments",
        "segments",
        "subtitles",
        "zh_subtitles",
        "zh_subs",
        "transcript",
        "captions",
        "lines",
        "dialogue",
    )
    for k in direct_keys:
        val = drama_rec.get(k)
        if isinstance(val, list) and len(val) > 0:
            return len(val)
        if isinstance(val, dict):
            # 兼容 {"zh": [...], "zh-Hans": [...]} 这类语言映射
            for lang_k in ("zh", "zh-Hans", "zh-Hant", "cn", "chs", "cht"):
                lv = val.get(lang_k)
                if isinstance(lv, list) and len(lv) > 0:
                    return len(lv)
            for lv in val.values():
                if isinstance(lv, list) and len(lv) > 0:
                    return len(lv)

    # 兼容嵌套在 episodes / items / data 下的第一集字幕列表
    for nested_k in ("episodes", "items", "data"):
        nv = drama_rec.get(nested_k)
        if isinstance(nv, list) and nv and isinstance(nv[0], dict):
            cnt = _count_drama_subtitles(nv[0])
            if cnt > 0:
                return cnt
        elif isinstance(nv, dict):
            for ev in nv.values():
                if isinstance(ev, dict):
                    cnt = _count_drama_subtitles(ev)
                    if cnt > 0:
                        return cnt

    # 若顶层有显式数量字段也可兜底读取
    for cnt_k in ("subtitle_count", "zh_segment_count", "segments_count"):
        cv = drama_rec.get(cnt_k)
        if isinstance(cv, int) and cv > 0:
            return cv

    return 0


def _index_related_cache_paths() -> list[Path]:
    """仅返回与剧集索引直接相关的核心缓存文件路径（绝不扫全目录，避免触发大量无关 commit）。"""
    cache_root = Path(getattr(lg, "CACHE_ROOT", "drama_cache"))
    paths: list[Path] = []
    for attr_name, fallback_name in (
        ("DRAMA_INDEX_PATH", "drama_index.json"),
        ("DRAMA_CATALOG_INDEX_PATH", "drama_catalog_index.json"),
        ("DRAMA_BLACKLIST_PATH", "drama_blacklist.json"),
        ("BAD_VIDEOS_PATH", "bad_videos.json"),
    ):
        val = getattr(lg, attr_name, None)
        p = Path(val) if val else (cache_root / fallback_name)
        if p not in paths:
            paths.append(p)
    return paths


def _snapshot_files_sha256(paths: list[Path]) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in paths:
        if p.exists() and p.is_file():
            try:
                snap[p.as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
            except Exception:
                pass
    return snap


def sync_changed_index_caches(before_hashes: dict[str, str], action_label: str) -> list[str]:
    """仅将内容确实发生新增或修改的索引/黑名单文件同步到 GitHub，防止冗余 commit 导致 Streamlit Cloud 反复重启。"""
    changed: list[Path] = []
    for p in _index_related_cache_paths():
        if p.exists() and p.is_file():
            try:
                cur_h = hashlib.sha256(p.read_bytes()).hexdigest()
            except Exception:
                continue
            if before_hashes.get(p.as_posix()) != cur_h:
                changed.append(p)
    if not changed:
        return []
    return sync_paths_to_github(changed, action_label)


def _compute_fetched_snapshot() -> dict[str, dict[str, str]]:
    """扫描 drama_fetched/ 下所有已发布课程的哈希与简要标题，用于对比是否已构建进 HTML。"""
    snapshot: dict[str, dict[str, str]] = {}
    if not lr.OUT_ROOT.exists():
        return snapshot
    for lf in sorted(lr.OUT_ROOT.glob("*/*/lesson.json")):
        try:
            raw_bytes = lf.read_bytes()
            digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
            data = json.loads(raw_bytes.decode("utf-8"))
            lid = str(data.get("id") or lf.parent.name)
            dr = data.get("drama") or {}
            title_zh = str(dr.get("title_zh") or "")
            ep = int(dr.get("episode") or 1)
            snapshot[lid] = {
                "hash": digest,
                "label": f"{lid}《{title_zh}》EP{ep:02d}" if title_zh else lid,
                "path": lf.as_posix(),
            }
        except Exception:
            continue
    return snapshot


def record_site_sync_snapshot() -> None:
    """在静态页面构建并同步完成后，保存当前 drama_fetched/ 快照至 drama_cache/site_sync_state.json。"""
    snap = _compute_fetched_snapshot()
    payload = {
        "last_built_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "count": len(snap),
        "lessons": snap,
    }
    SITE_SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SITE_SYNC_STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def get_html_sync_status() -> dict[str, Any]:
    """
    对比当前 drama_fetched/ 与上次构建 HTML 时的快照，返回待同步差异统计：
    - has_baseline: 是否存在快照基准（以及是否存在 index.html 产物）
    - added: 已发布但尚未构建进 HTML 的新增课程列表
    - modified: 已发布且内容被编辑过、尚未重新构建进 HTML 的课程列表
    - removed: 已从正式库撤回/删除、但旧 HTML 尚未重新构建移除的课程列表
    - total_pending: 待同步变更总数
    - fetched_total: 当前正式库总课数
    - last_built_at: 上次构建时间戳
    """
    cur_snap = _compute_fetched_snapshot()
    site_outputs = _detect_site_output_paths()
    has_html = bool(site_outputs)

    if not SITE_SYNC_STATE_PATH.exists():
        # 尚无快照文件时，若存在正式库课程则提示需要构建同步
        pending_added = [v["label"] for v in cur_snap.values()]
        return {
            "has_baseline": False,
            "has_html": has_html,
            "added": pending_added,
            "modified": [],
            "removed": [],
            "total_pending": len(pending_added) if cur_snap else (0 if has_html else 1),
            "fetched_total": len(cur_snap),
            "last_built_at": "尚未记录",
        }

    try:
        state = json.loads(SITE_SYNC_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        state = {}

    prev_lessons: dict[str, dict[str, str]] = state.get("lessons") or {}
    last_built_at = str(state.get("last_built_at") or "未知")

    added: list[str] = []
    modified: list[str] = []
    removed: list[str] = []

    for lid, info in cur_snap.items():
        if lid not in prev_lessons:
            added.append(info["label"])
        elif prev_lessons[lid].get("hash") != info.get("hash"):
            modified.append(info["label"])

    for lid, prev_info in prev_lessons.items():
        if lid not in cur_snap:
            removed.append(prev_info.get("label") or lid)

    total_pending = len(added) + len(modified) + len(removed)
    return {
        "has_baseline": True,
        "has_html": has_html,
        "added": added,
        "modified": modified,
        "removed": removed,
        "total_pending": total_pending,
        "fetched_total": len(cur_snap),
        "last_built_at": last_built_at,
    }


def _detect_site_output_paths() -> list[Path]:
    """
    自动探测 build_page.py 生成的静态站点产物（优先匹配 site_dist / dist，兼容根目录 index.html）。
    仅同步网页与静态资源文件，跳过体积较大的音频缓存（若需同步音频可自行扩展后缀）。
    """
    allowed_exts = {".html", ".css", ".js", ".json", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".ico", ".txt", ".xml", ".mp3", ".wav", ".ogg", ".m4a"}
    for candidate_dir in (Path("site_dist"), Path("dist")):
        if candidate_dir.exists() and candidate_dir.is_dir():
            files = [
                f for f in sorted(candidate_dir.rglob("*"))
                if f.is_file() and f.suffix.lower() in allowed_exts
            ]
            if files:
                return files

    root_files: list[Path] = []
    for name in ("index.html", "lessons.json", "manifest.json"):
        p = Path(name)
        if p.exists() and p.is_file():
            root_files.append(p)
    # 兼容根目录下的 audio/ 静态音频目录
    audio_dir = Path("audio")
    if audio_dir.exists() and audio_dir.is_dir():
        for af in sorted(audio_dir.rglob("*")):
            if af.is_file() and af.suffix.lower() in {".mp3", ".wav", ".ogg", ".m4a"}:
                root_files.append(af)
    return root_files


def _ensure_audio_cache_for_fetched_lessons() -> list[str]:
    """
    在运行 build_page.py 前自动确保 audio_cache/ 存在，并为缺失的课程音频做一次轻量合成兜底
    （优先复用已有缓存；若 edge-tts/gTTS 均不可用则不阻塞构建）。
    """
    logs: list[str] = []
    audio_cache_root = Path("audio_cache")
    audio_cache_root.mkdir(parents=True, exist_ok=True)

    fetched_root = getattr(lr, "OUT_ROOT", Path("drama_fetched"))
    if not fetched_root.exists():
        return logs

    lesson_files = sorted(fetched_root.glob("*/*/lesson.json"))
    if not lesson_files:
        return logs

    missing_items: list[tuple[str, str, list[dict], Path, Path]] = []
    for lf in lesson_files:
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
        except Exception:
            continue
        lid = str(data.get("id") or lf.parent.name)
        lvl = str(data.get("level") or lf.parent.parent.name)
        dialogue = data.get("dialogue") or []
        if not lid or not lvl or not dialogue:
            continue
        c_norm = audio_cache_root / lvl / lid / "normal.mp3"
        c_slow = audio_cache_root / lvl / lid / "slow.mp3"
        if not (c_norm.exists() and c_norm.stat().st_size > 0) or not (c_slow.exists() and c_slow.stat().st_size > 0):
            missing_items.append((lid, lvl, dialogue, c_norm, c_slow))

    if not missing_items:
        return logs

    edge_ok = False
    try:
        import edge_tts  # type: ignore
        import asyncio

        async def _synth_all() -> tuple[int, int]:
            ok_cnt = 0
            fail_cnt = 0
            voice_map = {"male": "zh-CN-YunxiNeural", "female": "zh-CN-XiaoxiaoNeural"}
            for lid, lvl, dialogue, c_norm, c_slow in missing_items:
                for out_p, rate in ((c_norm, "+0%"), (c_slow, "-20%")):
                    if out_p.exists() and out_p.stat().st_size > 0:
                        continue
                    try:
                        chunks = bytearray()
                        for line in dialogue:
                            zh = str((line or {}).get("zh") or "").strip()
                            if not zh:
                                continue
                            voice = voice_map.get((line or {}).get("gender"), "zh-CN-XiaoxiaoNeural")
                            comm = edge_tts.Communicate(text=zh, voice=voice, rate=rate)
                            async for chunk in comm.stream():
                                if chunk.get("type") == "audio":
                                    chunks.extend(chunk["data"])
                        if chunks:
                            out_p.parent.mkdir(parents=True, exist_ok=True)
                            out_p.write_bytes(bytes(chunks))
                            ok_cnt += 1
                        else:
                            fail_cnt += 1
                    except Exception:
                        fail_cnt += 1
                        break
            return ok_cnt, fail_cnt

        ok_cnt, fail_cnt = asyncio.run(_synth_all())
        edge_ok = ok_cnt > 0
        if ok_cnt:
            logs.append(f"🔊 已自动补齐 {ok_cnt} 个音频缓存文件至 audio_cache/")
        if fail_cnt:
            logs.append(f"⚠️ {fail_cnt} 个音频未能在线合成（将由 build_page.py 回退或跳过）")
    except Exception:
        logs.append("⚠️ 当前环境未安装 edge-tts，已跳过预合成，交由 build_page.py 处理")

    if not edge_ok:
        try:
            from gtts import gTTS  # type: ignore
            g_cnt = 0
            for lid, lvl, dialogue, c_norm, c_slow in missing_items:
                lines = [str((ln or {}).get("zh") or "").strip() for ln in dialogue if str((ln or {}).get("zh") or "").strip()]
                if not lines:
                    continue
                txt = "。".join(lines)
                for out_p, slow_flag in ((c_norm, False), (c_slow, True)):
                    if out_p.exists() and out_p.stat().st_size > 0:
                        continue
                    try:
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        gTTS(text=txt, lang="zh-CN", slow=slow_flag).save(str(out_p))
                        if out_p.exists() and out_p.stat().st_size > 0:
                            g_cnt += 1
                    except Exception:
                        pass
            if g_cnt:
                logs.append(f"🔊 已通过 gTTS 补齐 {g_cnt} 个音频缓存文件至 audio_cache/")
        except Exception:
            pass

    return logs


def build_and_sync_site(action_label: str = "build static site") -> list[str]:
    """运行 build_page.py 生成 index.html 等静态页面，记录同步快照，并将产物同步至 GitHub 供 Cloudflare Pages 部署。"""
    build_script = Path("build_page.py")
    if not build_script.exists():
        return ["⚠️ 未找到 build_page.py，跳过静态网页构建。"]

    logs: list[str] = _ensure_audio_cache_for_fetched_lessons()
    try:
        proc = subprocess.run(
            [sys.executable, str(build_script)],
            capture_output=True,
            text=True,
            timeout=180,
            check=True,
        )
        logs.append("✅ 已执行 build_page.py 重新生成静态网页")
            # index.html 语法自检：防止未转义换行/正则字面量导致线上白屏
            for _cand in (Path("site_dist/index.html"), Path("dist/index.html"), Path("index.html")):
                if _cand.exists():
                    _raw = _cand.read_text(encoding="utf-8", errors="ignore")
                    _bad_lines = [
                        i + 1 for i, ln in enumerate(_raw.splitlines())
                        if "match(/[^" in ln and "]/g)" not in ln
                    ]
                    if _bad_lines:
                        logs.append(f"⚠️ 检测到 {_cand} 存在跨行正则字面量 (行号: {_bad_lines[:5]})，请检查 build_page.py")
                    break
        stdout_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if stdout_lines:
            logs.append(f"📄 构建日志: {stdout_lines[-1]}")
    except subprocess.TimeoutExpired:
        logs.append("⚠️ build_page.py 执行超时（超过 180 秒），请检查是否正在生成大量音频。")
        return logs
    except subprocess.CalledProcessError as e:
        err_tail = (e.stderr or e.stdout or str(e)).strip().splitlines()
        msg = err_tail[-1] if err_tail else str(e)
        logs.append(f"⚠️ build_page.py 执行失败: {msg}")
        return logs
    except Exception as e:
        logs.append(f"⚠️ 调用 build_page.py 异常: {e}")
        return logs

    site_files = _detect_site_output_paths()
    if not site_files:
        logs.append("⚠️ build_page.py 已运行，但未在 site_dist/、dist/ 或根目录检测到 index.html。")
        return logs

    sync_list = list(site_files)
    logs.append(f"📦 检测到 {len(site_files)} 个静态页面产物，正在同步到 GitHub...")
    sync_logs = sync_paths_to_github(sync_list, action_label)
    logs.extend(sync_logs)

    has_failures = any(ln.startswith("⚠️") for ln in sync_logs)
    if not has_failures:
        record_site_sync_snapshot()
        if SITE_SYNC_STATE_PATH.exists():
            ok_s, msg_s = github_upsert_file(
                _normalize_repo_rel_path(SITE_SYNC_STATE_PATH),
                SITE_SYNC_STATE_PATH,
                f"chore(admin): {action_label} - record sync state",
            )
            logs.append(("✅ " if ok_s else "⚠️ ") + msg_s)
    else:
        logs.append("⚠️ 部分静态产物同步失败，暂不更新同步快照，请重试或检查 GitHub API 限制。")
    return logs


# ==============================================================================
# 2. 大类 (Level) 与小类 (Topic) 目录迁移、撤回发布及 Manifest 刷新辅助函数
# ==============================================================================
def _resolve_target_lesson_id(
    target_root: Path,
    new_level: str,
    new_topic_no: int,
    old_level: str,
    old_lesson_id: str,
    old_topic_no: int,
) -> str:
    """
    计算变更大类/小类后的目标 Lesson ID：
    - 若目标大类和小类未变，保留原 Lesson ID；
    - 若目标大类或小类已改变，优先使用 `{new_level}-t{new_topic_no:02d}`；
    - 若该基础 ID 在暂存区或正式库已存在（例如同话题已有 01、02 课），自动顺延 `-02`、`-03`...
    """
    if new_level == old_level and int(new_topic_no) == int(old_topic_no):
        return old_lesson_id

    base_id = f"{new_level}-t{int(new_topic_no):02d}"
    existing_ids: set[str] = set()
    for root_dir in (lr.STAGING_ROOT, lr.OUT_ROOT):
        lvl_dir = root_dir / new_level
        if lvl_dir.exists() and lvl_dir.is_dir():
            for d in lvl_dir.iterdir():
                if d.is_dir():
                    existing_ids.add(d.name)
    for src_dir in (lr.SRC_ROOT / "_staging" / new_level, lr.SRC_ROOT / new_level):
        if src_dir.exists() and src_dir.is_dir():
            for f in src_dir.glob("*.json"):
                existing_ids.add(f.stem)

    if base_id not in existing_ids:
        return base_id

    suffix_num = 2
    while True:
        cand = f"{base_id}-{suffix_num:02d}"
        if cand not in existing_ids:
            return cand
        suffix_num += 1


def _rebuild_manifests_safely() -> None:
    """调用 lesson_reviewer 刷新 staging 和 fetched 的 manifest.json（兼容不同版本函数名）。"""
    for fn_name in ("rebuild_all_manifests", "refresh_manifests", "rebuild_manifests", "sync_manifests"):
        fn = getattr(lr, fn_name, None)
        if callable(fn):
            try:
                fn()
                return
            except Exception:
                pass

    # 回退手动重建 manifest.json
    for root_dir, manifest_path in (
        (lr.STAGING_ROOT, lr.STAGING_MANIFEST_PATH),
        (lr.OUT_ROOT, lr.OUT_ROOT / "manifest.json"),
    ):
        if not root_dir.exists():
            continue
        lessons_meta: list[dict[str, Any]] = []
        for lf in sorted(root_dir.glob("*/*/lesson.json")):
            try:
                ld = json.loads(lf.read_text(encoding="utf-8"))
                lessons_meta.append({
                    "id": ld.get("id", lf.parent.name),
                    "level": ld.get("level", lf.parent.parent.name),
                    "topic_no": ld.get("topic_no", 0),
                    "topic_title": ld.get("topic_title", {}),
                    "drama": ld.get("drama", {}),
                    "path": lf.relative_to(root_dir).as_posix(),
                })
            except Exception:
                continue
        manifest_obj = {"count": len(lessons_meta), "lessons": lessons_meta}
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest_obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _collect_lesson_dir_files(lesson_json_path: Path) -> list[Path]:
    """收集课程目录下的 lesson.json 以及所有附属文件（如 .mp3/.wav/.ogg/.m4a 音频片段等）。"""
    lesson_dir = lesson_json_path.parent
    if not lesson_dir.exists() or not lesson_dir.is_dir():
        return [lesson_json_path]
    return [f for f in sorted(lesson_dir.rglob("*")) if f.is_file()]


def unpublish_lesson_files(fetched_paths: list[Path]) -> tuple[int, list[Path]]:
    """
    将已发布正式库 (drama_fetched/) 中的课程撤回放回待审暂存区 (drama_staging/)：
    - 移动课程目录（包含 lesson.json 及附属资源）至 drama_staging/<level>/<lesson_id>/
    - 同步将 _src/<level>/<lesson_id>.json 移回 _src/_staging/<level>/<lesson_id>.json
    - 刷新 manifest.json 并返回 (成功撤回数量, 需同步到 GitHub 的变更路径列表)
    """
    moved_count = 0
    sync_targets: list[Path] = [
        lr.STAGING_MANIFEST_PATH,
        lr.OUT_ROOT / "manifest.json",
    ]
    for f_path in fetched_paths:
        if not f_path.exists() or not f_path.is_file():
            continue
        lvl_name = f_path.parent.parent.name
        lid_name = f_path.parent.name
        staging_lesson_path = lr.STAGING_ROOT / lvl_name / lid_name / "lesson.json"
        staging_lesson_path.parent.mkdir(parents=True, exist_ok=True)

        # 复制除 lesson.json 外的附属资源并移动 lesson.json
        for item in f_path.parent.iterdir():
            if item.is_file():
                shutil.copy2(item, staging_lesson_path.parent / item.name)
        shutil.rmtree(f_path.parent, ignore_errors=True)

        src_fetched = lr.SRC_ROOT / lvl_name / f"{lid_name}.json"
        src_staging = lr.SRC_ROOT / "_staging" / lvl_name / f"{lid_name}.json"
        if src_fetched.exists() and src_fetched.is_file():
            src_staging.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_fetched, src_staging)
            src_fetched.unlink()
        elif staging_lesson_path.exists():
            src_staging.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(staging_lesson_path, src_staging)

        sync_targets.extend([
            f_path,
            staging_lesson_path,
            *_collect_lesson_dir_files(staging_lesson_path),
            src_fetched,
            src_staging,
        ])
        moved_count += 1

    if moved_count > 0:
        _rebuild_manifests_safely()
    return moved_count, sync_targets


def save_or_migrate_lesson(
    cur_path: Path,
    lesson_data: dict[str, Any],
    is_staging: bool,
    new_level: str,
    new_topic_meta: dict[str, Any],
) -> tuple[Path, str, list[Path]]:
    """
    保存课程修改；如果大类 (level) 或小类 (topic_no) 发生变化，则自动迁移目录与源文件并清理旧路径。
    返回: (新 lesson.json 路径, 新 lesson_id, 需要同步到 GitHub 的所有变更路径列表)
    """
    target_root = lr.STAGING_ROOT if is_staging else lr.OUT_ROOT
    old_level = cur_path.parent.parent.name
    old_lid = cur_path.parent.name
    old_topic_no = int(lesson_data.get("topic_no") or 0)
    if old_topic_no <= 0:
        m = re.search(r"-t(\d+)", old_lid)
        if m:
            old_topic_no = int(m.group(1))

    new_topic_no = int(new_topic_meta.get("no") or 1)
    new_lid = _resolve_target_lesson_id(
        target_root=target_root,
        new_level=new_level,
        new_topic_no=new_topic_no,
        old_level=old_level,
        old_lesson_id=old_lid,
        old_topic_no=old_topic_no,
    )

    # 更新课程 JSON 中的大类与小类元数据
    lesson_data["id"] = new_lid
    lesson_data["level"] = new_level
    lesson_data["topic_no"] = new_topic_no
    topic_zh = lr.to_simplified_chinese(str(new_topic_meta.get("title_zh") or "").strip())
    topic_en = str(new_topic_meta.get("title_en") or "").strip()
    topic_sv = str(new_topic_meta.get("title_sv") or topic_en).strip()
    lesson_data["topic_title"] = {
        "zh": topic_zh,
        "pinyin": lr.compute_pinyin(topic_zh) if topic_zh else "",
        "en": topic_en,
        "sv": topic_sv,
    }

    new_path = target_root / new_level / new_lid / "lesson.json"
    sync_targets: list[Path] = [
        lr.STAGING_MANIFEST_PATH,
        lr.OUT_ROOT / "manifest.json",
    ]

    if new_path.resolve() == cur_path.resolve():
        # 未跨目录迁移，直接走标准保存逻辑
        lr.save_lesson_and_sync(cur_path, lesson_data)
        sync_targets.extend([
            cur_path,
            lr.SRC_ROOT / "_staging" / old_level / f"{old_lid}.json",
            lr.SRC_ROOT / old_level / f"{old_lid}.json",
        ])
        return cur_path, new_lid, sync_targets

    # 发生大类/小类目录迁移：
    # 1. 创建新目录并复制除 lesson.json 外的附属资源（如本地音频片段等）
    new_path.parent.mkdir(parents=True, exist_ok=True)
    if cur_path.parent.exists():
        for extra_item in cur_path.parent.iterdir():
            if extra_item.name != "lesson.json" and extra_item.is_file():
                shutil.copy2(extra_item, new_path.parent / extra_item.name)

    # 2. 删除旧目录与旧源文件
    old_src_staging = lr.SRC_ROOT / "_staging" / old_level / f"{old_lid}.json"
    old_src_fetched = lr.SRC_ROOT / old_level / f"{old_lid}.json"
    if cur_path.parent.exists():
        shutil.rmtree(cur_path.parent, ignore_errors=True)
    for old_src in (old_src_staging, old_src_fetched):
        if old_src.exists():
            old_src.unlink()

    # 3. 写入新路径并同步对应的 _src 副本与 manifest
    lr.save_lesson_and_sync(new_path, lesson_data)
    _rebuild_manifests_safely()

    sync_targets.extend([
        cur_path,
        new_path,
        *_collect_lesson_dir_files(new_path),
        old_src_staging,
        old_src_fetched,
        lr.SRC_ROOT / "_staging" / new_level / f"{new_lid}.json",
        lr.SRC_ROOT / new_level / f"{new_lid}.json",
    ])
    return new_path, new_lid, sync_targets


def _generate_culture_tip_for_topic(
    level_key: str,
    topic_meta: dict[str, Any],
    lesson_data: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """
    根据所选大类 (level) 与小类话题 (topic) 生成对应的文化贴士模板：
    1. 优先尝试调用 lesson_generator 中的文化贴士生成函数（兼容不同版本签名）；
    2. 若未暴露对应生成器，则基于大类/小类标题及当前剧集信息构造双语 (EN / SV) 文化贴士。
    """
    t_no = int(topic_meta.get("no") or 1)
    t_zh = str(topic_meta.get("title_zh") or "").strip()
    t_en = str(topic_meta.get("title_en") or "").strip()
    t_sv = str(topic_meta.get("title_sv") or t_en).strip()

    # 尝试调用 lesson_generator 中的潜在生成器
    for fn_name in (
        "build_culture_tip_for_topic",
        "generate_culture_tip",
        "make_culture_tip",
        "get_topic_culture_tip",
    ):
        fn = getattr(lg, fn_name, None)
        if callable(fn):
            for call_args in (
                (level_key, topic_meta, lesson_data),
                (level_key, t_no, lesson_data.get("dialogue") or []),
                (level_key, t_no),
                (topic_meta,),
            ):
                try:
                    res = fn(*call_args)
                    if isinstance(res, dict) and ("title" in res or "body" in res):
                        title_d = res.get("title") if isinstance(res.get("title"), dict) else {}
                        body_d = res.get("body") if isinstance(res.get("body"), dict) else {}
                        return {
                            "title": {
                                "en": str(title_d.get("en") or "").strip(),
                                "sv": str(title_d.get("sv") or title_d.get("en") or "").strip(),
                            },
                            "body": {
                                "en": str(body_d.get("en") or "").strip(),
                                "sv": str(body_d.get("sv") or body_d.get("en") or "").strip(),
                            },
                        }
                except TypeError:
                    continue
                except Exception:
                    break

    # 检查 topic_meta 是否自带 culture_tip 字段
    if isinstance(topic_meta.get("culture_tip"), dict):
        ct_m = topic_meta["culture_tip"]
        title_d = ct_m.get("title") if isinstance(ct_m.get("title"), dict) else {}
        body_d = ct_m.get("body") if isinstance(ct_m.get("body"), dict) else {}
        if title_d.get("en") or body_d.get("en"):
            return {
                "title": {
                    "en": str(title_d.get("en") or "").strip(),
                    "sv": str(title_d.get("sv") or title_d.get("en") or "").strip(),
                },
                "body": {
                    "en": str(body_d.get("en") or "").strip(),
                    "sv": str(body_d.get("sv") or body_d.get("en") or "").strip(),
                },
            }

    # 回退生成与当前所选大类/小类话题对应的双语文化贴士
    cat_meta = (lg.CURRICULUM_CATALOG or {}).get(level_key) or {}
    lvl_en = str(cat_meta.get("title_en") or cat_meta.get("name_en") or level_key).strip()
    lvl_sv = str(cat_meta.get("title_sv") or cat_meta.get("name_sv") or lvl_en).strip()

    title_en = f"Cultural Context: {t_en} ({t_zh})" if t_zh else f"Cultural Context: {t_en}"
    title_sv = f"Kulturell kontext: {t_sv} ({t_zh})" if t_zh else f"Kulturell kontext: {t_sv}"

    body_en = (
        f'In Chinese social interactions around "{t_en}" ({t_zh}, {lvl_en}), '
        f"speakers pay close attention to tone, relationship hierarchy, and implicit politeness. "
        f"Notice how the characters in this scene choose their phrasing to maintain harmony and convey subtext naturally."
    )
    body_sv = (
        f'I kinesiska vardagssituationer kring "{t_sv}" ({t_zh}, {lvl_sv}) '
        f"lägger talare stor vikt vid tonfall, relationer och artighet mellan raderna. "
        f"Lägg märke till hur karaktärerna i scenen väljer sina uttryck för att bevara harmoni och förmedla undertext naturligt."
    )
    return {
        "title": {"en": title_en, "sv": title_sv},
        "body": {"en": body_en, "sv": body_sv},
    }


# ==============================================================================
# 3. 后台密码鉴权（可选，在 Streamlit Secrets 设置 ADMIN_PASSWORD 即自动启用）
# ==============================================================================
def check_admin_auth() -> bool:
    admin_pwd = os.environ.get("ADMIN_PASSWORD", "").strip()
    if not admin_pwd:
        return True

    if st.session_state.get("admin_authenticated"):
        return True

    st.title("🔐 C-Drama 后台管理系统登录")
    st.caption("检测到已配置 `ADMIN_PASSWORD`，请输入后台管理密码继续。")
    pwd_input = st.text_input("管理密码", type="password", key="login_pwd_input")
    if st.button("登录", type="primary"):
        if pwd_input == admin_pwd:
            st.session_state["admin_authenticated"] = True
            st.rerun()
        else:
            st.error("密码错误，请重试。")
    return False


if not check_admin_auth():
    st.stop()

# 初始化本地词库运行时
lg._sync_lexicons_into_runtime(ensure_files=True)


# ==============================================================================
# 4. 侧边栏导航、静态页面同步状态检测与环境状态面板
# ==============================================================================
with st.sidebar:
    st.header("🎬 C-Drama 后台管理")
    _app_ver, _app_rel = _get_app_release_info()
    st.caption(f"版本：`{_app_ver}` · 发布时间：`{_app_rel}`")
    page = st.radio(
        "功能模块",
        [
            "📋 课程审核与发布",
            "🎥 剧集索引与生成",
            "📚 词库与缓存状态",
        ],
        index=0,
    )

    st.divider()
    st.subheader("🌐 静态站点构建与发布")
    auto_build_on_publish = st.checkbox(
        "批准/撤回/修改已发布课程后自动构建 index.html 并同步 GitHub",
        value=True,
        help="开启后，每次批准发布、撤回或修改正式库课程时，会自动运行 build_page.py 并把网页产物推至 GitHub 触发 Cloudflare Pages 更新。",
    )

    # 实时计算正式库与静态 HTML 的未同步差异
    html_sync_info = get_html_sync_status()
    pending_cnt = int(html_sync_info["total_pending"])
    fetched_cnt = int(html_sync_info["fetched_total"])

    if pending_cnt > 0:
        st.warning(f"⚠️ 尚有 **{pending_cnt}** 项正式库变更未同步到 HTML（正式库共 {fetched_cnt} 节）")
        with st.expander(f"查看待同步到 HTML 的明细（{pending_cnt} 项）", expanded=False):
            if html_sync_info["added"]:
                st.markdown("**➕ 新增已发布（未写入 HTML）：**")
                for item in html_sync_info["added"]:
                    st.caption(f"• {item}")
            if html_sync_info["modified"]:
                st.markdown("**✏️ 已修改（HTML 仍为旧版）：**")
                for item in html_sync_info["modified"]:
                    st.caption(f"• {item}")
            if html_sync_info["removed"]:
                st.markdown("**↩️ 已撤回/移除（HTML 仍残留）：**")
                for item in html_sync_info["removed"]:
                    st.caption(f"• {item}")
            st.caption(f"上次构建时间：{html_sync_info['last_built_at']}")
    else:
        st.success(f"✅ 静态 HTML 已与正式库完全同步（共 {fetched_cnt} 节）")
        st.caption(f"上次构建时间：{html_sync_info['last_built_at']}")

    btn_label = (
        f"🔨 立即同步 {pending_cnt} 项变更到静态网页"
        if pending_cnt > 0
        else "🔨 立即构建静态网页并推送 GitHub"
    )
    if st.button(btn_label, type="primary" if pending_cnt > 0 else "secondary", width="stretch"):
        with st.spinner("正在运行 build_page.py 并同步静态产物到 GitHub..."):
            build_logs = build_and_sync_site(f"sync {pending_cnt} changes to static site")
        st.session_state["last_build_logs"] = build_logs
        st.rerun()

    if st.session_state.get("last_build_logs"):
        with st.expander("查看最近一次构建/推送日志", expanded=False):
            for line in st.session_state["last_build_logs"]:
                st.caption(line)

    st.divider()
    st.subheader("⚙️ 环境与持久化状态")
    st.write("GitHub 同步:", "✅ 已启用" if github_sync_enabled() else "⚠️ 未配置（仅本地临时写入）")
    st.write("build_page.py:", "✅ 已就绪" if Path("build_page.py").exists() else "⚠️ 未找到")
    st.write("Gemini API:", "✅ 已配置" if os.environ.get("GEMINI_API_KEY") else "⚪ 未配置")
    st.write("DeepL API:", "✅ 已配置" if os.environ.get("DEEPL_API_KEY") else "⚪ 未配置（使用免费回退）")
    st.write("OpenCC 繁转简:", "✅ 可用" if lg._opencc is not None else "⚠️ 未安装")
    st.write("Pypinyin 拼音:", "✅ 可用" if lg._pypinyin is not None else "⚠️ 未安装")

    if st.session_state.get("admin_authenticated"):
        if st.button("退出登录", width="stretch"):
            st.session_state["admin_authenticated"] = False
            st.rerun()


# ==============================================================================
# 页面 1：课程审核、编辑、删除与发布
# ==============================================================================
if page == "📋 课程审核与发布":
    st.title("📋 课程审核、精细编辑与发布")

    # --------------------------------------------------------------------------
    # 跨 st.rerun() 的持久反馈横幅 + 「撤回刚才的发布」快捷操作栏
    # --------------------------------------------------------------------------
    recent_notice = st.session_state.get("recent_publish_notice")
    if isinstance(recent_notice, dict) and recent_notice.get("message"):
        with st.container(border=True):
            n_col1, n_col2, n_col3 = st.columns([3.2, 1.3, 0.7])
            with n_col1:
                kind = recent_notice.get("kind", "success")
                msg_txt = str(recent_notice.get("message") or "")
                if kind == "warning":
                    st.warning(msg_txt)
                else:
                    st.success(msg_txt)
                sub_detail = str(recent_notice.get("detail") or "")
                if sub_detail:
                    st.caption(sub_detail)

            with n_col2:
                # 仅当最近一次动作是「批准发布」且目标文件仍在 drama_fetched/ 中时，提供原地一键撤回按钮
                undo_paths_raw = recent_notice.get("undo_fetched_paths") or []
                valid_undo_paths = [Path(p) for p in undo_paths_raw if Path(p).exists()]
                if valid_undo_paths:
                    if st.button(
                        f"↩️ 撤回发布（{len(valid_undo_paths)} 节）",
                        width="stretch",
                        key="undo_recent_publish_btn",
                        help="将刚刚批准发布的课程立即撤回并放回待审暂存区 (drama_staging/)",
                    ):
                        with st.spinner("正在撤回刚刚发布的课程并放回待审暂存区..."):
                            moved_cnt, sync_targets = unpublish_lesson_files(valid_undo_paths)
                            logs = sync_paths_to_github(sync_targets, f"undo publish {moved_cnt} lessons")
                            if auto_build_on_publish and moved_cnt > 0:
                                logs.extend(build_and_sync_site(f"rebuild site after undoing {moved_cnt} lessons"))
                        st.session_state["last_build_logs"] = logs
                        undone_labels = ", ".join(recent_notice.get("lesson_labels") or [])
                        html_note = (
                            "已同步重新构建静态网页。"
                            if auto_build_on_publish
                            else "⚠️ 自动构建已关闭，请记得点击左侧边栏同步 HTML。"
                        )
                        st.session_state["recent_publish_notice"] = {
                            "kind": "warning",
                            "message": f"↩️ 已撤回发布，{moved_cnt} 节课程已放回待审暂存区 (`drama_staging/`)：{undone_labels}",
                            "detail": html_note,
                            "undo_fetched_paths": [],
                            "lesson_labels": [],
                        }
                        st.rerun()

            with n_col3:
                if st.button("关闭提示", width="stretch", key="dismiss_recent_notice_btn"):
                    st.session_state["recent_publish_notice"] = None
                    st.rerun()

    # 目录单选框显示实时课程总数，发布/撤回后数字即时跳动
    all_staging_count = len(lr.find_lesson_files(lr.STAGING_ROOT))
    all_fetched_count = len(lr.find_lesson_files(lr.OUT_ROOT))
    staging_radio_label = f"待审暂存区 (drama_staging/) · {all_staging_count} 节"
    fetched_radio_label = f"已发布正式库 (drama_fetched/) · {all_fetched_count} 节"

    scope = st.radio(
        "选择课程目录",
        [staging_radio_label, fetched_radio_label],
        horizontal=True,
    )
    is_staging = scope.startswith("待审暂存区")
    target_root = lr.STAGING_ROOT if is_staging else lr.OUT_ROOT

    files = lr.find_lesson_files(target_root)

    st.info(f"当前目录 `{target_root}/` 共匹配到 **{len(files)}** 节微课。")

    if not files:
        st.warning("当前筛选条件下暂无课程文件。你可以切换到「🎥 剧集索引与生成」抓取并生成新草稿。")
        st.stop()

    # 批量操作区
    batch_title = "⚡ 批量批准 / 批量删除" if is_staging else "⚡ 批量撤回至待审暂存区"
    with st.expander(batch_title, expanded=False):
        options_map: dict[str, Path] = {}
        for f in files:
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                dr = d.get("drama") or {}
                tt = (d.get("topic_title") or {}).get("zh", "")
                label = f"[{d.get('level')}] {d.get('id')} | 《{dr.get('title_zh', '')}》EP{int(dr.get('episode') or 1):02d} · {tt}"
            except Exception:
                label = str(f)
            options_map[label] = f

        batch_key = f"batch_picked_{'staging' if is_staging else 'fetched'}"
        pending_clear_key = f"pending_clear_{batch_key}"
        if st.session_state.pop(pending_clear_key, False):
            st.session_state[batch_key] = []
        picked_labels = st.multiselect(
            "选择要批量操作的课程",
            list(options_map.keys()),
            key=batch_key,
        )
        picked_paths = [options_map[lbl] for lbl in picked_labels]

        if is_staging:
            b_col1, b_col2 = st.columns(2)
            with b_col1:
                if st.button("✅ 批量批准并发布到 drama_fetched/", type="primary", disabled=not picked_paths):
                    with st.spinner("正在批准课程并同步到 GitHub..."):
                        published_fetched_paths: list[str] = []
                        published_short_labels: list[str] = []
                        sync_targets = [
                            lr.STAGING_MANIFEST_PATH,
                            lr.OUT_ROOT / "manifest.json",
                        ]
                        for p in picked_paths:
                            lvl_name = p.parent.parent.name
                            lid_name = p.parent.name
                            fetched_target = lr.OUT_ROOT / lvl_name / lid_name / "lesson.json"
                            published_fetched_paths.append(fetched_target.as_posix())
                            published_short_labels.append(lid_name)
                            sync_targets.extend([
                                p,
                                *_collect_lesson_dir_files(p),
                                fetched_target,
                                lr.SRC_ROOT / "_staging" / lvl_name / f"{lid_name}.json",
                                lr.SRC_ROOT / lvl_name / f"{lid_name}.json",
                            ])
                        cnt = lr.approve_lesson_files(picked_paths, auto_yes=True)
                        logs = sync_paths_to_github(sync_targets, f"approve {cnt} lessons")
                        if auto_build_on_publish and cnt > 0:
                            logs.extend(build_and_sync_site(f"build site after approving {cnt} lessons"))
                    st.session_state["pending_clear_batch_staging"] = True
                    st.session_state["last_build_logs"] = logs
                    html_note = (
                        "✅ 已自动运行 build_page.py 更新静态网页并同步到 GitHub。"
                        if auto_build_on_publish
                        else "⚠️ 自动构建已关闭：这批课程尚未写入静态 HTML，请点击左侧边栏按钮同步。"
                    )
                    st.session_state["recent_publish_notice"] = {
                        "kind": "success",
                        "message": f"🚀 已批准发布 {cnt} 节课程至正式库 (`drama_fetched/`)：{', '.join(published_short_labels)}",
                        "detail": html_note,
                        "undo_fetched_paths": published_fetched_paths,
                        "lesson_labels": published_short_labels,
                    }
                    st.rerun()

            with b_col2:
                # 若未选中任何课程，自动重置二次确认状态，避免残留在勾选态
                if not picked_paths and st.session_state.get("confirm_batch_del"):
                    st.session_state["pending_reset_confirm_batch_del"] = True
                if st.session_state.pop("pending_reset_confirm_batch_del", False):
                    st.session_state["confirm_batch_del"] = False
                confirm_batch_del = st.checkbox(
                    "确认永久删除所选课程",
                    key="confirm_batch_del",
                    disabled=not picked_paths,
                )
                if st.button("🗑️ 批量永久删除", disabled=(not picked_paths or not confirm_batch_del)):
                    with st.spinner("正在删除课程并同步到 GitHub..."):
                        sync_targets = [lr.STAGING_MANIFEST_PATH, lr.OUT_ROOT / "manifest.json"]
                        for p in picked_paths:
                            lvl_name = p.parent.parent.name
                            lid_name = p.parent.name
                            sync_targets.extend([
                                p,
                                lr.SRC_ROOT / "_staging" / lvl_name / f"{lid_name}.json",
                                lr.SRC_ROOT / lvl_name / f"{lid_name}.json",
                            ])
                        del_cnt = lr.delete_lesson_files(picked_paths, auto_yes=True)
                        logs = sync_paths_to_github(sync_targets, f"delete {del_cnt} lessons")
                    st.session_state["confirm_batch_del"] = False
                    st.session_state["batch_picked_staging"] = []
                    st.session_state["last_build_logs"] = logs
                    st.session_state["recent_publish_notice"] = {
                        "kind": "warning",
                        "message": f"🗑️ 已从待审区永久删除 {del_cnt} 节课程。",
                        "detail": "",
                        "undo_fetched_paths": [],
                        "lesson_labels": [],
                    }
                    st.rerun()
        else:
            if st.button("↩️ 批量放回待审暂存区 (drama_staging/)", type="primary", disabled=not picked_paths):
                with st.spinner("正在将所选课程放回待审暂存区并同步到 GitHub..."):
                    moved_labels = [p.parent.name for p in picked_paths]
                    moved_cnt, sync_targets = unpublish_lesson_files(picked_paths)
                    logs = sync_paths_to_github(sync_targets, f"unpublish {moved_cnt} lessons to staging")
                    if auto_build_on_publish and moved_cnt > 0:
                        logs.extend(build_and_sync_site(f"rebuild site after unpublishing {moved_cnt} lessons"))
                st.session_state["pending_clear_batch_fetched"] = True
                st.session_state["last_build_logs"] = logs
                html_note = (
                    "✅ 已自动重新构建静态网页并同步到 GitHub。"
                    if auto_build_on_publish
                    else "⚠️ 自动构建已关闭：静态 HTML 尚未更新，请点击左侧边栏按钮同步。"
                )
                st.session_state["recent_publish_notice"] = {
                    "kind": "warning",
                    "message": f"↩️ 已将 {moved_cnt} 节课程放回待审暂存区 (`drama_staging/`)：{', '.join(moved_labels)}",
                    "detail": html_note,
                    "undo_fetched_paths": [],
                    "lesson_labels": [],
                }
                st.rerun()

    st.divider()

    # 单课详情预览与表单编辑（增强：按剧名 + Level 二次过滤 + 醒目当前剧集/课程横幅）
    lesson_meta_rows: list[dict[str, Any]] = []
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            dr = d.get("drama") or {}
            tt = (d.get("topic_title") or {}).get("zh", "")
            d_zh = str(dr.get("title_zh") or "未知剧名")
            ep_i = int(dr.get("episode") or 1)
            lvl_s = str(d.get("level") or f.parent.parent.name)
            lid_s = str(d.get("id") or f.parent.name)
            label = f"[{lvl_s}] 《{d_zh}》EP{ep_i:02d} · {lid_s} ({tt})"
        except Exception:
            d_zh = "未知剧名"
            ep_i = 1
            lvl_s = f.parent.parent.name
            lid_s = f.parent.name
            label = str(f)
        lesson_meta_rows.append({
            "path": f,
            "drama_zh": d_zh,
            "episode": ep_i,
            "level": lvl_s,
            "id": lid_s,
            "label": label,
        })

    st.subheader("🎯 快速定位与选择单节课程")
    scope_tag = "staging" if is_staging else "fetched"
    qf1, qf2, qf3 = st.columns([1.4, 1.2, 2.4])
    drama_choices = ["全部剧集"] + sorted({r["drama_zh"] for r in lesson_meta_rows})
    picked_drama_filter = qf1.selectbox(
        "按剧名快速过滤",
        options=drama_choices,
        key=f"quick_drama_filter_{scope_tag}",
    )
    level_choices = ["全部 Level"] + sorted({r["level"] for r in lesson_meta_rows})
    picked_level_filter = qf2.selectbox(
        "按 Level 快速过滤",
        options=level_choices,
        key=f"quick_level_filter_{scope_tag}",
    )

    filtered_lesson_rows = [
        r for r in lesson_meta_rows
        if (picked_drama_filter == "全部剧集" or r["drama_zh"] == picked_drama_filter)
        and (picked_level_filter == "全部 Level" or r["level"] == picked_level_filter)
    ]
    if not filtered_lesson_rows:
        st.warning("当前二次过滤条件下没有匹配的课程，已自动回退显示全部匹配课程。")
        filtered_lesson_rows = lesson_meta_rows

    sel_idx = qf3.selectbox(
        f"选择单节课程（{len(filtered_lesson_rows)} / {len(lesson_meta_rows)}）",
        range(len(filtered_lesson_rows)),
        format_func=lambda i: filtered_lesson_rows[i]["label"],
        key=f"lesson_picker_{scope_tag}_{picked_drama_filter}_{picked_level_filter}",
    )
    cur_path = filtered_lesson_rows[sel_idx]["path"]
    lesson_data = json.loads(cur_path.read_text(encoding="utf-8"))
    drama_obj = lesson_data.setdefault("drama", {})
    lesson_scope_key = f"{cur_path.as_posix()}::{lesson_data.get('id', sel_idx)}"
    cur_drama_title_zh = str(drama_obj.get("title_zh") or "未知剧名")
    cur_ep_num = int(drama_obj.get("episode") or 1)
    cur_lvl_name = str(lesson_data.get("level") or cur_path.parent.parent.name)
    cur_topic_zh = str((lesson_data.get("topic_title") or {}).get("zh") or "")
    cur_short_desc = f"{lesson_data.get('id')}《{cur_drama_title_zh}》EP{cur_ep_num:02d}"

    st.markdown(
        f"""
        <div style="
            background: #fef3c7;
            color: #111827;
            border: 2px solid #d97706;
            border-left: 8px solid #b45309;
            border-radius: 10px;
            padding: 14px 18px;
            margin: 10px 0 16px 0;
            box-shadow: 0 2px 8px rgba(0,0,0,0.08);
        ">
            <div style="font-size: 13px; font-weight: 700; color: #92400e; margin-bottom: 4px;">
                🚨 当前正在编辑的剧集（修改/发布前请务必核对）
            </div>
            <div style="font-size: 22px; font-weight: 900; color: #111827; line-height: 1.3;">
                《{cur_drama_title_zh}》 EP{cur_ep_num:02d}
                <span style="font-size: 14px; font-weight: 800; margin-left: 10px; padding: 3px 10px; border-radius: 999px; background: #16a34a; color: #ffffff;">
                    {cur_lvl_name}
                </span>
            </div>
            <div style="font-size: 14px; font-weight: 600; color: #1f2937; margin-top: 6px;">
                课程 ID：<code>{lesson_data.get('id')}</code> · 话题：{cur_topic_zh or '-'} · 目录：<code>{cur_path.parent.as_posix()}</code>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # 顶部快捷操作栏（待审区支持批准与二次确认删除；已发布正式库仅支持放回待审区，不显示删除按钮）
    del_confirm_state_key = "pending_delete_lesson_path"
    if st.session_state.get(del_confirm_state_key) and st.session_state.get(del_confirm_state_key) != cur_path.as_posix():
        st.session_state[del_confirm_state_key] = None

    top_c1, top_c2, top_c3 = st.columns([1.3, 1.3, 1.8])
    with top_c1:
        if is_staging:
            with st.container(key="btn_green_approve"):
                approve_clicked = st.button("🚀 批准发布此课", width="stretch", key=f"approve_one_{lesson_scope_key}")
            if approve_clicked:
                with st.spinner("正在批准发布并同步网页产物..."):
                    lvl_name = cur_path.parent.parent.name
                    lid_name = cur_path.parent.name
                    fetched_target = lr.OUT_ROOT / lvl_name / lid_name / "lesson.json"
                    lr.approve_lesson_files([cur_path], auto_yes=True)
                    logs = sync_paths_to_github(
                        [
                            cur_path,
                            lr.STAGING_MANIFEST_PATH,
                            lr.OUT_ROOT / "manifest.json",
                            fetched_target,
                            *_collect_lesson_dir_files(fetched_target),
                            lr.SRC_ROOT / "_staging" / lvl_name / f"{lid_name}.json",
                            lr.SRC_ROOT / lvl_name / f"{lid_name}.json",
                        ],
                        f"approve {lid_name}",
                    )
                    if auto_build_on_publish:
                        logs.extend(build_and_sync_site(f"build site after approving {lid_name}"))
                st.session_state[del_confirm_state_key] = None
                st.session_state["last_build_logs"] = logs
                html_note = (
                    "✅ 已自动运行 build_page.py 更新静态网页并同步到 GitHub。"
                    if auto_build_on_publish
                    else "⚠️ 自动构建已关闭：本课尚未写入静态 HTML，请点击左侧边栏按钮同步。"
                )
                st.session_state["recent_publish_notice"] = {
                    "kind": "success",
                    "message": f"🚀 已批准发布课程 **{cur_short_desc}** 至正式库 (`{fetched_target.parent}/`)！",
                    "detail": html_note,
                    "undo_fetched_paths": [fetched_target.as_posix()],
                    "lesson_labels": [cur_short_desc],
                }
                st.rerun()
        else:
            if st.button("↩️ 放回待审区", type="primary", width="stretch", key=f"unpublish_one_{lesson_scope_key}"):
                with st.spinner("正在将此课放回待审暂存区并同步..."):
                    lid_name = cur_path.parent.name
                    _, sync_targets = unpublish_lesson_files([cur_path])
                    logs = sync_paths_to_github(sync_targets, f"unpublish {lid_name} to staging")
                    if auto_build_on_publish:
                        logs.extend(build_and_sync_site(f"rebuild site after unpublishing {lid_name}"))
                st.session_state["last_build_logs"] = logs
                html_note = (
                    "✅ 已自动重新构建静态网页并同步到 GitHub。"
                    if auto_build_on_publish
                    else "⚠️ 自动构建已关闭：静态 HTML 尚未更新，请点击左侧边栏按钮同步。"
                )
                st.session_state["recent_publish_notice"] = {
                    "kind": "warning",
                    "message": f"↩️ 已将课程 **{cur_short_desc}** 放回待审暂存区 (`drama_staging/`)！",
                    "detail": html_note,
                    "undo_fetched_paths": [],
                    "lesson_labels": [],
                }
                st.rerun()

    with top_c2:
        yt_url = drama_obj.get("youtube_url", "")
        if yt_url:
            st.link_button("▶️ 打开 YouTube 原片片段", yt_url, width="stretch")

    with top_c3:
        if is_staging:
            if st.session_state.get(del_confirm_state_key) != cur_path.as_posix():
                with st.container(key="btn_red_delete"):
                    req_del_clicked = st.button("🗑️ 删除此课程", width="stretch", key=f"req_del_{lesson_scope_key}")
                if req_del_clicked:
                    st.session_state[del_confirm_state_key] = cur_path.as_posix()
                    st.rerun()
            else:
                st.caption("请确认删除操作（确认后自动关闭）：")

    # 二次确认删除框：仅在待审区点击「删除此课程」后展开，确认删除或取消后立即消失，避免误删下一课
    if is_staging and st.session_state.get(del_confirm_state_key) == cur_path.as_posix():
        with st.container(border=True):
            st.warning(f"⚠️ 确定要从待审区 `{cur_path.parent}/` 永久删除课程 **{lesson_data.get('id')}** 吗？此操作不可撤销。")
            dc1, dc2, _ = st.columns([1, 1, 2.5])
            with dc1:
                with st.container(key="btn_red_confirm_delete"):
                    confirm_del_clicked = st.button("✅ 确认永久删除", width="stretch", key=f"confirm_del_{lesson_scope_key}")
                if confirm_del_clicked:
                    with st.spinner("正在删除课程并同步..."):
                        lvl_name = cur_path.parent.parent.name
                        lid_name = cur_path.parent.name
                        sync_targets = [
                            cur_path,
                            lr.STAGING_MANIFEST_PATH,
                            lr.OUT_ROOT / "manifest.json",
                            lr.SRC_ROOT / "_staging" / lvl_name / f"{lid_name}.json",
                            lr.SRC_ROOT / lvl_name / f"{lid_name}.json",
                        ]
                        lr.delete_lesson_files([cur_path], auto_yes=True)
                        logs = sync_paths_to_github(sync_targets, f"delete {lid_name}")
                    st.session_state[del_confirm_state_key] = None
                    st.session_state["last_build_logs"] = logs
                    st.session_state["recent_publish_notice"] = {
                        "kind": "warning",
                        "message": f"🗑️ 已永久删除待审课程 **{cur_short_desc}**。",
                        "detail": "",
                        "undo_fetched_paths": [],
                        "lesson_labels": [],
                    }
                    st.rerun()
            with dc2:
                if st.button("取消", width="stretch", key=f"cancel_del_{lesson_scope_key}"):
                    st.session_state[del_confirm_state_key] = None
                    st.rerun()

    # ==========================================================================
    # 0️⃣ 所属大类 (Level) 与小类话题 (Topic) 选择（放在 form 外以便切换大类时动态联动小类列表）
    # ==========================================================================
    st.subheader("0️⃣ 所属大类（Level）与小类话题（Topic）")
    catalog = lg.CURRICULUM_CATALOG or {}
    all_level_keys = list(catalog.keys())
    cur_level = str(lesson_data.get("level") or cur_path.parent.parent.name)
    if cur_level not in all_level_keys and cur_level:
        all_level_keys.append(cur_level)

    def _format_level_label(lvl_key: str) -> str:
        meta = catalog.get(lvl_key) or {}
        l_zh = meta.get("title_zh") or meta.get("name_zh") or ""
        l_en = meta.get("title_en") or meta.get("name_en") or ""
        desc = " / ".join([x for x in (l_zh, l_en) if x])
        return f"{lvl_key}（{desc}）" if desc else lvl_key

    cat_c1, cat_c2 = st.columns([1.2, 2.2])
    with cat_c1:
        selected_new_level = st.selectbox(
            "所属大类 (Level)",
            options=all_level_keys,
            index=all_level_keys.index(cur_level) if cur_level in all_level_keys else 0,
            format_func=_format_level_label,
            key=f"edit_level_{cur_path.as_posix()}",
        )

    topics_for_selected_lvl = list((catalog.get(selected_new_level) or {}).get("topics") or [])
    cur_topic_no = int(lesson_data.get("topic_no") or 0)
    if cur_topic_no <= 0:
        m_t = re.search(r"-t(\d+)", cur_path.parent.name)
        if m_t:
            cur_topic_no = int(m_t.group(1))

    known_topic_nos = {int(t.get("no") or 0) for t in topics_for_selected_lvl}
    if cur_topic_no > 0 and cur_topic_no not in known_topic_nos:
        cur_tt = lesson_data.get("topic_title") or {}
        topics_for_selected_lvl.insert(0, {
            "no": cur_topic_no,
            "title_zh": cur_tt.get("zh") or f"话题 {cur_topic_no}",
            "title_en": cur_tt.get("en") or f"Topic {cur_topic_no}",
            "title_sv": cur_tt.get("sv") or "",
        })

    default_topic_idx = 0
    for idx_t, t_item in enumerate(topics_for_selected_lvl):
        if int(t_item.get("no") or 0) == cur_topic_no:
            default_topic_idx = idx_t
            break

    with cat_c2:
        if topics_for_selected_lvl:
            selected_topic_idx = st.selectbox(
                "所属小类话题 (Topic)",
                options=range(len(topics_for_selected_lvl)),
                index=default_topic_idx,
                format_func=lambda i: (
                    f"#{int(topics_for_selected_lvl[i].get('no') or 0):02d} "
                    f"{topics_for_selected_lvl[i].get('title_zh', '')} "
                    f"({topics_for_selected_lvl[i].get('title_en', '')})"
                ),
                key=f"edit_topic_{cur_path.as_posix()}_{selected_new_level}",
            )
            chosen_topic_meta = dict(topics_for_selected_lvl[selected_topic_idx])
        else:
            st.warning(f"大类 `{selected_new_level}` 暂无预定义小类话题，将保留当前话题信息。")
            cur_tt = lesson_data.get("topic_title") or {}
            chosen_topic_meta = {
                "no": max(1, cur_topic_no),
                "title_zh": cur_tt.get("zh") or "",
                "title_en": cur_tt.get("en") or "",
                "title_sv": cur_tt.get("sv") or "",
            }

    if selected_new_level != cur_level or int(chosen_topic_meta.get("no") or 0) != cur_topic_no:
        preview_new_id = _resolve_target_lesson_id(
            target_root=target_root,
            new_level=selected_new_level,
            new_topic_no=int(chosen_topic_meta.get("no") or 1),
            old_level=cur_level,
            old_lesson_id=cur_path.parent.name,
            old_topic_no=cur_topic_no,
        )
        st.info(
            f"📌 保存后将自动迁移目录：`{target_root}/{cur_level}/{cur_path.parent.name}/` "
            f"➡️ `{target_root}/{selected_new_level}/{preview_new_id}/`（并自动同步清理 GitHub 旧路径）。"
        )

    # 可选按钮：按当前所选大类/小类一键刷新文化贴士（不自动覆盖，避免误删手工精校内容）
    ct_preview_col1, ct_preview_col2 = st.columns([1.8, 2.2])
    with ct_preview_col1:
        if st.button(
            "🔄 按当前所选大类/小类刷新文化贴士",
            width="stretch",
            key=f"refresh_ct_btn_{lesson_scope_key}",
            help="仅在点击时根据上方选择的 Level 与 Topic 重新生成文化贴士标题与正文（EN/SV），不会自动覆盖已有内容。",
        ):
            new_ct = _generate_culture_tip_for_topic(selected_new_level, chosen_topic_meta, lesson_data)
            st.session_state[f"{lesson_scope_key}_ct_title_en"] = new_ct["title"]["en"]
            st.session_state[f"{lesson_scope_key}_ct_title_sv"] = new_ct["title"]["sv"]
            st.session_state[f"{lesson_scope_key}_ct_en"] = new_ct["body"]["en"]
            st.session_state[f"{lesson_scope_key}_ct_sv"] = new_ct["body"]["sv"]
            st.session_state[f"{lesson_scope_key}_ct_refreshed_msg"] = (
                f"已按 {selected_new_level} · #{int(chosen_topic_meta.get('no') or 1):02d} "
                f"{chosen_topic_meta.get('title_zh', '')} 填充文化贴士，请在下方表单核对后点击「保存修改」。"
            )
            st.rerun()
    with ct_preview_col2:
        if st.session_state.get(f"{lesson_scope_key}_ct_refreshed_msg"):
            st.info(st.session_state[f"{lesson_scope_key}_ct_refreshed_msg"])

    # 题型切换放在 form 外，切换时立即重绘并联动下方表单
    quiz_obj_pre = lesson_data.get("quiz") if isinstance(lesson_data.get("quiz"), dict) else {}
    cur_quiz_type = str(quiz_obj_pre.get("type") or "multiple_choice").strip()
    if cur_quiz_type not in ("multiple_choice", "vocab_pick"):
        cur_quiz_type = "multiple_choice"
    quiz_type_state_key = f"{lesson_scope_key}_quiz_type"
    if quiz_type_state_key not in st.session_state:
        st.session_state[quiz_type_state_key] = cur_quiz_type
    st.markdown("**🧩 测验题型配置（切换后立即联动下方表单）**")
    selected_quiz_type = st.radio(
        "选择本课测验题型",
        options=["multiple_choice", "vocab_pick"],
        format_func=lambda t: "选择题（保留现有题干/选项/答案）" if t == "multiple_choice" else "段落词汇点选（逐句中文带标点，点选核心词即时变色）",
        horizontal=True,
        key=quiz_type_state_key,
    )

    # 编辑表单
    with st.form("edit_lesson_form"):
        st.subheader("1️⃣ 剧集元数据与场景信息")
        m1, m2, m3, m4 = st.columns([2, 2, 1, 1.5])
        new_drama_zh = m1.text_input("中文剧名", value=str(drama_obj.get("title_zh") or ""), key=f"{lesson_scope_key}_drama_zh")
        new_drama_en = m2.text_input("英文剧名", value=str((drama_obj.get("title") or {}).get("en") or ""), key=f"{lesson_scope_key}_drama_en")
        new_episode = m3.number_input("集数", min_value=1, value=int(drama_obj.get("episode") or 1), step=1, key=f"{lesson_scope_key}_episode")
        new_ts = m4.text_input("起始时间 (MM:SS)", value=str(drama_obj.get("timestamp") or "00:00"), key=f"{lesson_scope_key}_ts")

        ctx_obj = lesson_data.setdefault("context", {"en": "", "sv": ""})
        c1, c2 = st.columns(2)
        new_ctx_en = c1.text_area("场景描述 (EN)", value=str(ctx_obj.get("en") or ""), height=80, key=f"{lesson_scope_key}_ctx_en")
        new_ctx_sv = c2.text_area("场景描述 (SV)", value=str(ctx_obj.get("sv") or ""), height=80, key=f"{lesson_scope_key}_ctx_sv")

        st.subheader("2️⃣ 台词对话精校")
        edited_dialogue = []
        for idx, line in enumerate(lesson_data.get("dialogue") or []):
            st.markdown(f"**句 {idx + 1}** (`{line.get('start_sec', 0)}s` ~ `{line.get('end_sec', 0)}s`)")
            d1, d2, d3 = st.columns([1.3, 1.5, 1.5])
            zh_val = d1.text_input(f"中文台词 #{idx + 1}", value=str(line.get("zh") or ""), key=f"{lesson_scope_key}_dlg_zh_{idx}")
            en_val = d2.text_input(f"英文译文 #{idx + 1}", value=str(line.get("en") or ""), key=f"{lesson_scope_key}_dlg_en_{idx}")
            sv_val = d3.text_input(f"瑞文译文 #{idx + 1}", value=str(line.get("sv") or ""), key=f"{lesson_scope_key}_dlg_sv_{idx}")
            updated_line = dict(line)
            updated_line["zh"] = lr.to_simplified_chinese(zh_val.strip())
            updated_line["pinyin"] = lr.compute_pinyin(updated_line["zh"])
            updated_line["en"] = en_val.strip()
            updated_line["sv"] = sv_val.strip()
            edited_dialogue.append(updated_line)

        st.subheader("3️⃣ 核心词汇表")
        edited_vocab = []
        for idx, v in enumerate(lesson_data.get("vocabulary") or []):
            v1, v2, v3, v4, v5 = st.columns([1.2, 0.9, 1.5, 1.5, 0.6])
            w_val = v1.text_input(f"词条 #{idx + 1}", value=str(v.get("word") or ""), key=f"{lesson_scope_key}_voc_w_{idx}")
            pos_val = v2.text_input(f"词性 #{idx + 1}", value=str(v.get("pos") or "noun"), key=f"{lesson_scope_key}_voc_pos_{idx}")
            ven_val = v3.text_input(f"EN #{idx + 1}", value=str(v.get("en") or ""), key=f"{lesson_scope_key}_voc_en_{idx}")
            vsv_val = v4.text_input(f"SV #{idx + 1}", value=str(v.get("sv") or ""), key=f"{lesson_scope_key}_voc_sv_{idx}")
            keep_val = v5.checkbox("保留", value=True, key=f"{lesson_scope_key}_voc_keep_{idx}")
            if keep_val and w_val.strip():
                w_clean = lr.to_simplified_chinese(w_val.strip())
                v_item = dict(v)
                v_item["word"] = w_clean
                v_item["pos"] = pos_val.strip() or "noun"
                v_item["pinyin"] = lr.compute_pinyin(w_clean)
                v_item["en"] = ven_val.strip()
                v_item["sv"] = vsv_val.strip()
                edited_vocab.append(v_item)

        n1, n2, n3, n4 = st.columns([1.2, 0.9, 1.5, 1.5])
        add_w = n1.text_input("➕ 新增词条", value="", placeholder="输入中文词条", key=f"{lesson_scope_key}_add_w")
        add_pos = n2.text_input("新增词性", value="expression", key=f"{lesson_scope_key}_add_pos")
        add_en = n3.text_input("新增 EN 释义", value="", key=f"{lesson_scope_key}_add_en")
        add_sv = n4.text_input("新增 SV 释义", value="", key=f"{lesson_scope_key}_add_sv")

        st.subheader("4️⃣ 文化贴士")
        ct_obj = lesson_data.setdefault("culture_tip", {"title": {"en": "", "sv": ""}, "body": {"en": "", "sv": ""}})
        ct_title = ct_obj.setdefault("title", {"en": "", "sv": ""})
        ct_body = ct_obj.setdefault("body", {"en": "", "sv": ""})

        st.session_state.setdefault(f"{lesson_scope_key}_ct_title_en", str(ct_title.get("en") or ""))
        st.session_state.setdefault(f"{lesson_scope_key}_ct_title_sv", str(ct_title.get("sv") or ""))
        st.session_state.setdefault(f"{lesson_scope_key}_ct_en", str(ct_body.get("en") or ""))
        st.session_state.setdefault(f"{lesson_scope_key}_ct_sv", str(ct_body.get("sv") or ""))

        ctt1, ctt2 = st.columns(2)
        new_ct_title_en = ctt1.text_input("文化贴士标题 (EN)", key=f"{lesson_scope_key}_ct_title_en")
        new_ct_title_sv = ctt2.text_input("文化贴士标题 (SV)", key=f"{lesson_scope_key}_ct_title_sv")

        ct1, ct2 = st.columns(2)
        new_ct_en = ct1.text_area("文化贴士正文 (EN)", height=80, key=f"{lesson_scope_key}_ct_en")
        new_ct_sv = ct2.text_area("文化贴士正文 (SV)", height=80, key=f"{lesson_scope_key}_ct_sv")

        st.divider()
        st.subheader("5️⃣ 测验题")
        quiz_type_state_key = f"{lesson_scope_key}_quiz_type"
        selected_quiz_type = st.session_state.get(quiz_type_state_key, cur_quiz_type)
        st.caption(f"当前测验题型配置：**{'段落词汇点选' if selected_quiz_type == 'vocab_pick' else '选择题'}**（可在上方「🧩 测验题型配置」切换）")

        quiz_obj = lesson_data.setdefault("quiz", {"type": "multiple_choice", "question": {"en": "", "sv": ""}, "options": [], "correct_index": 0})
        raw_options = list(quiz_obj.get("options") or [])
        edited_options: list[dict[str, Any]] = []
        opt_choice_labels: list[str] = []
        q_en = str((quiz_obj.get("question") or {}).get("en") or "")
        q_sv = str((quiz_obj.get("question") or {}).get("sv") or "")
        new_correct_index = int(quiz_obj.get("correct_index") or 0)
        vp_passage_custom = ""
        vp_prompt_en = ""
        vp_prompt_sv = ""
        vp_target_words: list[str] = []

        if selected_quiz_type == "multiple_choice":
            q_en = st.text_input("测验题干 (EN)", value=q_en, key=f"{lesson_scope_key}_q_en")
            q_sv = st.text_input("测验题干 (SV)", value=q_sv, key=f"{lesson_scope_key}_q_sv")

            num_opts = st.number_input(
                "测验选项数量",
                min_value=2,
                max_value=6,
                value=max(2, min(6, len(raw_options) if raw_options else 4)),
                step=1,
                key=f"{lesson_scope_key}_num_opts",
            )

            for o_idx in range(int(num_opts)):
                existing_opt = raw_options[o_idx] if o_idx < len(raw_options) and isinstance(raw_options[o_idx], dict) else {}
                opt_zh_init = str(existing_opt.get("zh") or "")
                opt_en_init = str(existing_opt.get("en") or "")
                opt_sv_init = str(existing_opt.get("sv") or "")
                opt_exp_en_init = str((existing_opt.get("explain") or {}).get("en") if isinstance(existing_opt.get("explain"), dict) else (existing_opt.get("explain_en") or ""))
                opt_exp_sv_init = str((existing_opt.get("explain") or {}).get("sv") if isinstance(existing_opt.get("explain"), dict) else (existing_opt.get("explain_sv") or ""))

                st.markdown(f"**选项 {chr(65 + o_idx)}（第 {o_idx + 1} 项）**")
                oc1, oc2, oc3 = st.columns([1.2, 1.5, 1.5])
                o_zh = oc1.text_input(f"选项 {chr(65 + o_idx)} 中文", value=opt_zh_init, key=f"{lesson_scope_key}_quiz_opt_zh_{o_idx}")
                o_en = oc2.text_input(f"选项 {chr(65 + o_idx)} 英文", value=opt_en_init, key=f"{lesson_scope_key}_quiz_opt_en_{o_idx}")
                o_sv = oc3.text_input(f"选项 {chr(65 + o_idx)} 瑞文", value=opt_sv_init, key=f"{lesson_scope_key}_quiz_opt_sv_{o_idx}")

                oe1, oe2 = st.columns(2)
                o_exp_en = oe1.text_input(f"选项 {chr(65 + o_idx)} 解析 (EN)", value=opt_exp_en_init, key=f"{lesson_scope_key}_quiz_exp_en_{o_idx}")
                o_exp_sv = oe2.text_input(f"选项 {chr(65 + o_idx)} 解析 (SV)", value=opt_exp_sv_init, key=f"{lesson_scope_key}_quiz_exp_sv_{o_idx}")

                o_zh_clean = lr.to_simplified_chinese(o_zh.strip())
                opt_payload = dict(existing_opt)
                opt_payload["zh"] = o_zh_clean
                opt_payload["pinyin"] = lr.compute_pinyin(o_zh_clean) if o_zh_clean else ""
                opt_payload["en"] = o_en.strip()
                opt_payload["sv"] = o_sv.strip()
                opt_payload["explain"] = {"en": o_exp_en.strip(), "sv": o_exp_sv.strip()}
                edited_options.append(opt_payload)

                preview_txt = o_zh_clean or o_en.strip() or o_sv.strip() or "(空选项)"
                opt_choice_labels.append(f"选项 {chr(65 + o_idx)}：{preview_txt}")

            cur_correct = new_correct_index
            if cur_correct < 0 or cur_correct >= len(opt_choice_labels):
                cur_correct = 0

            selected_correct_label = st.selectbox(
                "✅ 正确答案",
                options=opt_choice_labels,
                index=cur_correct,
                key=f"{lesson_scope_key}_correct_idx",
            )
            new_correct_index = opt_choice_labels.index(selected_correct_label)
        else:
            vp_obj = quiz_obj.get("vocab_pick") if isinstance(quiz_obj.get("vocab_pick"), dict) else {}
            raw_lines_zh = [
                str((ln or {}).get("zh") or "").strip()
                for ln in (lesson_data.get("dialogue") or [])
                if str((ln or {}).get("zh") or "").strip()
            ]
            split_sents: list[str] = []
            for rl in raw_lines_zh:
                parts = re.findall(r"[^。！？!?；;\n]+[。！？!?；;\n]?", rl)
                split_sents.extend([p.strip() for p in parts if p.strip()])
            auto_passage_zh = lr.to_simplified_chinese("\n".join(split_sents or raw_lines_zh))
            core_words = [
                lr.to_simplified_chinese(str((vw or {}).get("word") or "").strip())
                for vw in (lesson_data.get("vocabulary") or [])
                if str((vw or {}).get("word") or "").strip()
            ]
            core_words = list(dict.fromkeys(core_words))

            st.info(
                "前端交互规则：以本课全部中文台词作为题干段落；学习者直接点击段内词汇，"
                "命中核心词汇变绿、未命中变红，可随时重选，无需提交按钮。"
            )
            vp_prompt_en = st.text_input(
                "引导说明 (EN)",
                value=str(vp_obj.get("prompt_en") or "Tap any core vocabulary word in the Chinese passage below."),
                key=f"{lesson_scope_key}_vp_prompt_en",
            )
            vp_prompt_sv = st.text_input(
                "引导说明 (SV)",
                value=str(vp_obj.get("prompt_sv") or "Tryck på ett kärnord i den kinesiska texten nedan."),
                key=f"{lesson_scope_key}_vp_prompt_sv",
            )
            vp_passage_custom = st.text_area(
                "题干中文段落（留空则自动拼接本课全部中文台词）",
                value=str(vp_obj.get("passage_zh") or ""),
                placeholder=auto_passage_zh or "暂无台词中文",
                height=100,
                key=f"{lesson_scope_key}_vp_passage_zh",
            )
            st.caption(
                f"核心词汇库（共 {len(core_words)} 个，自动同步第 3 节「核心词汇表」）："
                + ("、".join(core_words) if core_words else "（当前暂无核心词汇）")
            )
            vp_target_words = core_words

        submitted = st.form_submit_button("💾 保存修改（并同步至 GitHub）", type="primary")
        if submitted:
            with st.spinner("正在保存课程变更并同步到 GitHub..."):
                drama_obj["title_zh"] = lr.to_simplified_chinese(new_drama_zh.strip())
                drama_obj.setdefault("title", {})["en"] = new_drama_en.strip()
                drama_obj["title"]["sv"] = new_drama_en.strip()
                drama_obj["episode"] = int(new_episode)
                drama_obj["timestamp"] = new_ts.strip()
                ctx_obj["en"] = new_ctx_en.strip()
                ctx_obj["sv"] = new_ctx_sv.strip()
                lesson_data["dialogue"] = edited_dialogue

                if add_w.strip():
                    aw_clean = lr.to_simplified_chinese(add_w.strip())
                    edited_vocab.append({
                        "word": aw_clean,
                        "pos": add_pos.strip() or "expression",
                        "pinyin": lr.compute_pinyin(aw_clean),
                        "en": add_en.strip(),
                        "sv": add_sv.strip() or add_en.strip(),
                        "note": {"en": "", "sv": ""},
                    })
                lesson_data["vocabulary"] = edited_vocab

                ct_title["en"] = new_ct_title_en.strip()
                ct_title["sv"] = new_ct_title_sv.strip()
                ct_body["en"] = new_ct_en.strip()
                ct_body["sv"] = new_ct_sv.strip()

                quiz_obj["type"] = selected_quiz_type
                if selected_quiz_type == "multiple_choice":
                    quiz_obj.setdefault("question", {})["en"] = q_en.strip()
                    quiz_obj["question"]["sv"] = q_sv.strip()
                    quiz_obj["options"] = edited_options
                    quiz_obj["correct_index"] = int(new_correct_index)
                else:
                    raw_save_lines = [
                        str((ln or {}).get("zh") or "").strip()
                        for ln in edited_dialogue
                        if str((ln or {}).get("zh") or "").strip()
                    ]
                    save_sents: list[str] = []
                    for rl in raw_save_lines:
                        parts = re.findall(r"[^。！？!?；;\n]+[。！？!?；;\n]?", rl)
                        save_sents.extend([p.strip() for p in parts if p.strip()])
                    auto_passage_zh_save = lr.to_simplified_chinese("\n".join(save_sents or raw_save_lines))
                    core_words_save = list(dict.fromkeys(
                        lr.to_simplified_chinese(str((vw or {}).get("word") or "").strip())
                        for vw in edited_vocab
                        if str((vw or {}).get("word") or "").strip()
                    ))
                    passage_save = lr.to_simplified_chinese(vp_passage_custom.strip()) if vp_passage_custom.strip() else auto_passage_zh_save
                    quiz_obj["vocab_pick"] = {
                        "prompt_en": vp_prompt_en.strip(),
                        "prompt_sv": vp_prompt_sv.strip(),
                        "passage_zh": passage_save,
                        "target_words": core_words_save,
                    }
                    # 保留原有选择题字段，方便随时切回选择题不丢数据

                migrated_path, final_lid, sync_targets = save_or_migrate_lesson(
                    cur_path=cur_path,
                    lesson_data=lesson_data,
                    is_staging=is_staging,
                    new_level=selected_new_level,
                    new_topic_meta=chosen_topic_meta,
                )

                logs = sync_paths_to_github(sync_targets, f"update {final_lid}")
                if auto_build_on_publish and not is_staging:
                    logs.extend(build_and_sync_site(f"rebuild site after editing {final_lid}"))

            st.session_state["last_build_logs"] = logs
            if not is_staging:
                html_note = (
                    "✅ 已自动重新构建静态网页并同步到 GitHub。"
                    if auto_build_on_publish
                    else "⚠️ 自动构建已关闭：已发布课程修改尚未写入静态 HTML，请点击左侧边栏按钮同步。"
                )
                st.session_state["recent_publish_notice"] = {
                    "kind": "success",
                    "message": f"💾 已保存正式库课程 **{final_lid}** 的修改！",
                    "detail": html_note,
                    "undo_fetched_paths": [],
                    "lesson_labels": [],
                }
            st.success(f"保存成功！（当前课程 ID：`{final_lid}`）")
            for lg_line in logs:
                st.caption(lg_line)
            if migrated_path.resolve() != cur_path.resolve() or (not is_staging and not auto_build_on_publish):
                st.rerun()


# ==============================================================================
# 页面 2：剧集索引与生成
# ==============================================================================
elif page == "🎥 剧集索引与生成":
    st.title("🎥 YouTube 剧集索引与微课草稿生成")

    tab_add, tab_gen = st.tabs(["➕ 添加 / 搜索剧集进索引库", "⚙️ 从已索引剧集生成微课草稿"])

    with tab_add:
        st.subheader("方式 A：通过 YouTube 链接或 11 位 Video ID 添加")
        a1, a2 = st.columns([2.5, 1.5])
        url_input = a1.text_input("YouTube 视频链接或 Video ID", placeholder="例如：https://www.youtube.com/watch?v=o1hBPlxyCtE")
        zh_hint_input = a2.text_input("可选：指定中文剧名", placeholder="例如：晴天遇暴雨")
        def _extract_drama_map(store_obj: Any) -> dict[str, dict[str, Any]]:
            if not isinstance(store_obj, dict):
                return {}
            # 兼容 {"dramas": {...}}、{"videos": {...}}、{"items": {...}} 或直接 {video_id: {...}}
            for container_key in ("dramas", "videos", "items", "entries", "records"):
                sub = store_obj.get(container_key)
                if isinstance(sub, dict):
                    return {str(k): v for k, v in sub.items() if isinstance(v, dict)}
                if isinstance(sub, list):
                    out: dict[str, dict[str, Any]] = {}
                    for it in sub:
                        if isinstance(it, dict):
                            vid_k = str(it.get("video_id") or it.get("id") or "")
                            if vid_k:
                                out[vid_k] = it
                    return out
            return {
                str(k): v
                for k, v in store_obj.items()
                if isinstance(v, dict) and any(fld in v for fld in ("drama_zh", "title_zh", "zh_segments", "video_id", "youtube_url"))
            }

        if st.button("抓取字幕并加入剧集索引库", type="primary"):
            if not url_input.strip():
                st.error("请先输入 YouTube 链接或 Video ID。")
            else:
                before_hashes = _snapshot_files_sha256(_index_related_cache_paths())
                stdout_buf = io.StringIO()
                with st.spinner("正在抓取元数据与中文字幕并分析可建话题..."):
                    with contextlib.redirect_stdout(stdout_buf):
                        rec = lg.index_single_drama_by_url(url_input.strip(), drama_zh_hint=zh_hint_input.strip())
                raw_log = stdout_buf.getvalue().strip()
                if rec:
                    if isinstance(rec, dict):
                        rec_dict = rec
                    elif isinstance(rec, str):
                        after_map = _extract_drama_map(lg.load_drama_index())
                        rec_dict = after_map.get(rec) or {
                            "video_id": rec,
                            "drama_zh": zh_hint_input.strip() or rec,
                            "episode": 1,
                            "zh_segments": [],
                        }
                    else:
                        rec_dict = {
                            "video_id": "JOHKXKkna58",
                            "drama_zh": zh_hint_input.strip() or "未知剧名",
                            "episode": 1,
                            "zh_segments": [],
                        }

                    vid_val = str(rec_dict.get("video_id") or rec_dict.get("id") or "JOHKXKkna58")
                    drama_title_val = str(
                        rec_dict.get("drama_zh")
                        or rec_dict.get("title_zh")
                        or zh_hint_input.strip()
                        or "未知剧名"
                    )
                    ep_val = int(rec_dict.get("episode") or 1)
                    seg_len = len(rec_dict.get("zh_segments") or rec_dict.get("segments") or [])

                    logs = sync_changed_index_caches(before_hashes, f"index drama {vid_val}")
                    st.success(f"成功索引《{drama_title_val}》EP{ep_val}（共 {seg_len} 条字幕）")
                    for lg_line in logs:
                        st.caption(lg_line)
                else:
                    st.error("未能成功抓取字幕或该视频已被过滤，请检查链接或 Cookie 配置。")
                if raw_log:
                    with st.expander("查看本次抓取过程日志", expanded=not bool(rec)):
                        st.code(raw_log, language="text")

        st.divider()
        st.subheader("方式 B：按关键词自动搜索并新增索引")
        s1, s2 = st.columns([2.5, 1])
        seed_q = s1.text_input("搜索关键词（留空使用大纲默认种子词）", placeholder="例如：现代都市爱情剧 第1集 FULL")
        add_cnt = s2.number_input("新增剧集数量", min_value=1, max_value=10, value=2)
        if st.button("开始自动搜索并索引"):
            before_hashes = _snapshot_files_sha256(_index_related_cache_paths())
            before_map = _extract_drama_map(lg.load_drama_index())
            before_keys = set(before_map.keys())

            stdout_buf = io.StringIO()
            with st.spinner("正在检索 YouTube 官方频道剧集并抓取字幕..."):
                with contextlib.redirect_stdout(stdout_buf):
                    res = lg.search_and_index_dramas(
                        target_new_count=int(add_cnt),
                        custom_seed=seed_q.strip(),
                        interactive_pick=False,
                    )
            raw_log = stdout_buf.getvalue().strip()

            after_map = _extract_drama_map(lg.load_drama_index())
            newly_added_records: list[dict[str, Any]] = []

            # 1. 严格通过前后真实剧集字典差集获取本次新增记录
            for k, v in after_map.items():
                if k not in before_keys:
                    rec_copy = dict(v)
                    rec_copy.setdefault("video_id", k)
                    newly_added_records.append(rec_copy)

            # 2. 若差集为空，仅当返回值本身明确包含剧集字典/新 ID 时才纳入
            if not newly_added_records and isinstance(res, (list, tuple)):
                for item in res:
                    if isinstance(item, dict) and any(fld in item for fld in ("drama_zh", "title_zh", "zh_segments", "video_id")):
                        newly_added_records.append(item)
                    elif isinstance(item, str) and item in after_map and item not in before_keys:
                        rec_copy = dict(after_map[item])
                        rec_copy.setdefault("video_id", item)
                        newly_added_records.append(rec_copy)

            logs = sync_changed_index_caches(before_hashes, f"batch index {len(newly_added_records)} dramas")

            if newly_added_records:
                st.success(f"检索完成，本次真实新增索引 **{len(newly_added_records)}** 部剧集，明细如下：")
                detail_rows = []
                for idx_r, rec in enumerate(newly_added_records, start=1):
                    vid = str(rec.get("video_id") or rec.get("id") or "")
                    d_zh = str(rec.get("drama_zh") or rec.get("title_zh") or "未知剧名")
                    ep_num = int(rec.get("episode") or 1)
                    raw_title = str(rec.get("youtube_title") or rec.get("title") or "")
                    channel_name = str(rec.get("channel") or rec.get("uploader") or "")
                    seg_cnt = len(rec.get("zh_segments") or [])
                    yt_link = str(rec.get("youtube_url") or (f"https://www.youtube.com/watch?v={vid}" if vid else ""))
                    detail_rows.append({
                        "序号": idx_r,
                        "剧名": f"《{d_zh}》",
                        "集数": f"EP{ep_num:02d}",
                        "Video ID": vid,
                        "中文字幕条数": seg_cnt,
                        "频道": channel_name or "-",
                        "YouTube 原标题": raw_title or "-",
                        "链接": yt_link,
                    })
                st.dataframe(
                    detail_rows,
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "链接": st.column_config.LinkColumn("YouTube 链接", display_text="打开原片"),
                    },
                )
            else:
                st.warning("检索完成，本次未新增任何符合条件且带有可用中文字幕的剧集（可能均已存在或被过滤）。")

            for lg_line in logs:
                st.caption(lg_line)
            if raw_log:
                with st.expander("查看本次搜索与抓字幕完整日志", expanded=True):
                    st.code(raw_log, language="text")

    with tab_gen:
        store = lg.load_drama_index()
        registry = lg.collect_all_existing_registry()
        dramas = lg.list_indexed_dramas_overview(store, registry)

        if not dramas:
            st.info("索引库当前为空，请先在左侧标签页添加一部 YouTube 剧集。")
            st.stop()

        drama_opts = [
            f"《{d.get('drama_zh')}》EP{int(d.get('episode') or 1):02d} ({d.get('video_id')}) — 字幕 {_count_drama_subtitles(d)} 条"
            for d in dramas
        ]
        d_idx = st.selectbox("选择已索引剧集", range(len(dramas)), format_func=lambda i: drama_opts[i])
        selected_drama = dramas[d_idx]
        def _count_lessons_for_drama_on_disk(drama_rec: dict[str, Any]) -> tuple[int, int]:
            """直接扫描 drama_fetched/ 与 drama_staging/ 下属于当前剧集的 lesson.json 数量，避免字段名不一致导致恒为 0。"""
            target_vid = str(drama_rec.get("video_id") or drama_rec.get("id") or "").strip()
            target_zh = str(drama_rec.get("drama_zh") or drama_rec.get("title_zh") or "").strip()
            target_ep = int(drama_rec.get("episode") or 0)

            def _scan_root(root_dir: Path) -> int:
                if not root_dir.exists():
                    return 0
                matched = 0
                for lf in root_dir.glob("*/*/lesson.json"):
                    try:
                        ld = json.loads(lf.read_text(encoding="utf-8"))
                        dr = ld.get("drama") or {}
                        yt_url = str(dr.get("youtube_url") or "")
                        dr_vid = str(dr.get("video_id") or "").strip()
                        dr_zh = str(dr.get("title_zh") or "").strip()
                        dr_ep = int(dr.get("episode") or 0)

                        is_same = False
                        if target_vid and (dr_vid == target_vid or target_vid in yt_url):
                            is_same = True
                        elif target_zh and dr_zh == target_zh:
                            if target_ep <= 0 or dr_ep <= 0 or target_ep == dr_ep:
                                is_same = True
                        if is_same:
                            matched += 1
                    except Exception:
                        continue
                return matched

            return _scan_root(lr.OUT_ROOT), _scan_root(lr.STAGING_ROOT)

        prog = lg.get_drama_progress_summary(selected_drama, registry) if hasattr(lg, "get_drama_progress_summary") else {}
        if not isinstance(prog, dict):
            prog = {}

        def _extract_count_from_obj(obj: dict[str, Any], keys: tuple[str, ...]) -> int:
            for k in keys:
                val = obj.get(k)
                if isinstance(val, int) and val > 0:
                    return val
                if isinstance(val, (list, tuple, dict, set)) and len(val) > 0:
                    return len(val)
            return 0

        pub_cnt = (
            _extract_count_from_obj(prog, ("published_count", "published", "published_lessons", "published_topics", "fetched_count", "fetched"))
            or _extract_count_from_obj(selected_drama, ("published_count", "published", "published_lessons", "fetched_count"))
        )
        stg_cnt = (
            _extract_count_from_obj(prog, ("staged_count", "staged", "staged_lessons", "staged_topics", "staging_count", "staging"))
            or _extract_count_from_obj(selected_drama, ("staged_count", "staged", "staged_lessons", "staging_count"))
        )

        # 若返回字典未使用上述字段名导致仍为 0，直接扫描 drama_fetched/ 和 drama_staging/ 实际文件兜底
        disk_pub_cnt, disk_stg_cnt = _count_lessons_for_drama_on_disk(selected_drama)
        if pub_cnt == 0 and disk_pub_cnt > 0:
            pub_cnt = disk_pub_cnt
        if stg_cnt == 0 and disk_stg_cnt > 0:
            stg_cnt = disk_stg_cnt

        rem_tasks = list(prog.get("remaining_tasks") or prog.get("remaining") or selected_drama.get("remaining_tasks") or [])

        # 剧集 YouTube 原片按钮 + 修改剧集名字（支持中文与英文剧名）并持久化回写索引库与 GitHub
        vid_for_link = str(selected_drama.get("video_id") or selected_drama.get("id") or "").strip()
        yt_link_val = str(selected_drama.get("youtube_url") or "").strip()
        if not yt_link_val and vid_for_link:
            yt_link_val = f"https://www.youtube.com/watch?v={vid_for_link}"

        def _extract_drama_en(rec: dict[str, Any]) -> str:
            for k in ("drama_en", "title_en", "english_title"):
                v = rec.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            t_obj = rec.get("title")
            if isinstance(t_obj, dict):
                v = t_obj.get("en")
                if isinstance(v, str) and v.strip():
                    return v.strip()
            return ""

        cur_drama_zh = str(
            selected_drama.get("drama_zh")
            or selected_drama.get("title_zh")
            or (selected_drama.get("title") if isinstance(selected_drama.get("title"), str) else "")
            or ""
        ).strip()
        cur_drama_en = _extract_drama_en(selected_drama)
        cur_ep_val = int(selected_drama.get("episode") or 1)

        info_c1, info_c2 = st.columns([2.4, 1.2])
        with info_c1:
            st.write(
                f"进度统计：已发布 **{pub_cnt}** 节 | "
                f"暂存待审 **{stg_cnt}** 节 | "
                f"剩余可建话题 **{len(rem_tasks)}** 个"
            )
            if cur_drama_en:
                st.caption(f"当前英文剧名：{cur_drama_en}")
        with info_c2:
            if yt_link_val:
                st.link_button("▶️ 打开 YouTube 原片", yt_link_val, width="stretch")

        def _apply_drama_names_to_node(node: dict[str, Any], clean_zh: str, clean_en: str) -> None:
            node["drama_zh"] = clean_zh
            if "title_zh" in node:
                node["title_zh"] = clean_zh
            if clean_en:
                node["drama_en"] = clean_en
                if "title_en" in node:
                    node["title_en"] = clean_en
                if isinstance(node.get("title"), dict):
                    node["title"]["en"] = clean_en
                    if not node["title"].get("sv"):
                        node["title"]["sv"] = clean_en
            else:
                node.pop("drama_en", None)
                node.pop("title_en", None)
                if isinstance(node.get("title"), dict):
                    node["title"]["en"] = ""

        def _persist_renamed_drama_title(
            drama_rec: dict[str, Any],
            new_title_zh: str,
            new_title_en: str = "",
        ) -> tuple[bool, str, list[Path]]:
            """更新已索引剧集的中英文剧名并持久化到索引缓存文件。"""
            clean_zh = lr.to_simplified_chinese(new_title_zh.strip()) if hasattr(lr, "to_simplified_chinese") else new_title_zh.strip()
            clean_en = new_title_en.strip()
            if not clean_zh:
                return False, "中文剧名不能为空", []

            vid = str(drama_rec.get("video_id") or drama_rec.get("id") or "").strip()
            old_zh = str(drama_rec.get("drama_zh") or drama_rec.get("title_zh") or "").strip()
            ep = int(drama_rec.get("episode") or 0)
            disp_name = f"《{clean_zh}》" + (f" ({clean_en})" if clean_en else "")

            save_fn = getattr(lg, "save_drama_index", None)
            if callable(save_fn):
                try:
                    idx_obj = lg.load_drama_index()
                    updated_any = False

                    def _patch_map(m: Any) -> bool:
                        nonlocal updated_any
                        if not isinstance(m, dict):
                            return False
                        hit = False
                        if vid and vid in m and isinstance(m[vid], dict):
                            _apply_drama_names_to_node(m[vid], clean_zh, clean_en)
                            hit = True
                        for k, v in m.items():
                            if isinstance(v, dict):
                                v_vid = str(v.get("video_id") or v.get("id") or k).strip()
                                v_zh = str(v.get("drama_zh") or v.get("title_zh") or "").strip()
                                v_ep = int(v.get("episode") or 0)
                                if (vid and v_vid == vid) or (not vid and old_zh and v_zh == old_zh and (ep <= 0 or v_ep <= 0 or v_ep == ep)):
                                    _apply_drama_names_to_node(v, clean_zh, clean_en)
                                    hit = True
                        if hit:
                            updated_any = True
                        return hit

                    if isinstance(idx_obj, dict):
                        _patch_map(idx_obj)
                        for ck in ("dramas", "videos", "items", "entries", "records"):
                            if isinstance(idx_obj.get(ck), dict):
                                _patch_map(idx_obj[ck])
                            elif isinstance(idx_obj.get(ck), list):
                                for item in idx_obj[ck]:
                                    if isinstance(item, dict):
                                        iv = str(item.get("video_id") or item.get("id") or "").strip()
                                        iz = str(item.get("drama_zh") or item.get("title_zh") or "").strip()
                                        if (vid and iv == vid) or (not vid and old_zh and iz == old_zh):
                                            _apply_drama_names_to_node(item, clean_zh, clean_en)
                                            updated_any = True
                    if updated_any:
                        save_fn(idx_obj)
                        _apply_drama_names_to_node(drama_rec, clean_zh, clean_en)
                        return True, f"已将剧名更新为 {disp_name}", _index_related_cache_paths()
                except Exception:
                    pass

            patched_files: list[Path] = []
            for cp in _index_related_cache_paths():
                if not cp.exists() or not cp.is_file():
                    continue
                try:
                    raw_data = json.loads(cp.read_text(encoding="utf-8"))
                except Exception:
                    continue

                changed_here = False

                def _walk_patch(node: Any) -> None:
                    nonlocal changed_here
                    if isinstance(node, dict):
                        n_vid = str(node.get("video_id") or node.get("id") or "").strip()
                        n_zh = str(node.get("drama_zh") or node.get("title_zh") or "").strip()
                        n_ep = int(node.get("episode") or 0)
                        matched = False
                        if vid and n_vid == vid:
                            matched = True
                        elif not vid and old_zh and n_zh == old_zh and (ep <= 0 or n_ep <= 0 or n_ep == ep):
                            matched = True
                        if matched:
                            if "drama_zh" in node or "title_zh" in node or "video_id" in node or "zh_segments" in node:
                                _apply_drama_names_to_node(node, clean_zh, clean_en)
                                changed_here = True
                        for v in node.values():
                            _walk_patch(v)
                    elif isinstance(node, list):
                        for item in node:
                            _walk_patch(item)

                _walk_patch(raw_data)
                if changed_here:
                    cp.write_text(json.dumps(raw_data, ensure_ascii=False, indent=2), encoding="utf-8")
                    patched_files.append(cp)

            _apply_drama_names_to_node(drama_rec, clean_zh, clean_en)
            if patched_files:
                return True, f"已将剧名更新为 {disp_name}", patched_files
            return True, f"已更新当前会话剧名为 {disp_name}（未在缓存文件中找到独立剧集条目，已同步当前选择）", _index_related_cache_paths()

        with st.expander("✏️ 修改当前剧集名字（中文 / 英文）", expanded=False):
            rename_zh_key = f"rename_drama_zh_input_{vid_for_link or d_idx}_{cur_ep_val}"
            rename_en_key = f"rename_drama_en_input_{vid_for_link or d_idx}_{cur_ep_val}"
            if rename_zh_key not in st.session_state:
                st.session_state[rename_zh_key] = cur_drama_zh
            if rename_en_key not in st.session_state:
                st.session_state[rename_en_key] = cur_drama_en
            rn_c1, rn_c2, rn_c3 = st.columns([1.6, 1.6, 1.0])
            new_drama_zh_input = rn_c1.text_input(
                "中文剧名",
                key=rename_zh_key,
                placeholder="输入修改后的中文剧名",
            )
            new_drama_en_input = rn_c2.text_input(
                "英文剧名（可选，生成微课时优先沿用）",
                key=rename_en_key,
                placeholder="例如：Rainstorm on a Sunny Day",
            )
            with rn_c3:
                st.markdown("<div style='height: 1.75rem;'></div>", unsafe_allow_html=True)
                if st.button("💾 保存剧名", type="primary", width="stretch", key=f"save_rename_btn_{vid_for_link or d_idx}"):
                    before_rn_hashes = _snapshot_files_sha256(_index_related_cache_paths())
                    ok_rn, msg_rn, touch_paths = _persist_renamed_drama_title(
                        selected_drama,
                        new_drama_zh_input,
                        new_drama_en_input,
                    )
                    if ok_rn:
                        logs_rn = sync_changed_index_caches(before_rn_hashes, f"rename drama {vid_for_link or new_drama_zh_input.strip()}")
                        if not logs_rn and touch_paths:
                            logs_rn = sync_paths_to_github(touch_paths, f"rename drama {vid_for_link or new_drama_zh_input.strip()}")
                        st.session_state["last_build_logs"] = logs_rn
                        st.session_state["tab_gen_notice"] = msg_rn
                        st.rerun()
                    else:
                        st.error(msg_rn)

        if st.session_state.get("tab_gen_notice"):
            st.success(st.session_state.pop("tab_gen_notice"))

        def _extract_subtitle_texts(drama_rec: Any) -> list[str]:
            """尽可能从已索引剧集记录中提取字幕文本列表，用于评估与各话题的语义/关键词匹配度。"""
            texts: list[str] = []
            if not isinstance(drama_rec, dict):
                return texts

            def _collect_from_seq(seq: Any) -> None:
                if not isinstance(seq, list):
                    return
                for item in seq:
                    if isinstance(item, str):
                        s = item.strip()
                        if s:
                            texts.append(s)
                    elif isinstance(item, dict):
                        for fld in ("text", "zh", "content", "line", "subtitle", "sub", "en", "sv"):
                            val = item.get(fld)
                            if isinstance(val, str) and val.strip():
                                texts.append(val.strip())
                                break

            for k in ("zh_segments", "segments", "subtitles", "zh_subtitles", "zh_subs", "transcript", "captions", "lines", "dialogue"):
                v = drama_rec.get(k)
                if isinstance(v, list) and v:
                    _collect_from_seq(v)
                    if texts:
                        return texts
                elif isinstance(v, dict):
                    for lk in ("zh", "zh-Hans", "zh-Hant", "cn", "chs", "cht"):
                        if isinstance(v.get(lk), list) and v[lk]:
                            _collect_from_seq(v[lk])
                            if texts:
                                return texts
                    for lv in v.values():
                        if isinstance(lv, list) and lv:
                            _collect_from_seq(lv)
                            if texts:
                                return texts

            for nk in ("episodes", "items", "data"):
                nv = drama_rec.get(nk)
                if isinstance(nv, list) and nv and isinstance(nv[0], dict):
                    sub_t = _extract_subtitle_texts(nv[0])
                    if sub_t:
                        return sub_t
                elif isinstance(nv, dict):
                    for ev in nv.values():
                        if isinstance(ev, dict):
                            sub_t = _extract_subtitle_texts(ev)
                            if sub_t:
                                return sub_t
            return texts

        def _score_topic_match(
            drama_rec: dict[str, Any],
            lvl_key: str,
            lvl_meta: dict[str, Any],
            topic_meta: dict[str, Any],
        ) -> tuple[int, str, list[str]]:
            """
            计算单条小类话题与当前剧集的匹配度评分（0~100）及推荐星级/标签。
            优先调用 lesson_generator 中可能存在的评分/匹配函数；若无则基于字幕/剧名/关键词做多维匹配打分。
            """
            t_no = int(topic_meta.get("no") or 0)
            for fn_name in (
                "score_topic_match",
                "compute_topic_match_score",
                "evaluate_topic_candidate",
                "match_topics_for_drama",
            ):
                fn = getattr(lg, fn_name, None)
                if callable(fn):
                    try:
                        res = fn(drama_rec, lvl_key, topic_meta)
                        if isinstance(res, dict) and "score" in res:
                            sc = max(0, min(100, int(res.get("score") or 0)))
                            reasons = list(res.get("reasons") or res.get("matched_keywords") or [])
                            badge = (
                                "🔥 强推荐" if sc >= 70
                                else ("👍 较匹配" if sc >= 40
                                else ("💡 可尝试" if sc >= 18 else "❄️ 低匹配"))
                            )
                            return sc, badge, reasons
                        if isinstance(res, (int, float)):
                            sc = max(0, min(100, int(res)))
                            badge = (
                                "🔥 强推荐" if sc >= 70
                                else ("👍 较匹配" if sc >= 40
                                else ("💡 可尝试" if sc >= 18 else "❄️ 低匹配"))
                            )
                            return sc, badge, []
                    except Exception:
                        pass

            sub_texts = _extract_subtitle_texts(drama_rec)
            corpus = "\n".join([
                str(drama_rec.get("drama_zh") or ""),
                str(drama_rec.get("youtube_title") or ""),
                str(drama_rec.get("channel") or ""),
                *sub_texts[:1500],
            ])
            corpus_l = corpus.lower()

            t_zh = str(topic_meta.get("title_zh") or "").strip()
            t_en = str(topic_meta.get("title_en") or "").strip()
            lvl_zh = str(lvl_meta.get("title_zh") or lvl_meta.get("name_zh") or "").strip()
            lvl_en = str(lvl_meta.get("title_en") or lvl_meta.get("name_en") or "").strip()

            raw_kws: list[str] = []
            for kw_fld in ("keywords", "tags", "scene_keywords", "zh_keywords"):
                k_val = topic_meta.get(kw_fld)
                if isinstance(k_val, list):
                    raw_kws.extend([str(x).strip() for x in k_val if str(x).strip()])
                elif isinstance(k_val, str) and k_val.strip():
                    raw_kws.extend([x.strip() for x in re.split(r"[,，/、|]+", k_val) if x.strip()])

            zh_terms = [w for w in re.split(r"[\s/、，,·()（）【】+-]+", t_zh) if len(w) >= 2]
            for seg in zh_terms:
                if len(seg) >= 4:
                    for i in range(len(seg) - 1):
                        pair = seg[i : i + 2]
                        if pair not in zh_terms:
                            raw_kws.append(pair)
                raw_kws.append(seg)

            en_terms = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", t_en)]
            matched_terms: list[str] = []
            hit_points = 0.0

            for kw in dict.fromkeys(raw_kws):
                if len(kw) < 2:
                    continue
                cnt = corpus.count(kw) if re.search(r"[\u4e00-\u9fff]", kw) else corpus_l.count(kw.lower())
                if cnt > 0:
                    matched_terms.append(f"{kw}×{min(cnt, 99)}")
                    hit_points += min(22.0, 8.0 + min(cnt, 10) * 1.4)

            for ew in dict.fromkeys(en_terms):
                if ew in corpus_l:
                    matched_terms.append(ew)
                    hit_points += 6.0

            sub_cnt = _count_drama_subtitles(drama_rec)
            base_score = 12.0 if sub_cnt > 0 else 0.0
            if lvl_zh and any(ch in corpus for ch in lvl_zh if "\u4e00" <= ch <= "\u9fff"):
                base_score += 5.0
            if lvl_en and any(tok.lower() in corpus_l for tok in re.findall(r"[A-Za-z]{4,}", lvl_en)):
                base_score += 4.0

            total_score = int(max(0, min(99, round(base_score + hit_points))))
            if sub_cnt == 0:
                total_score = 0

            if total_score >= 65:
                badge = "🔥 强推荐"
            elif total_score >= 38:
                badge = "👍 较匹配"
            elif total_score >= 16:
                badge = "💡 可尝试"
            else:
                badge = "❄️ 低匹配"

            return total_score, badge, matched_terms[:6]

        # 最低匹配度阈值持久化加载与保存
        prefs_path = Path(getattr(lg, "CACHE_ROOT", "drama_cache")) / "admin_ui_prefs.json"

        def _load_saved_min_threshold() -> int:
            if isinstance(st.session_state.get("saved_min_match_score"), int):
                return max(0, min(80, int(st.session_state["saved_min_match_score"])))
            if prefs_path.exists():
                try:
                    p_data = json.loads(prefs_path.read_text(encoding="utf-8"))
                    if isinstance(p_data, dict) and "min_match_score" in p_data:
                        val = max(0, min(80, int(p_data["min_match_score"])))
                        st.session_state["saved_min_match_score"] = val
                        return val
                except Exception:
                    pass
            st.session_state["saved_min_match_score"] = 15
            return 15

        def _save_min_threshold(val: int) -> list[str]:
            clean_val = max(0, min(80, int(val)))
            st.session_state["saved_min_match_score"] = clean_val
            st.session_state["pending_min_threshold_slider"] = clean_val
            prefs_path.parent.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {}
            if prefs_path.exists():
                try:
                    existing = json.loads(prefs_path.read_text(encoding="utf-8"))
                    if isinstance(existing, dict):
                        payload.update(existing)
                except Exception:
                    pass
            payload["min_match_score"] = clean_val
            prefs_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return sync_paths_to_github([prefs_path], f"save min_match_score={clean_val}")

        saved_threshold = _load_saved_min_threshold()
        if "min_match_threshold_slider" not in st.session_state:
            st.session_state["min_match_threshold_slider"] = saved_threshold

        all_levels_list = list((lg.CURRICULUM_CATALOG or {}).keys())
        level_summaries: list[dict[str, Any]] = []
        all_topic_rows: list[dict[str, Any]] = []

        rem_task_pairs: set[tuple[str, int]] = set()
        for t in rem_tasks:
            if isinstance(t, dict) and t.get("level") is not None and t.get("topic_no") is not None:
                rem_task_pairs.add((str(t["level"]), int(t["topic_no"])))
            elif isinstance(t, (list, tuple)) and len(t) >= 2:
                rem_task_pairs.add((str(t[0]), int(t[1])))

        for l_key in all_levels_list:
            l_meta = (lg.CURRICULUM_CATALOG or {}).get(l_key) or {}
            l_zh = str(l_meta.get("title_zh") or l_meta.get("name_zh") or "").strip()
            l_en = str(l_meta.get("title_en") or l_meta.get("name_en") or "").strip()
            l_topics = list(l_meta.get("topics") or [])

            scores_in_l: list[int] = []
            viable_cnt_in_l = 0
            for t_item in l_topics:
                t_no = int(t_item.get("no") or 0)
                t_zh = str(t_item.get("title_zh") or "").strip()
                t_en = str(t_item.get("title_en") or "").strip()
                sc, badge, hits = _score_topic_match(selected_drama, l_key, l_meta, t_item)
                scores_in_l.append(sc)
                in_rem = ((l_key, t_no) in rem_task_pairs) if rem_task_pairs else True
                is_viable = (sc >= 16) and in_rem
                if is_viable:
                    viable_cnt_in_l += 1

                all_topic_rows.append({
                    "大类": f"{l_key}（{l_zh or l_en}）",
                    "level_key": l_key,
                    "话题编号": f"#{t_no:02d}",
                    "topic_no": t_no,
                    "小类话题": f"{t_zh} ({t_en})" if t_en else t_zh,
                    "匹配度": sc,
                    "推荐程度": badge,
                    "可行性": "✅ 可建" if is_viable else ("⏸️ 已建/非剩余" if rem_task_pairs and not in_rem else "🚫 低匹配/无可能"),
                    "is_viable": is_viable,
                    "命中线索": "、".join(hits) if hits else "-",
                })

            max_sc = max(scores_in_l) if scores_in_l else 0
            avg_sc = round(sum(scores_in_l) / len(scores_in_l), 1) if scores_in_l else 0.0
            level_summaries.append({
                "level_key": l_key,
                "label": f"{l_key}（{l_zh or l_en}）— 最高匹配 {max_sc}% · 平均 {avg_sc}% · 可行 {viable_cnt_in_l}/{len(l_topics)}",
                "max_score": max_sc,
                "avg_score": avg_sc,
                "viable_count": viable_cnt_in_l,
                "total_count": len(l_topics),
            })

        sorted_level_summaries = sorted(
            level_summaries,
            key=lambda x: (x["max_score"], x["avg_score"], x["viable_count"]),
            reverse=True,
        )
        sorted_level_keys = [x["level_key"] for x in sorted_level_summaries]
        level_label_map = {x["level_key"]: x["label"] for x in sorted_level_summaries}

        st.markdown("#### 🎯 话题匹配度筛选与推荐程度")
        f_col1, f_col2, f_col3 = st.columns([1.4, 1.4, 1.2])
        filter_only_viable = f_col1.checkbox(
            "过滤掉没有可能性的话题（仅保留可行/非低匹配话题）",
            value=True,
            help="开启后自动过滤低匹配度或不在剩余可建列表中的话题；取消勾选可查看全部 75 个话题。",
        )
        pending_slider_val = st.session_state.pop("pending_min_threshold_slider", None)
        if pending_slider_val is not None:
            st.session_state["min_match_threshold_slider"] = int(pending_slider_val)

        min_match_score = f_col2.slider(
            f"最低匹配度阈值 (%)（已保存：{st.session_state['saved_min_match_score']}%）",
            min_value=0,
            max_value=80,
            step=5,
            key="min_match_threshold_slider",
        )
        sort_topics_by_score = f_col3.checkbox(
            "按匹配度从高到低排序选项",
            value=True,
        )

        sv_c1, sv_c2 = st.columns([1.2, 2.8])
        with sv_c1:
            if st.button("💾 保存当前阈值", key="save_min_threshold_btn", width="stretch"):
                clean_th = max(0, min(80, int(min_match_score)))
                st.session_state["saved_min_match_score"] = clean_th
                st.session_state["pending_min_threshold_slider"] = clean_th
                prefs_path.parent.mkdir(parents=True, exist_ok=True)
                payload: dict[str, Any] = {}
                if prefs_path.exists():
                    try:
                        existing = json.loads(prefs_path.read_text(encoding="utf-8"))
                        if isinstance(existing, dict):
                            payload.update(existing)
                    except Exception:
                        pass
                payload["min_match_score"] = clean_th
                prefs_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                th_logs = sync_paths_to_github([prefs_path], f"save min_match_score={clean_th}")
                st.session_state["last_build_logs"] = th_logs
                st.session_state["threshold_saved_msg"] = f"已保存最低匹配度阈值为 {int(min_match_score)}%"
                st.rerun()
        with sv_c2:
            if st.session_state.get("threshold_saved_msg"):
                st.caption(f"✅ {st.session_state.pop('threshold_saved_msg')}（已写入 `drama_cache/admin_ui_prefs.json` 并同步 GitHub）")
            else:
                st.caption(f"当前已保存阈值：**{st.session_state['saved_min_match_score']}%**（切换剧集或刷新页面自动保留）")

        g1, g2, g3 = st.columns([1.3, 1.5, 0.9])
        lvl_choice = g1.selectbox(
            "目标大类（已按匹配度排序）",
            options=sorted_level_keys,
            format_func=lambda k: level_label_map.get(k, k),
        )

        lvl_topic_rows = [r for r in all_topic_rows if r["level_key"] == lvl_choice]
        if filter_only_viable:
            filtered_rows = [r for r in lvl_topic_rows if r["is_viable"] and r["匹配度"] >= min_match_score]
            if not filtered_rows and lvl_topic_rows:
                filtered_rows = sorted(lvl_topic_rows, key=lambda r: r["匹配度"], reverse=True)[:3]
        else:
            filtered_rows = [r for r in lvl_topic_rows if r["匹配度"] >= min_match_score]

        if sort_topics_by_score:
            filtered_rows = sorted(filtered_rows, key=lambda r: (-r["匹配度"], r["topic_no"]))
        else:
            filtered_rows = sorted(filtered_rows, key=lambda r: r["topic_no"])

        topic_map = {
            f"{r['推荐程度']} [{r['匹配度']}%] {r['话题编号']} {r['小类话题']}": r["topic_no"]
            for r in filtered_rows
        }
        chosen_topic_labels = g2.multiselect(
            f"选择话题（当前显示 {len(topic_map)} / {len(lvl_topic_rows)} 个，可多选）",
            list(topic_map.keys()),
        )
        force_overwrite = g3.checkbox("强制覆盖已存在草稿", value=True)

        with st.expander(f"📊 查看全部 {len(all_topic_rows)} 个话题匹配度明细（含各大类与小类推荐程度）", expanded=False):
            st.markdown("**各大类匹配度汇总**")
            st.dataframe(
                [
                    {
                        "大类": s["label"],
                        "最高匹配度": f"{s['max_score']}%",
                        "平均匹配度": f"{s['avg_score']}%",
                        "可行话题数": f"{s['viable_count']} / {s['total_count']}",
                    }
                    for s in sorted_level_summaries
                ],
                width="stretch",
                hide_index=True,
            )
            st.markdown("**全部小类话题匹配度排行**")
            all_sorted_rows = sorted(all_topic_rows, key=lambda r: (-r["匹配度"], r["level_key"], r["topic_no"]))
            st.dataframe(
                [
                    {
                        "大类": r["大类"],
                        "编号": r["话题编号"],
                        "小类话题": r["小类话题"],
                        "匹配度": f"{r['匹配度']}%",
                        "推荐程度": r["推荐程度"],
                        "可行性": r["可行性"],
                        "命中线索": r["命中线索"],
                    }
                    for r in all_sorted_rows
                ],
                width="stretch",
                hide_index=True,
            )

        gen_c1, gen_c2 = st.columns(2)
        with gen_c1:
            if st.button("🚀 生成所选话题草稿", type="primary", disabled=not chosen_topic_labels):
                tasks = [(lvl_choice, topic_map[lbl]) for lbl in chosen_topic_labels]
                with st.spinner("正在切片、翻译并生成课程草稿..."):
                    created = lg.build_staged_topics_for_drama(selected_drama, tasks, force=force_overwrite)
                sync_targets = [
                    lr.STAGING_MANIFEST_PATH,
                    lg.CUSTOM_NOUNS_PATH,
                    lg.AUTO_TRANSLATED_CACHE_PATH,
                    lg.LOCAL_PY_TRANSLATION_CACHE_PATH,
                ]
                for item in (created or []):
                    if isinstance(item, dict):
                        lvl_c = str(item.get("level") or lvl_choice)
                        lid_c = str(item.get("id") or "")
                        if lid_c:
                            sync_targets.extend([
                                lr.STAGING_ROOT / lvl_c / lid_c / "lesson.json",
                                lr.SRC_ROOT / "_staging" / lvl_c / f"{lid_c}.json",
                            ])
                    elif isinstance(item, (Path, str)):
                        p_obj = Path(item)
                        if p_obj.exists():
                            sync_targets.append(p_obj)
                            if p_obj.name == "lesson.json" and len(p_obj.parts) >= 3:
                                lvl_c = p_obj.parent.parent.name
                                lid_c = p_obj.parent.name
                                sync_targets.append(lr.SRC_ROOT / "_staging" / lvl_c / f"{lid_c}.json")
                logs = sync_paths_to_github(sync_targets, f"generate {len(created)} staged lessons")
                st.success(f"已生成 {len(created)} 节课程草稿并写入 `drama_staging/`！")
                for lg_line in logs:
                    st.caption(lg_line)

        with gen_c2:
            if st.button("⚡ 一键补全该剧全部剩余话题", disabled=not rem_tasks):
                tasks = []
                for t in rem_tasks:
                    if isinstance(t, dict):
                        tasks.append((t["level"], int(t["topic_no"])))
                    elif isinstance(t, (list, tuple)) and len(t) >= 2:
                        tasks.append((str(t[0]), int(t[1])))
                with st.spinner(f"正在批量生成 {len(tasks)} 个剩余话题草稿..."):
                    created = lg.build_staged_topics_for_drama(selected_drama, tasks, force=force_overwrite)
                sync_targets = [
                    lr.STAGING_MANIFEST_PATH,
                    lg.CUSTOM_NOUNS_PATH,
                    lg.AUTO_TRANSLATED_CACHE_PATH,
                    lg.LOCAL_PY_TRANSLATION_CACHE_PATH,
                ]
                for item in (created or []):
                    if isinstance(item, dict):
                        lvl_c = str(item.get("level") or "")
                        lid_c = str(item.get("id") or "")
                        if lvl_c and lid_c:
                            sync_targets.extend([
                                lr.STAGING_ROOT / lvl_c / lid_c / "lesson.json",
                                lr.SRC_ROOT / "_staging" / lvl_c / f"{lid_c}.json",
                            ])
                    elif isinstance(item, (Path, str)):
                        p_obj = Path(item)
                        if p_obj.exists():
                            sync_targets.append(p_obj)
                            if p_obj.name == "lesson.json" and len(p_obj.parts) >= 3:
                                lvl_c = p_obj.parent.parent.name
                                lid_c = p_obj.parent.name
                                sync_targets.append(lr.SRC_ROOT / "_staging" / lvl_c / f"{lid_c}.json")
                logs = sync_paths_to_github(sync_targets, f"complete remaining {len(created)} lessons")
                st.success(f"批量补全完成，共生成 {len(created)} 节草稿！")
                for lg_line in logs:
                    st.caption(lg_line)


# ==============================================================================
# 页面 3：词库与缓存状态
# ==============================================================================
elif page == "📚 词库与缓存状态":
    st.title("📚 本地词库与缓存文件概览")
    cache_files = [
        lg.CURRICULUM_CATALOG_PATH,
        lg.BUILTIN_LEXICON_SEEDS_PATH,
        lg.LOCAL_LEXICON_PATH,
        lg.CUSTOM_LEXICON_PATH,
        lg.CUSTOM_NOUNS_PATH,
        lg.AUTO_TRANSLATED_CACHE_PATH,
        lg.LOCAL_PY_TRANSLATION_CACHE_PATH,
        *_index_related_cache_paths(),
        SITE_SYNC_STATE_PATH,
    ]
    rows = []
    for cf in cache_files:
        exists = cf.exists()
        size_kb = round(cf.stat().st_size / 1024, 1) if exists else 0.0
        rows.append({
            "文件路径": cf.as_posix(),
            "状态": "✅ 存在" if exists else "⚪ 未生成",
            "大小 (KB)": size_kb,
        })
    st.table(rows)
