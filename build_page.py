"""
build_page.py
动态读取 drama_fetched/<level>/<lesson_id>/lesson.json 与 manifest.json，
自动发现所有难度级别与剧集，合成缺失音频并生成支持四级双向联动筛选（大类 / 15个小类 / 电视剧 / EP与时间）的交互式 HTML 页面。
"""

import argparse
import asyncio
import json
from pathlib import Path

import os
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request

try:
    import edge_tts
except ImportError:
    edge_tts = None

try:
    from gtts import gTTS as _gTTS
except ImportError:
    _gTTS = None

FETCHED_ROOT = Path("drama_fetched")
OUT_SITE_DIR = Path("site_dist")
AUDIO_CACHE_DIR = Path("audio_cache")

# 内置 5 大级别 × 15 个小类标准目录（用于本地化标题兜底与排序）
TOPIC_CATALOG = {
    "level1": [
        {
            "no": 1,
            "slug": "intro",
            "zh": "初次见面与自我介绍",
            "en": "First Meetings & Self-Introduction"
        },
        {
            "no": 2,
            "slug": "greetings",
            "zh": "打招呼与日常寒暄",
            "en": "Greetings & Daily Small Talk"
        },
        {
            "no": 3,
            "slug": "thanks-sorry",
            "zh": "表达感谢与道歉",
            "en": "Saying Thanks & Apologizing"
        },
        {
            "no": 4,
            "slug": "basic-emotions",
            "zh": "基础情绪表达",
            "en": "Expressing Basic Emotions"
        },
        {
            "no": 5,
            "slug": "ordering-food",
            "zh": "点餐与吃货用语",
            "en": "Ordering Food & Foodie Phrases"
        },
        {
            "no": 6,
            "slug": "milk-tea-coffee",
            "zh": "喝奶茶与咖啡文化",
            "en": "Milk Tea & Coffee Culture"
        },
        {
            "no": 7,
            "slug": "yes-no",
            "zh": "确认与否定",
            "en": "Confirming & Denying"
        },
        {
            "no": 8,
            "slug": "time-dating",
            "zh": "数字、时间与约会",
            "en": "Numbers, Time & Making Plans"
        },
        {
            "no": 9,
            "slug": "titles-relations",
            "zh": "称呼与人物关系",
            "en": "Titles & Relationships"
        },
        {
            "no": 10,
            "slug": "directions",
            "zh": "问路与出行",
            "en": "Asking Directions & Getting Around"
        },
        {
            "no": 11,
            "slug": "shopping",
            "zh": "购物与讨价还价",
            "en": "Shopping & Bargaining"
        },
        {
            "no": 12,
            "slug": "sick-care",
            "zh": "生病与关心他人",
            "en": "Being Sick & Caring for Others"
        },
        {
            "no": 13,
            "slug": "phone-wechat",
            "zh": "打电话与发微信",
            "en": "Phone Calls & WeChat"
        },
        {
            "no": 14,
            "slug": "compliments",
            "zh": "夸奖与赞美",
            "en": "Giving Compliments"
        },
        {
            "no": 15,
            "slug": "goodbye-wishes",
            "zh": "告别与祝福",
            "en": "Goodbyes & Good Wishes"
        }
    ],
    "level2": [
        {
            "no": 1,
            "slug": "weather-outfit",
            "zh": "讨论天气与季节穿搭",
            "en": "Weather & Seasonal Outfits"
        },
        {
            "no": 2,
            "slug": "renting-roommates",
            "zh": "租房、搬家与合租日常",
            "en": "Renting, Moving & Roommate Life"
        },
        {
            "no": 3,
            "slug": "hobbies-weekend",
            "zh": "兴趣爱好与周末计划",
            "en": "Hobbies & Weekend Plans"
        },
        {
            "no": 4,
            "slug": "commute-traffic",
            "zh": "交通出行与堵车吐槽",
            "en": "Commuting & Traffic Complaints"
        },
        {
            "no": 5,
            "slug": "hospital-symptoms",
            "zh": "去医院看病与描述症状",
            "en": "Hospital Visits & Symptoms"
        },
        {
            "no": 6,
            "slug": "delivery-takeout",
            "zh": "网购、快递与外卖文化",
            "en": "Online Shopping, Express & Takeout"
        },
        {
            "no": 7,
            "slug": "looks-makeup",
            "zh": "颜值评价与外貌描写",
            "en": "Appearance, Makeup & Fitness"
        },
        {
            "no": 8,
            "slug": "secret-crush",
            "zh": "暗恋与心动瞬间",
            "en": "Secret Crushes & Heart-Fluttering Moments"
        },
        {
            "no": 9,
            "slug": "confession-dating",
            "zh": "表白与确立关系",
            "en": "Confessing Feelings & Becoming Official"
        },
        {
            "no": 10,
            "slug": "parties-drinking",
            "zh": "朋友聚会与喝酒文化",
            "en": "Parties & Drinking Culture"
        },
        {
            "no": 11,
            "slug": "pets-daily",
            "zh": "宠物日常与萌宠互动",
            "en": "Pets & Cute Animal Interactions"
        },
        {
            "no": 12,
            "slug": "travel-photos",
            "zh": "旅游打卡与拍照修图",
            "en": "Travel Check-ins & Photo Editing"
        },
        {
            "no": 13,
            "slug": "asking-favors",
            "zh": "表达请求与寻求帮助",
            "en": "Making Requests & Asking for Help"
        },
        {
            "no": 14,
            "slug": "comparing-choices",
            "zh": "比较与做选择",
            "en": "Comparing & Making Choices"
        },
        {
            "no": 15,
            "slug": "childhood-memories",
            "zh": "回忆过去与童年趣事",
            "en": "Memories & Childhood Stories"
        }
    ],
    "level3": [
        {
            "no": 1,
            "slug": "job-interview",
            "zh": "求职面试与自我推销",
            "en": "Job Interviews & Self-Pitching"
        },
        {
            "no": 2,
            "slug": "overtime-office",
            "zh": "职场日常与加班文化",
            "en": "Office Routine & Overtime Culture"
        },
        {
            "no": 3,
            "slug": "boss-reporting",
            "zh": "上下级沟通与汇报",
            "en": "Communicating with Bosses & Reporting"
        },
        {
            "no": 4,
            "slug": "couple-arguments",
            "zh": "情侣吵架与冷战和好",
            "en": "Couple Arguments & Making Up"
        },
        {
            "no": 5,
            "slug": "breakup-healing",
            "zh": "分手、失恋与自我治愈",
            "en": "Breakups, Heartbreak & Healing"
        },
        {
            "no": 6,
            "slug": "family-generation",
            "zh": "婆媳关系与代际冲突",
            "en": "In-Laws & Generational Conflicts"
        },
        {
            "no": 7,
            "slug": "besties-venting",
            "zh": "闺蜜/兄弟夜话与吐槽",
            "en": "Late-Night Venting with Besties"
        },
        {
            "no": 8,
            "slug": "social-subtext",
            "zh": "社交潜台词与客套话",
            "en": "Social Subtext & Polite Excuses"
        },
        {
            "no": 9,
            "slug": "clearing-misunderstandings",
            "zh": "误会澄清与当面对质",
            "en": "Clearing Misunderstandings & Confrontation"
        },
        {
            "no": 10,
            "slug": "anger-disappointment",
            "zh": "表达愤怒、失望与绝望",
            "en": "Expressing Anger & Disappointment"
        },
        {
            "no": 11,
            "slug": "comforting-support",
            "zh": "安慰他人与提供情绪价值",
            "en": "Comforting Others & Emotional Support"
        },
        {
            "no": 12,
            "slug": "gossip-trending",
            "zh": "八卦吃瓜与网络热词",
            "en": "Gossip & Internet Buzzwords"
        },
        {
            "no": 13,
            "slug": "habits-wellness",
            "zh": "习惯养成与生活方式",
            "en": "Habits, Wellness & Self-Discipline"
        },
        {
            "no": 14,
            "slug": "money-spending",
            "zh": "金钱观与消费观念",
            "en": "Views on Money & Spending"
        },
        {
            "no": 15,
            "slug": "future-planning",
            "zh": "制定计划与未来展望",
            "en": "Planning Ahead & Future Outlook"
        }
    ],
    "level4": [
        {
            "no": 1,
            "slug": "costume-etiquette",
            "zh": "古装称谓与礼仪入门",
            "en": "Costume Drama Titles & Etiquette"
        },
        {
            "no": 2,
            "slug": "jianghu-slang",
            "zh": "古装日常与江湖黑话",
            "en": "Ancient Daily Life & Jianghu Slang"
        },
        {
            "no": 3,
            "slug": "proverbs-xiehouyu",
            "zh": "俗语与歇后语的妙用",
            "en": "Proverbs & Two-Part Allegorical Sayings"
        },
        {
            "no": 4,
            "slug": "idioms-in-speech",
            "zh": "成语在口语中的自然表达",
            "en": "Using Four-Character Idioms Naturally"
        },
        {
            "no": 5,
            "slug": "business-negotiation",
            "zh": "商业谈判与利益博弈",
            "en": "Business Negotiations & Leverage"
        },
        {
            "no": 6,
            "slug": "mystery-deduction",
            "zh": "悬疑推理与案情分析",
            "en": "Mystery Deduction & Case Analysis"
        },
        {
            "no": 7,
            "slug": "family-trauma",
            "zh": "原生家庭与心理创伤",
            "en": "Family of Origin & Emotional Healing"
        },
        {
            "no": 8,
            "slug": "marriage-reality",
            "zh": "婚姻现实与家庭责任",
            "en": "Marriage Realities & Family Responsibility"
        },
        {
            "no": 9,
            "slug": "gender-equality",
            "zh": "性别平等与女性独立",
            "en": "Gender Equality & Women's Independence"
        },
        {
            "no": 10,
            "slug": "education-involution",
            "zh": "教育焦虑与内卷现象",
            "en": "Education Anxiety & Involution"
        },
        {
            "no": 11,
            "slug": "cyberbullying-public-opinion",
            "zh": "网络暴力与舆论风波",
            "en": "Cyberbullying & Public Opinion Storms"
        },
        {
            "no": 12,
            "slug": "crisis-pr",
            "zh": "危机公关与紧急救场",
            "en": "Crisis PR & Emergency Damage Control"
        },
        {
            "no": 13,
            "slug": "betrayal-revenge",
            "zh": "背叛、信任与复仇心理",
            "en": "Betrayal, Trust & Revenge"
        },
        {
            "no": 14,
            "slug": "cultural-differences",
            "zh": "文化差异与中西碰撞",
            "en": "Cultural Differences & East-West Nuances"
        },
        {
            "no": 15,
            "slug": "life-choices",
            "zh": "人生选择与价值观碰撞",
            "en": "Life Choices & Clashing Values"
        }
    ],
    "level5": [
        {
            "no": 1,
            "slug": "court-intrigue",
            "zh": "朝堂权谋与明争暗斗",
            "en": "Court Intrigue & Power Struggles"
        },
        {
            "no": 2,
            "slug": "palace-subtext",
            "zh": "宫斗话术与绵里藏针",
            "en": "Palace Politics & Veiled Barbs"
        },
        {
            "no": 3,
            "slug": "classical-particles",
            "zh": "文言高频虚词与句式",
            "en": "Classical Particles & Literary Syntax"
        },
        {
            "no": 4,
            "slug": "poetry-allusions",
            "zh": "诗词歌赋在台词中的化用",
            "en": "Poetry & Literary Allusions in Dialogue"
        },
        {
            "no": 5,
            "slug": "xianxia-taoism",
            "zh": "仙侠玄幻与道家哲学",
            "en": "Xianxia Fantasy & Taoist Philosophy"
        },
        {
            "no": 6,
            "slug": "wuxia-chivalry",
            "zh": "武侠精神与侠义之道",
            "en": "Wuxia Spirit & Code of Chivalry"
        },
        {
            "no": 7,
            "slug": "history-patriotism",
            "zh": "历史兴衰与家国情怀",
            "en": "Rise and Fall of Dynasties & Patriotism"
        },
        {
            "no": 8,
            "slug": "sophistry-debate",
            "zh": "高阶辩论与逻辑诡辩",
            "en": "High-Stakes Debate & Rhetorical Strategy"
        },
        {
            "no": 9,
            "slug": "officialdom-unspoken",
            "zh": "人情世故与官场潜规则",
            "en": "Unspoken Rules of Officialdom"
        },
        {
            "no": 10,
            "slug": "life-death-fate",
            "zh": "生死观与宿命感探讨",
            "en": "Views on Life, Death & Destiny"
        },
        {
            "no": 11,
            "slug": "tcm-wellness",
            "zh": "中医养生与传统智慧",
            "en": "Traditional Chinese Medicine & Wisdom"
        },
        {
            "no": 12,
            "slug": "intangible-heritage",
            "zh": "非遗文化与传统艺术",
            "en": "Intangible Heritage & Traditional Arts"
        },
        {
            "no": 13,
            "slug": "era-transitions",
            "zh": "年代变迁与时代洪流",
            "en": "Era Transitions & Tides of History"
        },
        {
            "no": 14,
            "slug": "law-morality",
            "zh": "法律伦理与人性灰度",
            "en": "Law, Ethics & Moral Gray Zones"
        },
        {
            "no": 15,
            "slug": "film-critique",
            "zh": "影视鉴赏与深度影评",
            "en": "Cinematography & Deep Drama Critique"
        }
    ]
}


def discover_available_levels(lessons: list) -> list:
    levels = []
    manifest_path = FETCHED_ROOT / "manifest.json"
    if manifest_path.exists():
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
            for lvl in m.get("levels") or []:
                if lvl not in levels:
                    levels.append(lvl)
        except Exception:
            pass

    for item in lessons:
        lvl = item.get("level")
        if lvl and lvl not in levels:
            levels.append(lvl)

    preferred = ["level1", "level2", "level3", "level4", "level5", "beginner", "intermediate"]
    ordered = [x for x in preferred if x in levels] + [x for x in levels if x not in preferred]
    return ordered or preferred


def load_fetched_lessons(level_filter: str = "all") -> list:
    if not FETCHED_ROOT.exists():
        raise FileNotFoundError(
            f"未找到抓取目录 {FETCHED_ROOT}，请先运行 python3 fetch_lessons.py"
        )

    lessons = []
    for lesson_file in sorted(FETCHED_ROOT.glob("*/*/lesson.json")):
        with open(lesson_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        lvl = data.get("level")
        if level_filter != "all" and lvl != level_filter:
            continue
        lessons.append(data)

    level_rank = {
        "level1": 0,
        "level2": 1,
        "level3": 2,
        "level4": 3,
        "level5": 4,
        "beginner": 5,
        "intermediate": 6,
    }
    lessons.sort(key=lambda x: (
        level_rank.get(x.get("level", ""), 50),
        x.get("level", ""),
        int(x.get("topic_no", 1)),
        x.get("drama", {}).get("title_zh", ""),
        int(x.get("drama", {}).get("episode", 1)),
        int(x.get("drama", {}).get("youtube_start_sec", 0)),
        x.get("id", ""),
    ))

    if not lessons:
        raise ValueError(f"抓取目录中没有可用的课程数据 (level={level_filter})")

    return lessons


def _synth_via_macos_say_sync(dialogue: list, output_path: Path, rate: str) -> bool:
    """macOS 本机离线 TTS 回退（say + afconvert/ffmpeg），不依赖外网 DNS。"""
    if shutil.which("say") is None:
        return False

    wpm = "155" if rate.startswith("-") else "185"
    full_text = "\n".join(str(line.get("zh") or "").strip() for line in dialogue if str(line.get("zh") or "").strip())
    if not full_text:
        return False

    # 检测可用的中文系统语音（Tingting / Meijia / Sinji）
    voice_name = ""
    try:
        v_out = subprocess.check_output(["say", "-v", "?"], text=True, stderr=subprocess.DEVNULL)
        for preferred in ("Tingting", "Ting-Ting", "Meijia", "Sinji"):
            if preferred in v_out:
                voice_name = preferred
                break
        if not voice_name:
            for ln in v_out.splitlines():
                if "zh_CN" in ln or "zh-CN" in ln or "zh_TW" in ln:
                    voice_name = ln.split()[0]
                    break
    except Exception:
        voice_name = ""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_dir_p = Path(tmpdir)
        aiff_path = tmp_dir_p / "speech.aiff"
        cmd = ["say", "-r", wpm, "-o", str(aiff_path)]
        if voice_name:
            cmd.extend(["-v", voice_name])
        cmd.append(full_text)
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        except Exception:
            return False

        if not aiff_path.exists() or aiff_path.stat().st_size == 0:
            return False

        if shutil.which("ffmpeg") is not None:
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(aiff_path), "-codec:a", "libmp3lame", "-qscale:a", "4", str(output_path)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
                return output_path.exists() and output_path.stat().st_size > 0
            except Exception:
                pass

        if shutil.which("afconvert") is not None:
            m4a_tmp = tmp_dir_p / "speech.m4a"
            try:
                subprocess.run(
                    ["afconvert", "-f", "m4af", "-d", "aac", str(aiff_path), str(m4a_tmp)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
                if m4a_tmp.exists() and m4a_tmp.stat().st_size > 0:
                    output_path.write_bytes(m4a_tmp.read_bytes())
                    return True
            except Exception:
                pass

    return False


def _synth_via_google_tts_sync(dialogue: list, output_path: Path, rate: str) -> bool:
    """二级网络回退：使用 gTTS 或 Google Translate TTS HTTP 接口。"""
    slow_flag = rate.startswith("-")
    chunks = bytearray()
    lines = [str(line.get("zh") or "").strip() for line in dialogue if str(line.get("zh") or "").strip()]
    if not lines:
        return False

    if _gTTS is not None:
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_mp3 = Path(tmpdir) / "gtts.mp3"
                tts = _gTTS(text="。".join(lines), lang="zh-CN", slow=slow_flag)
                tts.save(str(tmp_mp3))
                if tmp_mp3.exists() and tmp_mp3.stat().st_size > 0:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(tmp_mp3.read_bytes())
                    return True
        except Exception:
            pass

    ttsspeed = "0.75" if slow_flag else "1"
    try:
        for txt in lines:
            q = urllib.parse.urlencode({
                "ie": "UTF-8",
                "q": txt,
                "tl": "zh-CN",
                "client": "tw-ob",
                "ttsspeed": ttsspeed,
            })
            url = f"https://translate.googleapis.com/translate_tts?{q}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read()
                if data:
                    chunks.extend(data)
        if chunks:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(bytes(chunks))
            return True
    except Exception:
        pass
    return False


_EDGE_TTS_DNS_BROKEN = False


async def synthesize_single_audio(dialogue: list, output_path: Path, rate: str, sem: asyncio.Semaphore) -> str:
    """
    三级容错音频合成（永不因单个网络 DNS 异常中断整站构建）：
    1. edge-tts（微软双角色男女声，若遇到 DNS/网络不可达自动熔断跳过后续无效等待）
    2. Google TTS / gTTS（备用云端语音）
    3. macOS 原生 `say` 命令（100% 本地离线语音，零网络依赖）
    """
    global _EDGE_TTS_DNS_BROKEN
    if output_path.exists() and output_path.stat().st_size > 0:
        return "cached"

    async with sem:
        if output_path.exists() and output_path.stat().st_size > 0:
            return "cached"

        # 1. 尝试 edge-tts（若尚未检测到 DNS/连接故障）
        if edge_tts is not None and not _EDGE_TTS_DNS_BROKEN:
            voice_map = {
                "male": "zh-CN-YunxiNeural",
                "female": "zh-CN-XiaoxiaoNeural",
            }
            for attempt in range(2):
                try:
                    chunks = bytearray()
                    for line in dialogue:
                        voice = voice_map.get(line.get("gender"), "zh-CN-XiaoxiaoNeural")
                        comm = edge_tts.Communicate(text=line["zh"], voice=voice, rate=rate)
                        async for chunk in comm.stream():
                            if chunk["type"] == "audio":
                                chunks.extend(chunk["data"])
                    if chunks:
                        output_path.parent.mkdir(parents=True, exist_ok=True)
                        output_path.write_bytes(bytes(chunks))
                        return "edge-tts"
                except Exception as exc:
                    err_str = str(exc).lower()
                    if any(k in err_str for k in ("nodename nor servname", "clientconnectordnserror", "name or service not known", "cannot connect to host")):
                        _EDGE_TTS_DNS_BROKEN = True
                        break
                    if attempt == 0:
                        await asyncio.sleep(0.8)

        # 2. 尝试 Google TTS / gTTS 回退
        ok_google = await asyncio.to_thread(_synth_via_google_tts_sync, dialogue, output_path, rate)
        if ok_google:
            return "google-tts"

        # 3. 尝试 macOS 本机离线 say 语音合成回退
        ok_say = await asyncio.to_thread(_synth_via_macos_say_sync, dialogue, output_path, rate)
        if ok_say:
            return "macos-say"

        return "skipped"


async def prepare_all_audio(lessons: list, skip_tts: bool = False) -> dict:
    site_audio_dir = OUT_SITE_DIR / "audio"
    site_audio_dir.mkdir(parents=True, exist_ok=True)
    audio_map = {}

    sem = asyncio.Semaphore(4)
    tasks = []
    for item in lessons:
        lid = item["id"]
        lvl = item["level"]
        cache_normal = AUDIO_CACHE_DIR / lvl / lid / "normal.mp3"
        cache_slow = AUDIO_CACHE_DIR / lvl / lid / "slow.mp3"

        audio_map[lid] = {
            "normal": f"audio/{lid}_normal.mp3",
            "slow": f"audio/{lid}_slow.mp3",
        }

        if not skip_tts:
            if not (cache_normal.exists() and cache_normal.stat().st_size > 0):
                tasks.append(synthesize_single_audio(item["dialogue"], cache_normal, "+0%", sem))
            if not (cache_slow.exists() and cache_slow.stat().st_size > 0):
                tasks.append(synthesize_single_audio(item["dialogue"], cache_slow, "-20%", sem))

    if tasks:
        results = await asyncio.gather(*tasks)
        stats: dict[str, int] = {}
        for r in results:
            stats[r] = stats.get(r, 0) + 1
        summary_parts = [f"{k}: {v}" for k, v in stats.items() if v > 0]
        if summary_parts:
            print(f"🔊 音频合成统计 -> {', '.join(summary_parts)}")
        if stats.get("skipped", 0) > 0:
            print("⚠️  部分音频因当前网络与本地合成器均不可用已安全跳过（网页仍可正常构建与播放视频）。")

    for item in lessons:
        lid = item["id"]
        lvl = item["level"]
        cache_normal = AUDIO_CACHE_DIR / lvl / lid / "normal.mp3"
        cache_slow = AUDIO_CACHE_DIR / lvl / lid / "slow.mp3"
        pub_normal = site_audio_dir / f"{lid}_normal.mp3"
        pub_slow = site_audio_dir / f"{lid}_slow.mp3"

        if cache_normal.exists() and cache_normal.stat().st_size > 0:
            pub_normal.write_bytes(cache_normal.read_bytes())
        if cache_slow.exists() and cache_slow.stat().st_size > 0:
            pub_slow.write_bytes(cache_slow.read_bytes())

    return audio_map


def build_html(lessons: list, levels: list, audio_map: dict, output_html: Path):
    payload = []
    for item in lessons:
        lid = item["id"]
        copy_item = json.loads(json.dumps(item, ensure_ascii=False))
        copy_item["audio"] = audio_map.get(lid, {
            "normal": f"audio/{lid}_normal.mp3",
            "slow": f"audio/{lid}_slow.mp3",
        })
        payload.append(copy_item)

    lessons_json_str = json.dumps(payload, ensure_ascii=False)
    levels_json_str = json.dumps(levels, ensure_ascii=False)
    topic_catalog_json_str = json.dumps(TOPIC_CATALOG, ensure_ascii=False)

    html_template = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
    <meta name="referrer" content="strict-origin-when-cross-origin">
    <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%232563eb'/%3E%3Ctext x='50%25' y='56%25' dominant-baseline='middle' text-anchor='middle' font-size='34' fill='white'%3E%E5%89%A7%3C/text%3E%3C/svg%3E">
    <title>看剧学中文 · Drama Chinese</title>
    <style>
        :root {
            --primary: #2563eb;
            --primary-dark: #1e3a8a;
            --primary-light: #eff6ff;
            --bg: #f8fafc;
            --card: #ffffff;
            --text: #0f172a;
            --muted: #64748b;
            --border: #e2e8f0;
            --radius-lg: 16px;
            --radius-md: 12px;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html {
            -webkit-text-size-adjust: 100%;
            scroll-behavior: smooth;
        }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Segoe UI", Roboto, sans-serif;
            background: var(--bg);
            color: var(--text);
            line-height: 1.6;
            padding: max(12px, env(safe-area-inset-top))
                     max(12px, env(safe-area-inset-right))
                     max(28px, env(safe-area-inset-bottom))
                     max(12px, env(safe-area-inset-left));
        }

        .container {
            width: 100%;
            max-width: 1180px;
            margin: 0 auto;
        }

        .brand-bar {
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            gap: 12px;
            margin-bottom: 14px;
            background: var(--card);
            border: 1px solid var(--border);
            padding: 12px 16px;
            border-radius: var(--radius-lg);
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
        }
        .brand-zh {
            font-size: clamp(18px, 2.5vw, 22px);
            font-weight: 800;
            color: var(--primary-dark);
            line-height: 1.25;
        }
        .brand-sub {
            font-size: clamp(12px, 1.6vw, 13px);
            font-weight: 600;
            color: var(--muted);
            margin-top: 2px;
        }
        .lang-switch {
            display: flex;
            gap: 6px;
            flex-shrink: 0;
        }
        .lang-btn {
            min-height: 36px;
            border: 1px solid var(--border);
            background: #f8fafc;
            color: var(--text);
            padding: 6px 12px;
            border-radius: 9px;
            font-size: 13px;
            font-weight: 700;
            cursor: pointer;
            transition: all 0.15s ease;
        }
        .lang-btn:hover { border-color: #93c5fd; }
        .lang-btn.active { background: var(--primary); border-color: var(--primary); color: #fff; }

        /* 四级联动筛选器卡片 */
        .selector-card {
            background: var(--card);
            border: 1px solid var(--border);
            border-radius: var(--radius-lg);
            padding: 16px;
            margin-bottom: 16px;
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
        }
        .selector-top-bar {
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
            margin-bottom: 12px;
            padding-bottom: 10px;
            border-bottom: 1px solid var(--border);
        }
        .filter-summary {
            font-size: 12px;
            font-weight: 600;
            color: var(--muted);
        }
        .filter-summary strong {
            color: var(--primary);
            font-weight: 800;
        }
        .reset-btn {
            min-height: 32px;
            padding: 4px 11px;
            border: 1px solid var(--border);
            border-radius: 8px;
            background: #f8fafc;
            color: #334155;
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
            transition: all 0.15s ease;
        }
        .reset-btn:hover {
            background: #eff6ff;
            border-color: #93c5fd;
            color: var(--primary);
        }

        /* 筛选器布局：Drama Title 独占最上面一行，其余三个在下面一列（手机端单列，平板/桌面端三列并排） */
        .selector-grid {
            display: grid;
            grid-template-columns: minmax(0, 1fr);
            gap: 12px;
        }
        .filter-field {
            min-width: 0;
        }
        .filter-field-drama {
            grid-column: 1 / -1;
        }
        .field-label {
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-size: 12px;
            font-weight: 700;
            color: var(--muted);
            margin-bottom: 6px;
        }
        .field-count {
            font-size: 11px;
            font-weight: 700;
            color: var(--primary);
            background: var(--primary-light);
            padding: 1px 7px;
            border-radius: 99px;
        }
        select.drama-select {
            width: 100%;
            max-width: 100%;
            min-height: 44px;
            padding: 9px 12px;
            border: 1px solid var(--border);
            border-radius: 10px;
            background: #fff;
            color: var(--text);
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
        }
        select.drama-select:focus {
            outline: none;
            border-color: var(--primary);
            box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.14);
        }
        .level-note {
            font-size: 12px;
            color: var(--muted);
            margin-top: 10px;
            padding-top: 8px;
            border-top: 1px dashed var(--border);
        }

        /* 课程头部横幅 */
        .header-card {
            background: linear-gradient(135deg, #1e3a8a, #2563eb);
            color: white;
            padding: clamp(18px, 3vw, 26px);
            border-radius: var(--radius-lg);
            margin-bottom: 16px;
            box-shadow: 0 6px 18px rgba(37, 99, 235, 0.18);
        }
        .badge {
            display: inline-block;
            background: rgba(255,255,255,0.2);
            padding: 4px 11px;
            border-radius: 99px;
            font-size: 12px;
            font-weight: 600;
            margin-bottom: 10px;
        }
        .header-card h1 {
            font-size: clamp(19px, 2.8vw, 25px);
            line-height: 1.35;
            margin-bottom: 6px;
        }
        .header-sub { font-size: clamp(13px, 1.8vw, 15px); opacity: 0.94; margin-bottom: 8px; }
        .meta { font-size: 12px; opacity: 0.9; word-break: break-word; }

        /* 主体学习网格 */
        .lesson-grid {
            display: grid;
            grid-template-columns: minmax(0, 1fr);
            gap: 16px;
            align-items: start;
        }
        .lesson-col {
            display: flex;
            flex-direction: column;
            gap: 16px;
            min-width: 0;
        }

        .section {
            background: var(--card);
            border: 1px solid var(--border);
            border-radius: var(--radius-lg);
            padding: clamp(16px, 2.4vw, 22px);
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.03);
        }
        .section-title {
            font-size: clamp(15px, 2vw, 17px);
            font-weight: 700;
            margin-bottom: 12px;
            color: #1e293b;
        }

        .video-wrapper {
            position: relative;
            width: 100%;
            aspect-ratio: 16 / 9;
            border-radius: var(--radius-md);
            overflow: hidden;
            background: #0f172a;
            margin-bottom: 10px;
        }
        .video-wrapper iframe {
            position: absolute;
            inset: 0;
            width: 100%;
            height: 100%;
            border: 0;
        }
        .video-fallback-link {
            display: inline-flex;
            align-items: center;
            min-height: 36px;
            font-size: 13px;
            color: var(--primary);
            text-decoration: none;
            font-weight: 600;
        }
        .video-fallback-link:hover { text-decoration: underline; }
        .video-placeholder {
            background: #f1f5f9;
            border: 1px dashed #cbd5e1;
            border-radius: var(--radius-md);
            padding: 16px;
            font-size: 13px;
            color: var(--muted);
        }

        .audio-grid {
            display: grid;
            grid-template-columns: minmax(0, 1fr);
            gap: 10px;
            margin-bottom: 12px;
        }
        .audio-box {
            background: var(--primary-light);
            padding: 12px;
            border-radius: var(--radius-md);
        }
        .audio-label {
            font-size: 13px;
            font-weight: 600;
            color: #1e40af;
            margin-bottom: 6px;
            display: block;
        }
        audio {
            width: 100%;
            height: 40px;
            border-radius: 8px;
        }

        .controls {
            display: flex;
            gap: 10px;
            margin-bottom: 14px;
        }
        .toggle-btn {
            flex: 1;
            min-height: 42px;
            padding: 8px 12px;
            border: 1px solid var(--primary);
            background: white;
            color: var(--primary);
            border-radius: 10px;
            font-size: 13px;
            font-weight: 700;
            cursor: pointer;
            transition: all 0.15s ease;
        }
        .toggle-btn.active { background: var(--primary); color: white; }

        .dialogue-item {
            padding: 13px 14px;
            border-radius: var(--radius-md);
            margin-bottom: 10px;
            border-left: 4px solid #94a3b8;
            background: #f8fafc;
        }
        .dialogue-item:last-child { margin-bottom: 0; }
        .speaker-male { border-left-color: #0284c7; }
        .speaker-female { border-left-color: #db2777; }
        .speaker-tag { font-size: 12px; font-weight: 700; color: var(--muted); margin-bottom: 4px; }
        .pinyin-text { font-size: clamp(13px, 1.7vw, 14px); color: #2563eb; margin-bottom: 3px; }
        .zh-text { font-size: clamp(16px, 2.2vw, 18px); font-weight: 600; color: #0f172a; margin-bottom: 4px; line-height: 1.5; }
        .trans-text { font-size: clamp(13px, 1.7vw, 14px); color: #475569; font-style: italic; }
        .hidden { display: none; }

        .culture-box {
            background: #fffbeb;
            border: 1px solid #fde68a;
            border-radius: var(--radius-md);
            padding: 14px 16px;
            font-size: 14px;
            color: #78350f;
            line-height: 1.65;
        }

        .vocab-card { border-bottom: 1px solid var(--border); padding: 12px 0; }
        .vocab-card:first-child { padding-top: 2px; }
        .vocab-card:last-child { border-bottom: none; padding-bottom: 0; }
        .vocab-header { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; margin-bottom: 4px; }
        .vocab-word { font-size: 17px; font-weight: 700; color: var(--primary-dark); }
        .vocab-pinyin { font-size: 13px; color: #2563eb; }
        .vocab-gloss { font-size: 13px; font-weight: 600; color: #059669; }
        .vocab-note { font-size: 13px; color: #475569; }

        .quiz-opt {
            display: block;
            width: 100%;
            min-height: 46px;
            text-align: left;
            padding: 11px 14px;
            margin-top: 10px;
            border: 1px solid var(--border);
            border-radius: 10px;
            background: #f8fafc;
            color: var(--text);
            font-size: 14px;
            line-height: 1.45;
            cursor: pointer;
            transition: background 0.15s ease, border-color 0.15s ease;
        }
        .quiz-opt:hover { background: #eff6ff; border-color: #93c5fd; }
        .vp-passage {
            font-size: 17px;
            line-height: 2.05;
            padding: 14px 16px;
            border-radius: 12px;
            background: #f8fafc;
            border: 1px solid var(--border);
            user-select: none;
            word-break: break-word;
        }
        .vp-line {
            padding: 6px 0;
            border-bottom: 1px dashed #e2e8f0;
        }
        .vp-line:last-child {
            border-bottom: none;
            padding-bottom: 0;
        }
        .vp-line-no {
            display: inline-block;
            min-width: 24px;
            color: var(--muted);
            font-size: 13px;
            font-weight: 700;
            margin-right: 4px;
        }
        .vp-punct {
            color: #475569;
            margin: 0 2px;
        }
        .vp-token {
            display: inline-block;
            padding: 2px 6px;
            margin: 1px 2px;
            border-radius: 7px;
            cursor: pointer;
            border: 1px solid transparent;
            transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
        }
        .vp-token:hover { background: #e2e8f0; }
        .vp-token.hit {
            background: #dcfce7 !important;
            border-color: #16a34a !important;
            color: #14532d !important;
            font-weight: 700;
        }
        .vp-token.miss {
            background: #fee2e2 !important;
            border-color: #dc2626 !important;
            color: #7f1d1d !important;
            font-weight: 700;
        }
        .vp-meta {
            margin-top: 10px;
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
            font-size: 13px;
            color: var(--muted);
        }
        .vp-reset-btn {
            padding: 5px 12px;
            border-radius: 8px;
            border: 1px solid var(--border);
            background: #ffffff;
            color: var(--text);
            font-size: 12px;
            font-weight: 700;
            cursor: pointer;
        }
        .quiz-feedback {
            margin-top: 12px;
            padding: 12px 14px;
            border-radius: 10px;
            font-size: 14px;
            line-height: 1.55;
            display: none;
        }

        .empty-state {
            background: var(--card);
            border: 1px dashed #cbd5e1;
            border-radius: var(--radius-lg);
            padding: 36px 20px;
            text-align: center;
            color: var(--muted);
            font-size: 14px;
        }

        /* 平板 (>= 640px)：Drama Title 顶行全宽，下面一行三列并排；音频双列并排 */
        @media (min-width: 640px) {
            body { padding: 20px; }
            .selector-grid {
                grid-template-columns: repeat(3, minmax(0, 1fr));
            }
            .audio-grid {
                grid-template-columns: repeat(2, minmax(0, 1fr));
            }
        }

        /* 桌面宽屏 (>= 960px)：Drama Title 顶行全宽 + 下方三列并排 + 双栏学习工作台 */
        @media (min-width: 960px) {
            body { padding: 24px 28px 40px; }
            .selector-grid {
                grid-template-columns: minmax(0, 1.15fr) minmax(0, 1.25fr) minmax(0, 1fr);
            }
            .lesson-grid {
                grid-template-columns: minmax(0, 1.05fr) minmax(0, 1.15fr);
                gap: 20px;
            }
            .lesson-col-left {
                position: sticky;
                top: 20px;
            }
        }

        @media (max-width: 380px) {
            .brand-bar { padding: 10px 12px; }
            .lang-btn { padding: 5px 9px; font-size: 12px; }
            .section { padding: 14px; }
        }
    </style>
</head>
<body>
<div class="container">
    <div class="brand-bar">
        <div>
            <div class="brand-zh">看剧学中文</div>
            <div id="brand-trans" class="brand-sub"></div>
        </div>
        <div class="lang-switch">
            <button id="btn-zh" class="lang-btn" onclick="setLang('zh')">中文</button>
            <button id="btn-en" class="lang-btn active" onclick="setLang('en')">English</button>
            <button id="btn-sv" class="lang-btn" onclick="setLang('sv')">Svenska</button>
        </div>
    </div>

    <div class="selector-card">
        <div class="selector-top-bar">
            <div id="filter-summary" class="filter-summary"></div>
            <button id="btn-reset-filters" class="reset-btn" onclick="resetFilters()"></button>
        </div>
        <div class="selector-grid">
            <div class="filter-field filter-field-drama">
                <label for="drama-name-picker" class="field-label">
                    <span id="lbl-drama-name"></span>
                    <span id="cnt-drama" class="field-count"></span>
                </label>
                <select id="drama-name-picker" class="drama-select" onchange="onDramaChange(this.value)"></select>
            </div>
            <div class="filter-field">
                <label for="level-picker" class="field-label">
                    <span id="lbl-level"></span>
                    <span id="cnt-level" class="field-count"></span>
                </label>
                <select id="level-picker" class="drama-select" onchange="onLevelChange(this.value)"></select>
            </div>
            <div class="filter-field">
                <label for="topic-picker" class="field-label">
                    <span id="lbl-topic"></span>
                    <span id="cnt-topic" class="field-count"></span>
                </label>
                <select id="topic-picker" class="drama-select" onchange="onTopicChange(this.value)"></select>
            </div>
            <div class="filter-field">
                <label for="ep-time-picker" class="field-label">
                    <span id="lbl-ep-time"></span>
                    <span id="cnt-clip" class="field-count"></span>
                </label>
                <select id="ep-time-picker" class="drama-select" onchange="onClipChange(this.value)"></select>
            </div>
        </div>
        <div id="level-brief" class="level-note" style="display:none;"></div>
    </div>

    <div id="empty-state" class="empty-state" style="display:none;"></div>

    <div id="lesson-content">
        <div class="header-card">
            <span id="badge" class="badge"></span>
            <h1 id="title"></h1>
            <div id="subtitle" class="header-sub"></div>
            <div id="meta" class="meta"></div>
        </div>

        <div class="lesson-grid">
            <div class="lesson-col lesson-col-left">
                <div class="section">
                    <div id="sec-video-title" class="section-title"></div>
                    <div id="video-area"></div>
                </div>

                <div class="section">
                    <div id="culture-title" class="section-title"></div>
                    <div id="culture-body" class="culture-box"></div>
                </div>

                <div class="section">
                    <div id="sec-vocab-title" class="section-title"></div>
                    <div id="vocab-list"></div>
                </div>
            </div>

            <div class="lesson-col lesson-col-right">
                <div class="section">
                    <div id="sec-context-title" class="section-title"></div>
                    <p id="context-body" style="font-size:14px;"></p>
                </div>

                <div class="section">
                    <div id="sec-audio-title" class="section-title"></div>
                    <div class="audio-grid">
                        <div class="audio-box">
                            <span id="label-normal-audio" class="audio-label"></span>
                            <audio id="player-normal" controls></audio>
                        </div>
                        <div class="audio-box">
                            <span id="label-slow-audio" class="audio-label"></span>
                            <audio id="player-slow" controls></audio>
                        </div>
                    </div>

                    <div class="controls">
                        <button id="btn-pinyin" class="toggle-btn active" onclick="toggleLayer('pinyin')"></button>
                        <button id="btn-trans" class="toggle-btn active" onclick="toggleLayer('trans')"></button>
                    </div>

                    <div id="dialogue-list"></div>
                </div>

                <div class="section">
                    <div id="sec-quiz-title" class="section-title"></div>
                    <p id="quiz-question" style="font-size:15px; font-weight:600;"></p>
                    <div id="quiz-options"></div>
                    <div id="quiz-feedback" class="quiz-feedback"></div>
                </div>
            </div>
        </div>
    </div>
</div>

<script>
    const ALL_LESSONS = __LESSONS_JSON__;
    const AVAILABLE_LEVELS = __LEVELS_JSON__;
    const TOPIC_CATALOG = __TOPIC_CATALOG_JSON__;

    // 四级筛选状态（"" 表示不限 / 全部）
    let currentLang = "en";
    let selectedLevel = "";
    let selectedTopicKey = ""; // 格式: "level1:3"
    let selectedDramaKey = "";
    let currentLessonId = null;

    let showPinyin = true;
    let showTrans = true;
    let lastQuizResult = null;
    const _measureCanvas = document.createElement("canvas");

    const LEVEL_META = {
        level1: {
            name: {
                zh: "Level 1 · 追剧破冰与高频生存 (HSK 1)",
                en: "Level 1 · Drama Icebreaker & Daily Survival (HSK 1)",
                sv: "Nivå 1 · Kom igång & överlevnadsfraser (HSK 1)"
            },
            brief: {
                zh: "甜宠/校园/生活高频短句、基础问候与情绪表达",
                en: "Short daily lines, greetings & basic emotions from rom-coms/campus",
                sv: "Korta vardagsrepliker, hälsningar & enkla känslor"
            }
        },
        level2: {
            name: {
                zh: "Level 2 · 都市生活与情感初探 (HSK 2-3)",
                en: "Level 2 · Urban Life & Early Romance (HSK 2-3)",
                sv: "Nivå 2 · Stadsliv & romantik (HSK 2-3)"
            },
            brief: {
                zh: "租房通勤、外卖聚会与暗恋心动等完整日常对话",
                en: "Everyday scenes: renting, commuting, hangouts & early romance",
                sv: "Vardagsliv: boende, pendling, vänner & begynnande romans"
            }
        },
        level3: {
            name: {
                zh: "Level 3 · 职场交锋与深度社交 (HSK 4)",
                en: "Level 3 · Workplace Battles & Deep Socializing (HSK 4)",
                sv: "Nivå 3 · Arbetsliv & djupare relationer (HSK 4)"
            },
            brief: {
                zh: "面试汇报、职场沟通、伴侣争执与社交潜台词",
                en: "Interviews, office dynamics, relationship talks & social subtext",
                sv: "Intervjuer, arbetsliv, relationer & undermeningar"
            }
        },
        level4: {
            name: {
                zh: "Level 4 · 古装入门与社会议题 (HSK 5)",
                en: "Level 4 · Costume Drama Basics & Social Issues (HSK 5)",
                sv: "Nivå 4 · Historiska dramer & samhällsfrågor (HSK 5)"
            },
            brief: {
                zh: "半文半白称谓礼仪、成语俗语与职场/家庭/社会议题",
                en: "Semi-classical etiquette, idioms/proverbs & deeper social topics",
                sv: "Halvklassiskt språkbruk, idiom/ordspråk & samhällsfrågor"
            }
        },
        level5: {
            name: {
                zh: "Level 5 · 权谋博弈与东方美学 (HSK 6+)",
                en: "Level 5 · Court Intrigue & Eastern Aesthetics (HSK 6+)",
                sv: "Nivå 5 · Hovintriger & österländsk estetik (HSK 6+)"
            },
            brief: {
                zh: "朝堂权谋、诗词典故、仙侠武侠与深度影评表达",
                en: "Court intrigue, poetry allusions, wuxia/xianxia & nuanced rhetoric",
                sv: "Hovintriger, litterära anspelningar, wuxia/xianxia & retorik"
            }
        }
    };

    const UI_TEXT = {
        zh: {
            pageTitle: "看剧学中文 · Drama Chinese",
            brandTrans: "看剧学中文 · 真实语境沉浸式口语",
            levelLabel: "2. 难度大类",
            topicLabel: "3. 话题小类 (15类)",
            dramaNameLabel: "1. 电视剧名称",
            epTimeLabel: "4. 集数 / 时间戳",
            allLevels: "全部难度大类",
            allTopics: "全部话题小类",
            allDramas: "全部电视剧",
            resetFilters: "↺ 重置筛选",
            summaryFmt: (matched, total) => `当前匹配 <strong>${matched}</strong> / ${total} 个视频片段`,
            emptyState: "当前筛选组合下暂无可用片段，请尝试切换其他条件或点击「重置筛选」。",
            episodePrefix: "第",
            episodeSuffix: "集",
            durationPrefix: "时长",
            videoTitle: "🎬 影视切片导入",
            videoEmpty: "该片段暂未配置可用视频地址。",
            videoWatchDirect: "↗ 在原平台直接打开观看",
            contextTitle: "📖 场景背景",
            audioTitle: "🎧 影子跟读音频与台词精讲",
            normalAudio: "原速角色跟读 (1.0x)",
            slowAudio: "慢速拆解跟读 (0.8x)",
            togglePinyin: "拼音",
            toggleTrans: "译文",
            vocabTitle: "🔑 核心表达与词汇",
            quizTitle: "✍️ 随堂小测"
        },
        en: {
            pageTitle: "看剧学中文 · Drama Chinese",
            brandTrans: "Drama Chinese · Bite-Sized Real Mandarin",
            levelLabel: "2. Difficulty Level",
            topicLabel: "3. Sub-Topic (15)",
            dramaNameLabel: "1. Drama Title",
            epTimeLabel: "4. Episode / Time",
            allLevels: "All Levels",
            allTopics: "All Sub-Topics",
            allDramas: "All Dramas",
            resetFilters: "↺ Reset Filters",
            summaryFmt: (matched, total) => `Showing <strong>${matched}</strong> of ${total} scene clips`,
            emptyState: "No clips match the current filter combination. Try another option or click Reset Filters.",
            episodePrefix: "Ep.",
            episodeSuffix: "",
            durationPrefix: "Time",
            videoTitle: "🎬 Scene Clip",
            videoEmpty: "No playable video source configured for this scene yet.",
            videoWatchDirect: "↗ Open directly on source platform",
            contextTitle: "📖 Scene Context",
            audioTitle: "🎧 Dialogue Audio & Script",
            normalAudio: "Natural Speed Roleplay (1.0x)",
            slowAudio: "Slow Follow-Along (0.8x)",
            togglePinyin: "Pinyin",
            toggleTrans: "Translation",
            vocabTitle: "🔑 Key Expressions",
            quizTitle: "✍️ Quick Check"
        },
        sv: {
            pageTitle: "看剧学中文 · Dramakinesiska",
            brandTrans: "Dramakinesiska · Vardagskinesiska genom serier",
            levelLabel: "2. Svårighetsgrad",
            topicLabel: "3. Delämne (15)",
            dramaNameLabel: "1. Serienamn",
            epTimeLabel: "4. Avsnitt / Tidpunkt",
            allLevels: "Alla nivåer",
            allTopics: "Alla delämnen",
            allDramas: "Alla serier",
            resetFilters: "↺ Återställ filter",
            summaryFmt: (matched, total) => `Visar <strong>${matched}</strong> av ${total} scenklipp`,
            emptyState: "Inga klipp matchar nuvarande filterval. Prova ett annat val eller återställ filtren.",
            episodePrefix: "Avs.",
            episodeSuffix: "",
            durationPrefix: "Tid",
            videoTitle: "🎬 Scenklipp",
            videoEmpty: "Ingen videokälla angiven för detta scenklipp ännu.",
            videoWatchDirect: "↗ Öppna direkt på källplattformen",
            contextTitle: "📖 Scenbakgrund",
            audioTitle: "🎧 Dialogljud & Manus",
            normalAudio: "Naturligt tempo (1.0x)",
            slowAudio: "Långsamt följ-med-tempo (0.8x)",
            togglePinyin: "Pinyin",
            toggleTrans: "Översättning",
            vocabTitle: "🔑 Viktiga uttryck",
            quizTitle: "✍️ Snabbkoll"
        }
    };

    function getLoc(obj, fallback = "") {
        if (!obj) return fallback;
        if (typeof obj === "string") return obj;
        return obj[currentLang] || obj.en || obj.zh || obj.sv || fallback;
    }

    function getLevelShortLabel(lvl) {
        const m = String(lvl || "").match(/^level(\\d+)$/i);
        return m ? `L${m[1]}` : lvl;
    }

    function getLevelName(lvl) {
        if (LEVEL_META[lvl] && LEVEL_META[lvl].name[currentLang]) {
            return LEVEL_META[lvl].name[currentLang];
        }
        const match = ALL_LESSONS.find(x => x.level === lvl);
        if (match && match.level_label) {
            return getLoc(match.level_label, lvl);
        }
        return lvl.charAt(0).toUpperCase() + lvl.slice(1);
    }

    function getLevelBrief(lvl) {
        if (lvl && LEVEL_META[lvl] && LEVEL_META[lvl].brief[currentLang]) {
            return LEVEL_META[lvl].brief[currentLang];
        }
        return "";
    }

    // 规范化课程所属小类键 ("level1:3") 及双语显示名
    function getTopicKey(item) {
        const lvl = item.level || "level1";
        const no = Number(item.topic_no || 1);
        return `${lvl}:${no}`;
    }

    function getTopicDisplayLabel(item, includeLevelPrefix = false) {
        const lvl = item.level || "level1";
        const no = Number(item.topic_no || 1);
        const padNo = String(no).padStart(2, "0");

        let zhName = (item.topic_title && item.topic_title.zh) || "";
        let enName = (item.topic_title && item.topic_title.en) || "";

        if ((!zhName || !enName) && TOPIC_CATALOG[lvl]) {
            const catItem = TOPIC_CATALOG[lvl].find(t => Number(t.no) === no);
            if (catItem) {
                zhName = zhName || catItem.zh;
                enName = enName || catItem.en;
            }
        }

        let core = "";
        if (currentLang === "zh") {
            core = `#${padNo} ${zhName || enName || `话题 ${no}`}`;
        } else {
            core = `#${padNo} ${enName || zhName || `Topic ${no}`}`;
            if (zhName && enName && zhName !== enName) {
                core = `#${padNo} ${zhName} · ${enName}`;
            }
        }
        return includeLevelPrefix ? `[${getLevelShortLabel(lvl)}] ${core}` : core;
    }

    // 规范化电视剧唯一键与纯剧名（不含 EP 和时间戳；泛化占位剧名按 video_id 独立区分避免撞车）
    const GENERIC_DRAMA_SET = new Set(["华语精选剧集", "都市情感剧", "都市爱情剧", "都市爱情", "大陆电视剧", "国产剧", "未知剧集"]);

    function getDramaKey(item) {
        const d = item.drama || {};
        const zh = String(d.title_zh || "").trim();
        const vid = String(d.youtube_video_id || "").trim();
        if (zh && !GENERIC_DRAMA_SET.has(zh)) return `zh:${zh}`;
        const en = String((d.title && (d.title.en || d.title.sv)) || "").trim();
        if (en && !GENERIC_DRAMA_SET.has(en) && en !== "Chinese Drama") return `en:${en.toLowerCase()}`;
        if (vid) return `vid:${vid}`;
        const src = String(d.source_video_title || "").trim();
        if (src && !src.startsWith("YouTube Video")) return `src:${src}`;
        return `id:${item.id}`;
    }

    function getDramaPureTitle(item) {
        const d = item.drama || {};
        const zhTitle = String(d.title_zh || "").trim();
        const locTitle = String(getLoc(d.title, "") || "").trim();
        const vid = String(d.youtube_video_id || "").trim();
        const isGeneric = !zhTitle || GENERIC_DRAMA_SET.has(zhTitle);
        const suffix = (isGeneric && vid) ? ` [${vid.slice(0, 6)}]` : "";

        if (currentLang === "zh") {
            return zhTitle ? `《${zhTitle}》${suffix}` : (locTitle || String(d.source_video_title || "未知剧集"));
        }
        if (zhTitle && locTitle && zhTitle !== locTitle) {
            return `《${zhTitle}》 ${locTitle}${suffix}`;
        }
        return zhTitle ? `《${zhTitle}》${suffix}` : (locTitle || String(d.source_video_title || "Chinese Drama"));
    }

    // 第4个下拉框标签：EP + 时间戳（当未锁定单个剧集时附带剧名提示以便区分）
    function formatEpTimeOption(item, includeDramaHint = false) {
        const t = UI_TEXT[currentLang];
        const d = item.drama || {};
        const epNum = String(d.episode || 1).padStart(2, "0");
        const ep = `${t.episodePrefix}${epNum}${t.episodeSuffix || ""}`;
        const startTs = d.timestamp || "00:00";
        const endTs = d.end_timestamp ? `–${d.end_timestamp}` : "";
        const timeRange = `${startTs}${endTs}`;
        if (includeDramaHint) {
            return `${ep} · ${timeRange} · ${getDramaPureTitle(item)}`;
        }
        return `${ep} · ${timeRange}`;
    }

    function formatFullLessonMeta(item) {
        const t = UI_TEXT[currentLang];
        const d = item.drama || {};
        const ep = `${t.episodePrefix}${d.episode || 1}${t.episodeSuffix || ""}`;
        const ts = d.timestamp || "00:00";
        const endTs = d.end_timestamp ? `–${d.end_timestamp}` : "";
        return `${getDramaPureTitle(item)} · ${ep} · ${ts}${endTs} ｜ ${t.durationPrefix}: ${getLoc(item.duration)}`;
    }

    function truncateTextToSelectWidth(selectEl, fullText) {
        const text = String(fullText || "");
        if (!selectEl) return text;
        const rectWidth = selectEl.clientWidth || selectEl.getBoundingClientRect().width || 0;
        const maxPx = Math.max(80, rectWidth - 40);
        const cs = window.getComputedStyle(selectEl);
        const ctx = _measureCanvas.getContext("2d");
        if (!ctx || maxPx <= 0) return text;

        ctx.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
        if (ctx.measureText(text).width <= maxPx) {
            return text;
        }

        const ellipsis = "...";
        let lo = 0, hi = text.length;
        while (lo < hi) {
            const mid = Math.ceil((lo + hi) / 2);
            const cand = text.slice(0, mid).trimEnd() + ellipsis;
            if (ctx.measureText(cand).width <= maxPx) lo = mid;
            else hi = mid - 1;
        }
        return (lo > 0 ? text.slice(0, lo).trimEnd() : "") + ellipsis;
    }

    function applyDropdownEllipsis() {
        ["level-picker", "topic-picker", "drama-name-picker", "ep-time-picker"].forEach(id => {
            const el = document.getElementById(id);
            if (!el) return;
            Array.from(el.options).forEach(opt => {
                const raw = opt.dataset.fullText || opt.textContent;
                opt.dataset.fullText = raw;
                opt.title = raw;
                opt.textContent = truncateTextToSelectWidth(el, raw);
            });
        });
    }

    // 核心联动过滤函数：根据指定维度掩码过滤有视频片段的数据
    function queryLessons({ level = selectedLevel, topicKey = selectedTopicKey, dramaKey = selectedDramaKey } = {}) {
        return ALL_LESSONS.filter(item => {
            if (level && item.level !== level) return false;
            if (topicKey && getTopicKey(item) !== topicKey) return false;
            if (dramaKey && getDramaKey(item) !== dramaKey) return false;
            return true;
        });
    }

    function pauseAndClearAudio() {
        ["player-normal", "player-slow"].forEach(id => {
            const el = document.getElementById(id);
            if (el) {
                if (!el.paused) el.pause();
                el.removeAttribute("src");
                el.load();
            }
        });
    }

    // 交互场景 A/B/C 双向自适应状态校正：
    // 1. 选某电视剧 -> 大类下拉只显示该剧拥有的大类，无片段的大类自动隐藏；
    // 2. 选某大类 -> 小类下拉只显示该大类下有视频的小类，电视剧只显示该大类下的剧；
    // 3. 选某小类 -> 电视剧与 EP/时间自动收敛到该小类下的范围。
    function reconcileFilters(changedField) {
        if (changedField === "level") {
            if (selectedTopicKey && selectedLevel && !selectedTopicKey.startsWith(`${selectedLevel}:`)) {
                selectedTopicKey = "";
            }
            if (selectedDramaKey && queryLessons({ level: selectedLevel, topicKey: selectedTopicKey, dramaKey: selectedDramaKey }).length === 0) {
                if (queryLessons({ level: selectedLevel, topicKey: "", dramaKey: selectedDramaKey }).length > 0) {
                    selectedTopicKey = "";
                } else {
                    selectedDramaKey = "";
                }
            }
        } else if (changedField === "topic") {
            if (selectedTopicKey) {
                const topicLvl = selectedTopicKey.split(":")[0];
                if (selectedLevel && selectedLevel !== topicLvl) {
                    selectedLevel = topicLvl;
                }
            }
            if (selectedDramaKey && queryLessons({ level: selectedLevel, topicKey: selectedTopicKey, dramaKey: selectedDramaKey }).length === 0) {
                selectedDramaKey = "";
            }
        } else if (changedField === "drama") {
            if (selectedDramaKey) {
                // 若当前选中的大类在该电视剧下不存在，自动清掉大类以展示该剧全部可用大类
                if (selectedLevel && queryLessons({ level: selectedLevel, topicKey: "", dramaKey: selectedDramaKey }).length === 0) {
                    selectedLevel = "";
                    selectedTopicKey = "";
                } else if (selectedTopicKey && queryLessons({ level: selectedLevel, topicKey: selectedTopicKey, dramaKey: selectedDramaKey }).length === 0) {
                    selectedTopicKey = "";
                }
            }
        }
    }

    function onLevelChange(val) {
        pauseAndClearAudio();
        selectedLevel = val;
        reconcileFilters("level");
        lastQuizResult = null;
        renderAll();
    }

    function onTopicChange(val) {
        pauseAndClearAudio();
        selectedTopicKey = val;
        reconcileFilters("topic");
        lastQuizResult = null;
        renderAll();
    }

    function onDramaChange(val) {
        pauseAndClearAudio();
        selectedDramaKey = val;
        reconcileFilters("drama");
        lastQuizResult = null;
        renderAll();
    }

    function onClipChange(lid) {
        pauseAndClearAudio();
        currentLessonId = lid;
        lastQuizResult = null;
        renderAll();
    }

    function resetFilters() {
        pauseAndClearAudio();
        selectedLevel = "";
        selectedTopicKey = "";
        selectedDramaKey = "";
        currentLessonId = ALL_LESSONS.length > 0 ? ALL_LESSONS[0].id : null;
        lastQuizResult = null;
        renderAll();
    }

    function renderSelectors() {
        const t = UI_TEXT[currentLang];
        document.getElementById("lbl-level").innerText = t.levelLabel;
        document.getElementById("lbl-topic").innerText = t.topicLabel;
        document.getElementById("lbl-drama-name").innerText = t.dramaNameLabel;
        document.getElementById("lbl-ep-time").innerText = t.epTimeLabel;
        document.getElementById("btn-reset-filters").innerText = t.resetFilters;

        // 1. 计算可选【大类】：受当前已选电视剧（及小类）约束，仅显示有视频片段的大类，没有的自动隐藏
        const lessonsForLevels = queryLessons({ level: "", topicKey: selectedTopicKey, dramaKey: selectedDramaKey });
        const levelCounts = new Map();
        lessonsForLevels.forEach(item => {
            levelCounts.set(item.level, (levelCounts.get(item.level) || 0) + 1);
        });
        const visibleLevels = AVAILABLE_LEVELS.filter(lvl => levelCounts.has(lvl));
        if (selectedLevel && !levelCounts.has(selectedLevel)) {
            selectedLevel = "";
        }

        const levelPicker = document.getElementById("level-picker");
        const levelOptions = [
            `<option value="" data-full-text="${escapeHtml(`${t.allLevels} (${lessonsForLevels.length})`)}" ${selectedLevel === "" ? "selected" : ""}>${escapeHtml(`${t.allLevels} (${lessonsForLevels.length})`)}</option>`
        ].concat(visibleLevels.map(lvl => {
            const label = `${getLevelName(lvl)} (${levelCounts.get(lvl)})`;
            return `<option value="${escapeHtml(lvl)}" data-full-text="${escapeHtml(label)}" ${lvl === selectedLevel ? "selected" : ""}>${escapeHtml(label)}</option>`;
        }));
        levelPicker.innerHTML = levelOptions.join("");
        document.getElementById("cnt-level").innerText = `${visibleLevels.length}`;

        // 2. 计算可选【15个小类】：受当前大类 + 电视剧约束，仅显示有视频的小类
        const lessonsForTopics = queryLessons({ level: selectedLevel, topicKey: "", dramaKey: selectedDramaKey });
        const topicMap = new Map();
        lessonsForTopics.forEach(item => {
            const k = getTopicKey(item);
            if (!topicMap.has(k)) {
                topicMap.set(k, {
                    key: k,
                    level: item.level,
                    topicNo: Number(item.topic_no || 1),
                    sample: item,
                    count: 0
                });
            }
            topicMap.get(k).count += 1;
        });

        const levelRank = { level1: 0, level2: 1, level3: 2, level4: 3, level5: 4 };
        const visibleTopics = Array.from(topicMap.values()).sort((a, b) => {
            const ra = levelRank[a.level] ?? 50;
            const rb = levelRank[b.level] ?? 50;
            if (ra !== rb) return ra - rb;
            return a.topicNo - b.topicNo;
        });
        if (selectedTopicKey && !topicMap.has(selectedTopicKey)) {
            selectedTopicKey = "";
        }

        const includeLvlPrefix = !selectedLevel;
        const topicPicker = document.getElementById("topic-picker");
        const topicOptions = [
            `<option value="" data-full-text="${escapeHtml(`${t.allTopics} (${lessonsForTopics.length})`)}" ${selectedTopicKey === "" ? "selected" : ""}>${escapeHtml(`${t.allTopics} (${lessonsForTopics.length})`)}</option>`
        ].concat(visibleTopics.map(tp => {
            const label = `${getTopicDisplayLabel(tp.sample, includeLvlPrefix)} (${tp.count})`;
            return `<option value="${escapeHtml(tp.key)}" data-full-text="${escapeHtml(label)}" ${tp.key === selectedTopicKey ? "selected" : ""}>${escapeHtml(label)}</option>`;
        }));
        topicPicker.innerHTML = topicOptions.join("");
        document.getElementById("cnt-topic").innerText = `${visibleTopics.length}`;

        // 3. 计算可选【电视剧名称】：受当前大类 + 小类约束，仅显示有匹配片段的电视剧
        const lessonsForDramas = queryLessons({ level: selectedLevel, topicKey: selectedTopicKey, dramaKey: "" });
        const dramaMap = new Map();
        lessonsForDramas.forEach(item => {
            const dk = getDramaKey(item);
            if (!dramaMap.has(dk)) {
                dramaMap.set(dk, {
                    key: dk,
                    title: getDramaPureTitle(item),
                    count: 0
                });
            }
            dramaMap.get(dk).count += 1;
        });
        const visibleDramas = Array.from(dramaMap.values()).sort((a, b) => a.title.localeCompare(b.title, "zh-Hans-CN"));
        if (selectedDramaKey && !dramaMap.has(selectedDramaKey)) {
            selectedDramaKey = "";
        }

        const dramaPicker = document.getElementById("drama-name-picker");
        const dramaOptions = [
            `<option value="" data-full-text="${escapeHtml(`${t.allDramas} (${visibleDramas.length})`)}" ${selectedDramaKey === "" ? "selected" : ""}>${escapeHtml(`${t.allDramas} (${visibleDramas.length})`)}</option>`
        ].concat(visibleDramas.map(dr => {
            const label = `${dr.title} (${dr.count})`;
            return `<option value="${escapeHtml(dr.key)}" data-full-text="${escapeHtml(label)}" ${dr.key === selectedDramaKey ? "selected" : ""}>${escapeHtml(label)}</option>`;
        }));
        dramaPicker.innerHTML = dramaOptions.join("");
        document.getElementById("cnt-drama").innerText = `${visibleDramas.length}`;

        // 4. 计算最终匹配的【EP / 时间戳】列表
        const matchedClips = queryLessons();
        const epTimePicker = document.getElementById("ep-time-picker");
        document.getElementById("cnt-clip").innerText = `${matchedClips.length}`;
        document.getElementById("filter-summary").innerHTML = t.summaryFmt(matchedClips.length, ALL_LESSONS.length);

        const briefEl = document.getElementById("level-brief");
        const briefText = getLevelBrief(selectedLevel);
        if (briefText) {
            briefEl.style.display = "block";
            briefEl.innerText = briefText;
        } else {
            briefEl.style.display = "none";
        }

        if (matchedClips.length === 0) {
            currentLessonId = null;
            epTimePicker.innerHTML = "";
            epTimePicker.disabled = true;
            requestAnimationFrame(applyDropdownEllipsis);
            return null;
        }

        epTimePicker.disabled = false;
        let activeLesson = matchedClips.find(x => x.id === currentLessonId) || matchedClips[0];
        currentLessonId = activeLesson.id;

        const includeDramaHint = !selectedDramaKey;
        epTimePicker.innerHTML = matchedClips.map(item => {
            const label = formatEpTimeOption(item, includeDramaHint);
            return `<option value="${escapeHtml(item.id)}" data-full-text="${escapeHtml(label)}" ${item.id === currentLessonId ? "selected" : ""}>${escapeHtml(label)}</option>`;
        }).join("");

        requestAnimationFrame(applyDropdownEllipsis);
        return activeLesson;
    }

    function renderVideo(lesson) {
        const area = document.getElementById("video-area");
        const d = (lesson && lesson.drama) || {};
        const startSec = Number(d.youtube_start_sec || 0);
        const bvid = String(d.bvid || "").trim();
        const rawVid = String(d.youtube_video_id || "").trim();
        const isBili = d.platform === "bilibili" || /^BV[0-9A-Za-z]{10}$/i.test(bvid) || /^BV[0-9A-Za-z]{10}$/i.test(rawVid);

        if (isBili) {
            const cleanBvid = bvid || rawVid;
            const safeBvid = encodeURIComponent(cleanBvid);
            const tParam = startSec > 0 ? `&t=${startSec}` : "";
            const watchUrl = d.youtube_url || `https://www.bilibili.com/video/${safeBvid}${startSec > 0 ? `?t=${startSec}` : ""}`;
            area.innerHTML = `
                <div class="video-wrapper">
                    <iframe
                        src="https://player.bilibili.com/player.html?bvid=${safeBvid}&p=1&danmaku=0${tParam}"
                        title="Bilibili scene player"
                        scrolling="no"
                        border="0"
                        frameborder="no"
                        framespacing="0"
                        allowfullscreen="true">
                    </iframe>
                </div>
                <a class="video-fallback-link" href="${escapeHtml(watchUrl)}" target="_blank" rel="noopener noreferrer">
                    ${UI_TEXT[currentLang].videoWatchDirect} (Bilibili)
                </a>
            `;
            return;
        }

        if (!rawVid) {
            area.innerHTML = `<div class="video-placeholder">${UI_TEXT[currentLang].videoEmpty}</div>`;
            return;
        }
        const safeVid = encodeURIComponent(rawVid);
        const startParam = startSec > 0 ? `&start=${startSec}` : "";
        const watchTimeParam = startSec > 0 ? `&t=${startSec}s` : "";
        area.innerHTML = `
            <div class="video-wrapper">
                <iframe
                    src="https://www.youtube.com/embed/${safeVid}?rel=0${startParam}"
                    title="YouTube scene player"
                    referrerpolicy="strict-origin-when-cross-origin"
                    allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share"
                    allowfullscreen>
                </iframe>
            </div>
            <a class="video-fallback-link" href="https://www.youtube.com/watch?v=${safeVid}${watchTimeParam}" target="_blank" rel="noopener noreferrer">
                ${UI_TEXT[currentLang].videoWatchDirect} (YouTube)
            </a>
        `;
    }

    function renderAll() {
        const t = UI_TEXT[currentLang];
        document.documentElement.lang = currentLang;
        document.title = t.pageTitle;

        document.getElementById("btn-zh").classList.toggle("active", currentLang === "zh");
        document.getElementById("btn-en").classList.toggle("active", currentLang === "en");
        document.getElementById("btn-sv").classList.toggle("active", currentLang === "sv");
        document.getElementById("brand-trans").innerText = t.brandTrans;

        const lesson = renderSelectors();
        const contentEl = document.getElementById("lesson-content");
        const emptyEl = document.getElementById("empty-state");

        if (!lesson) {
            pauseAndClearAudio();
            contentEl.style.display = "none";
            emptyEl.style.display = "block";
            emptyEl.innerText = t.emptyState;
            return;
        }
        emptyEl.style.display = "none";
        contentEl.style.display = "";

        document.getElementById("badge").innerText = getLoc(lesson.badge);
        document.getElementById("title").innerText = getLoc(lesson.title);
        document.getElementById("subtitle").innerText = getLoc(lesson.subtitle);
        document.getElementById("meta").innerText = formatFullLessonMeta(lesson);

        document.getElementById("sec-video-title").innerText = t.videoTitle;
        renderVideo(lesson);

        document.getElementById("sec-context-title").innerText = t.contextTitle;
        document.getElementById("context-body").innerText = getLoc(lesson.context);

        document.getElementById("sec-audio-title").innerText = t.audioTitle;
        document.getElementById("label-normal-audio").innerText = t.normalAudio;
        document.getElementById("label-slow-audio").innerText = t.slowAudio;

        const pNorm = document.getElementById("player-normal");
        const pSlow = document.getElementById("player-slow");
        if (pNorm.getAttribute("src") !== lesson.audio.normal) {
            pNorm.setAttribute("src", lesson.audio.normal);
            pNorm.load();
        }
        if (pSlow.getAttribute("src") !== lesson.audio.slow) {
            pSlow.setAttribute("src", lesson.audio.slow);
            pSlow.load();
        }

        const btnPin = document.getElementById("btn-pinyin");
        const btnTr = document.getElementById("btn-trans");
        btnPin.innerText = t.togglePinyin;
        btnTr.innerText = t.toggleTrans;
        btnPin.classList.toggle("active", showPinyin);
        btnTr.classList.toggle("active", showTrans);

        const dlgContainer = document.getElementById("dialogue-list");
        dlgContainer.innerHTML = lesson.dialogue.map(line => {
            const roleClass = line.gender === "male" ? "speaker-male" : "speaker-female";
            const pinClass = showPinyin ? "" : "hidden";
            const trClass = showTrans ? "" : "hidden";
            return `
                <div class="dialogue-item ${roleClass}">
                    <div class="speaker-tag">${escapeHtml(getLoc(line.speaker))}</div>
                    <div class="pinyin-text ${pinClass}">${escapeHtml(line.pinyin || "")}</div>
                    <div class="zh-text">${escapeHtml(line.zh)}</div>
                    <div class="trans-text ${trClass}">${escapeHtml(getLoc(line))}</div>
                </div>
            `;
        }).join("");

        document.getElementById("culture-title").innerText = getLoc(lesson.culture_tip.title);
        document.getElementById("culture-body").innerText = getLoc(lesson.culture_tip.body);

        document.getElementById("sec-vocab-title").innerText = t.vocabTitle;
        document.getElementById("vocab-list").innerHTML = lesson.vocabulary.map(v => `
            <div class="vocab-card">
                <div class="vocab-header">
                    <span class="vocab-word">${escapeHtml(v.word)}</span>
                    <span class="vocab-pinyin">${escapeHtml(v.pinyin)}</span>
                    <span class="vocab-gloss">${escapeHtml(getLoc(v))}</span>
                </div>
                <div class="vocab-note">${escapeHtml(getLoc(v.note))}</div>
            </div>
        `).join("");

        document.getElementById("sec-quiz-title").innerText = t.quizTitle;
        renderQuizSection(lesson);
    }

    function renderQuizFeedback(lesson) {
        const fb = document.getElementById("quiz-feedback");
        if (!lesson || !lastQuizResult) {
            fb.style.display = "none";
            return;
        }
        fb.style.display = "block";
        if (lastQuizResult === "correct") {
            fb.style.background = "#dcfce7";
            fb.style.color = "#166534";
            fb.innerText = "✅ " + getLoc(lesson.quiz.explanation);
        } else {
            fb.style.background = "#fee2e2";
            fb.style.color = "#991b1b";
            fb.innerText = "❌ " + getLoc(lesson.quiz.retry_hint);
        }
    }

    function setLang(lang) {
        currentLang = lang;
        renderAll();
    }

    function toggleLayer(which) {
        if (which === "pinyin") showPinyin = !showPinyin;
        if (which === "trans") showTrans = !showTrans;
        renderAll();
    }

    function splitSentencesWithPunct(text) {
        const s = String(text || "").trim();
        if (!s) return [];
        const parts = s.match(new RegExp("[^。！？!?；;\\r\\n]+[。！？!?；;\\r\\n]?", "g"));
        return (parts || [s]).map(x => x.trim()).filter(Boolean);
    }

    function tokenizeSentence(sentence, targetWords) {
        const targets = Array.from(
            new Set((targetWords || []).map(w => String(w || "").trim()).filter(Boolean))
        ).sort((a, b) => b.length - a.length);
        if (!sentence) return [];
        const wordRe = new RegExp("[\\u4e00-\\u9fffA-Za-z0-9]");
        if (!targets.length) {
            return Array.from(sentence).map(ch => ({
                text: ch,
                isWord: wordRe.test(ch)
            }));
        }
        const bs = String.fromCharCode(92);
        const special = "-/\\^$*+?.()|[]{}";
        const escapeRegExp = s => {
            const str = String(s);
            let out = "";
            for (let i = 0; i < str.length; i++) {
                const ch = str[i];
                out += (special.indexOf(ch) !== -1 ? bs : "") + ch;
            }
            return out;
        };
        const patternParts = targets
            .map(t => escapeRegExp(t))
            .concat(["[\\u4e00-\\u9fff]", "[A-Za-z0-9]+", "[^\\u4e00-\\u9fffA-Za-z0-9]+"]);
        const re = new RegExp("(" + patternParts.join("|") + ")", "g");
        const tokens = [];
        let m;
        while ((m = re.exec(sentence)) !== null) {
            const tok = m[0];
            tokens.push({
                text: tok,
                isWord: wordRe.test(tok)
            });
        }
        return tokens;
    }

    function renderQuizSection(lesson) {
        const qEl = document.getElementById("quiz-question");
        const optsEl = document.getElementById("quiz-options");
        const fbEl = document.getElementById("quiz-feedback");
        const quiz = (lesson && lesson.quiz) || {};
        const qType = String(quiz.type || "multiple_choice").trim();

        if (qType === "vocab_pick") {
            fbEl.style.display = "none";
            const vp = (quiz.vocab_pick && typeof quiz.vocab_pick === "object") ? quiz.vocab_pick : {};
            const dialogue = Array.isArray(lesson.dialogue) ? lesson.dialogue : [];
            const autoPassage = dialogue
                .map(ln => String((ln && ln.zh) || "").trim())
                .filter(Boolean)
                .join(String.fromCharCode(10));
            const passage = String(vp.passage_zh || "").trim() || autoPassage;
            const sentences = splitSentencesWithPunct(passage);

            const vocabList = Array.isArray(lesson.vocabulary) ? lesson.vocabulary : [];
            const fallbackTargets = vocabList
                .map(v => String((v && v.word) || "").trim())
                .filter(Boolean);
            const rawTargets = Array.isArray(vp.target_words) && vp.target_words.length > 0
                ? vp.target_words
                : fallbackTargets;
            const targetSet = new Set(rawTargets.map(w => String(w || "").trim()).filter(Boolean));

            const promptText = (currentLang === "sv" ? vp.prompt_sv : vp.prompt_en)
                || vp.prompt_en
                || vp.prompt_sv
                || (currentLang === "zh"
                    ? "逐句点击下方中文台词中的词汇，判断是否为核心词（命中变绿、未命中变红，可随时重选，无需提交）。"
                    : (currentLang === "sv"
                        ? "Tryck på ord rad för rad för att hitta kärnord (grönt = rätt, rött = fel, ingen inlämning krävs)."
                        : "Tap words line by line to pick core vocabulary (green = hit, red = miss, no submit needed)."));

            qEl.innerText = promptText;
            optsEl.innerHTML = `
                <div id="vp-passage" class="vp-passage"></div>
                <div class="vp-meta">
                    <span id="vp-status"></span>
                    <button type="button" id="vp-reset-btn" class="vp-reset-btn">${
                        currentLang === "zh" ? "清除高亮" : (currentLang === "sv" ? "Rensa markering" : "Clear highlights")
                    }</button>
                </div>
            `;

            const passageEl = document.getElementById("vp-passage");
            const statusEl = document.getElementById("vp-status");
            const resetBtn = document.getElementById("vp-reset-btn");
            const tokenStates = new Map();
            let tokenCounter = 0;

            const updateStatus = () => {
                let hits = 0;
                let misses = 0;
                tokenStates.forEach(st => {
                    if (st === "hit") hits += 1;
                    else if (st === "miss") misses += 1;
                });
                if (currentLang === "zh") {
                    statusEl.innerText = `已命中核心词 ${hits} 个 · 未命中 ${misses} 个（核心词库共 ${targetSet.size} 个，可随时重选）`;
                } else if (currentLang === "sv") {
                    statusEl.innerText = `Träffade kärnord: ${hits} · Missade: ${misses} (${targetSet.size} kärnord totalt, byt fritt)`;
                } else {
                    statusEl.innerText = `Core hits: ${hits} · Misses: ${misses} (${targetSet.size} core words, tap anytime to re-pick)`;
                }
            };

            sentences.forEach((sent, sIdx) => {
                const lineDiv = document.createElement("div");
                lineDiv.className = "vp-line";
                const noLabel = document.createElement("span");
                noLabel.className = "vp-line-no";
                noLabel.textContent = `${sIdx + 1}.`;
                lineDiv.appendChild(noLabel);

                const tokens = tokenizeSentence(sent, Array.from(targetSet));
                tokens.forEach(tok => {
                    if (!tok.isWord) {
                        const pSpan = document.createElement("span");
                        pSpan.className = "vp-punct";
                        pSpan.textContent = tok.text;
                        lineDiv.appendChild(pSpan);
                        return;
                    }
                    const key = tokenCounter++;
                    const span = document.createElement("span");
                    span.className = "vp-token";
                    span.textContent = tok.text;
                    span.addEventListener("click", () => {
                        const isCore = targetSet.has(tok.text);
                        const prev = tokenStates.get(key);
                        if (isCore) {
                            span.classList.remove("miss");
                            span.classList.add("hit");
                            tokenStates.set(key, "hit");
                        } else {
                            if (prev === "miss") {
                                span.classList.remove("miss");
                                tokenStates.delete(key);
                            } else {
                                span.classList.remove("hit");
                                span.classList.add("miss");
                                tokenStates.set(key, "miss");
                            }
                        }
                        updateStatus();
                    });
                    lineDiv.appendChild(span);
                });
                passageEl.appendChild(lineDiv);
            });

            if (resetBtn) {
                resetBtn.addEventListener("click", () => {
                    tokenStates.clear();
                    passageEl.querySelectorAll(".vp-token").forEach(el => el.classList.remove("hit", "miss"));
                    updateStatus();
                });
            }
            updateStatus();
            return;
        }

        qEl.innerText = getLoc(quiz.question);
        const options = Array.isArray(quiz.options) ? quiz.options : [];
        optsEl.innerHTML = options.map((opt, idx) => `
            <button class="quiz-opt" onclick="checkAnswer(${idx})">${escapeHtml(getLoc(opt))}</button>
        `).join("");
        renderQuizFeedback(lesson);
    }

    function checkAnswer(selected) {
        const lesson = ALL_LESSONS.find(x => x.id === currentLessonId);
        if (!lesson) return;
        lastQuizResult = (selected === lesson.quiz.correct_index) ? "correct" : "wrong";
        renderQuizFeedback(lesson);
    }

    function escapeHtml(str) {
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    }

    window.addEventListener("resize", applyDropdownEllipsis);
    renderAll();
</script>
</body>
</html>
""".replace("__LESSONS_JSON__", lessons_json_str.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")) \
.replace("__LEVELS_JSON__", levels_json_str.replace("<", "\\u003c")) \
.replace("__TOPIC_CATALOG_JSON__", topic_catalog_json_str.replace("<", "\\u003c"))

    output_html.parent.mkdir(parents=True, exist_ok=True)
    with open(output_html, "w", encoding="utf-8") as f:
        f.write(html_template)
    print(f"🌐 主页面已生成: {output_html} (包含 {len(payload)} 条剧集课程，级别: {levels})")


async def main():
    parser = argparse.ArgumentParser(description="动态读取已抓取课程并生成交互页面")
    parser.add_argument("--level", default="all", help="过滤纳入页面的级别（默认 all，页面内可切换）")
    parser.add_argument("--skip-tts", action="store_true", help="跳过 TTS 合成（仅复用已有音频缓存）")
    args = parser.parse_args()

    lessons = load_fetched_lessons(level_filter=args.level)
    levels = discover_available_levels(lessons)
    audio_map = await prepare_all_audio(lessons, skip_tts=args.skip_tts)
    build_html(lessons, levels, audio_map, OUT_SITE_DIR / "index.html")
    print(f"\n🎉 页面构建完成！请运行: python3 -m http.server 8080 --directory {OUT_SITE_DIR}")


if __name__ == "__main__":
    asyncio.run(main())
