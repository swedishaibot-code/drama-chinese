# -*- coding: utf-8 -*-
"""
build_noun_lexicons.py
生成并增量扩充（供 fetch_lessons.py 使用）：
1) 词边界过滤库: drama_cache/boundary_filter_lexicon.json (核心：超大边界词清单，用于“减法切分”提取 Non-Expression 残余核心词)
2) 高频独立名词库: drama_cache/high_freq_nouns_lexicon.json
3) 外部自动大批量扩充名词库: drama_cache/custom_nouns.json（仅沉淀真实字幕或高质量词典验证过的词条，剔除笛卡尔拼接与百科切片噪音）

种子词表统一存放在 drama_cache/default_seeds.json，避免在代码中硬编码长词表。
已收口至 drama_cache/ 单一词库体系（不再依赖或生成 drama_data/）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Optional
from urllib import parse, request

try:
    import jieba  # type: ignore
except ImportError:
    jieba = None

try:
    from pypinyin import pinyin as _pypinyin, Style as _PyPinyinStyle  # type: ignore
except ImportError:
    _pypinyin = None
    _PyPinyinStyle = None

CACHE_ROOT = Path("drama_cache")
DEFAULT_SEEDS_PATH = CACHE_ROOT / "default_seeds.json"
BOUNDARY_LEXICON_PATH = CACHE_ROOT / "boundary_filter_lexicon.json"
HIGH_FREQ_NOUNS_PATH = CACHE_ROOT / "high_freq_nouns_lexicon.json"
CUSTOM_NOUNS_PATH = CACHE_ROOT / "custom_nouns.json"
OUT_ROOT = Path("drama_fetched")

CHINESE_WORD_RE = re.compile(r"[\u4e00-\u9fff]+")
PURE_CN_2_6_RE = re.compile(r"^[\u4e00-\u9fff]{2,6}$")

# 超大边界词库（用于剔除边界词后切分出 2~4 字高信息量 Non-Expression 核心词块）
INITIAL_SEEDS_PAYLOAD: dict[str, Any] = {
    "version": 2,
    "stop_tokens": ["一下", "一些", "一会儿", "一切", "一半", "一口", "一同", "一向", "一味", "一回", "一场", "一块", "一声", "一如既往", "一定", "一并", "一律", "一心", "一意", "一手", "一旦", "一样", "一概", "一次", "一步", "一点", "一生", "一番", "一直", "一眼", "一般", "一起", "一路", "一身", "一辈子", "一遍", "一阵", "一齐", "万一", "万万", "万不可", "三个", "上午", "上去", "上来", "上百年来", "你的", "我的", "他的", "她的", "它的", "我们的", "你们的", "他们的", "父亲", "母亲", "爹爹", "娘亲", "哥哥", "姐姐", "弟弟", "妹妹", "爷爷", "奶奶", "颇有", "甚有", "素有", "向有", "常有", "略有", "极具", "也是", "却是", "便是", "正是", "乃是", "皆是", "下午", "下半辈子", "下去", "下场", "下来", "不仅", "不会", "不但", "不信", "不值得", "不光", "不只", "不对", "不少", "不想", "不愿", "不懂", "不敢", "不料", "不是", "不然", "不理", "不用", "不睬", "不知", "不管", "不肯", "不能", "不行", "不要", "不见", "不论", "不该", "不过", "不配", "不错", "不顾", "与其", "专门", "世上", "世人", "世间", "东西", "两个", "中午", "中止", "为了", "为什么", "为啥", "为着", "主意", "乃至", "之上", "之下", "之中", "之内", "之初", "之前", "之后", "之外", "之所以", "之时", "之末", "之间", "之际", "也就是说", "也罢", "也许", "买的", "了解", "争论", "事件", "事儿", "事实上", "事情", "于是", "互相", "交代", "交谈", "产生", "亲口", "亲手", "亲眼", "亲耳", "亲自", "人家", "人间", "什么", "今夜", "今天", "今年", "今日", "介意", "仍旧", "仍然", "从不", "从未", "从来", "从而", "他们", "他处", "他日", "以上", "以下", "以为", "以便", "以免", "以内", "以前", "以及", "以后", "以外", "以来", "仰慕", "价值", "任何", "任凭", "仿佛", "休得", "休矣", "休要", "众人", "众多", "伤心", "估计", "伺候", "似乎", "但是", "位置", "低估", "住口", "住的", "体谅", "何事", "何人", "何以", "何况", "何地", "何堪", "何处", "何妨", "何尝", "何必", "何故", "何时", "何曾", "何止", "何物", "何苦", "何须", "作用", "你们", "佩服", "侍奉", "依据", "依旧", "依照", "保护", "保证", "信任", "倒是", "倘若", "借口", "倾听", "假使", "假如", "假若", "偏偏", "做的", "停止", "偶尔", "偷偷", "偷听", "傍晚", "光阴", "免得", "全然", "全部", "八成", "关于", "关心", "兴许", "其人", "其实", "再说", "冲着", "决定", "况且", "准备", "凌晨", "几个", "几乎", "几何", "几倍", "几时", "几许", "凡间", "凭借", "凭着", "出卖", "出去", "出发", "出来", "出现", "分外", "分明", "切不可", "切勿", "切莫", "切记", "列位", "刚刚", "刚才", "刚要", "刚说", "别人", "别处", "到底", "到达", "刹那", "前些天", "前人", "前几天", "前天", "前年", "前往", "前阵子", "办法", "功夫", "务必", "动身", "势必", "勉强", "包容", "化作", "十分", "千万", "千百年来", "半夜", "半晌", "半辈子", "协助", "单独", "危矣", "即使", "即便", "却也", "历年", "历来", "压根", "厌恶", "原因", "原本", "原谅", "去了", "去年", "及其", "双倍", "双方", "反倒", "反对", "反而", "反问", "发火", "发生", "发脾气", "发誓", "变成", "古人", "另外", "只不过", "只怕", "只是", "只有", "只要", "叮嘱", "可以", "可是", "可见", "吃的", "各位", "各自", "同意", "后人", "后天", "后悔", "后果", "向来", "向来如此", "向着", "否则", "吩咐", "含义", "听到", "听听", "听懂", "听清", "听见", "听说", "听闻", "启禀", "启程", "吵架", "吾等", "告知", "告诉", "周围", "命令", "咱们", "哀求", "哪个", "哪些", "哪儿", "哪怕", "哪种", "哪边", "哪里", "唯恐", "商量", "啥玩意", "喜欢", "喜爱", "喝的", "嘱咐", "四周", "回去", "回头", "回报", "回来", "回禀", "因为", "因此", "因而", "固然", "在下", "在乎", "地方", "地步", "坚持", "境地", "处所", "外人", "多亏", "多半", "多少", "夜晚", "夜里", "大半", "大后天", "大家", "大批", "大概", "大约", "大致", "大量", "天下", "央求", "失望", "奢望", "奴婢", "奴才", "她们", "好像", "好吧", "好在", "好多", "如今", "如常", "如果", "姑且", "委屈", "姿态", "嫉妒", "孰料", "宁可", "宁愿", "它们", "守护", "安心", "安排", "完全", "宛如", "实在", "实际上", "审问", "害怕", "宽心", "宽恕", "对于", "对着", "对面", "导致", "将要", "小看", "少数", "尔等", "尘世", "尚且", "尤其", "就是", "就算", "就要", "尽管", "局势", "局面", "居然", "岁月", "岂不", "岂会", "岂敢", "岂料", "岂有", "岂能", "岂非", "崇拜", "工夫", "差一点", "差点", "已经", "希望", "帮助", "帮忙", "常常", "常年", "干脆", "平白", "年代", "并且", "幸亏", "幸好", "应承", "底细", "开始", "开心", "开来", "引起", "归根结底", "当下", "当中", "当作", "当前", "当日", "彻底", "彼人", "彼处", "彼此", "彼等", "往年", "往往", "往日", "待会儿", "徒然", "得了吧", "微臣", "心思", "心疼", "必定", "必然", "必须", "忘掉", "忘记", "忧虑", "快乐", "快要", "念头", "忽然", "怀念", "怀疑", "怎么", "怎么办", "怎么样", "怎么着", "怎样", "思念", "怨不得", "怪不得", "总之", "总是", "总算", "总而言之", "恐怕", "恐惧", "恨不得", "恳求", "恼火", "悄悄", "悲伤", "情况", "情形", "情愿", "想到", "想念", "想法", "想起", "愈发", "愉快", "意义", "意味", "意思", "感到", "感激", "感觉", "感谢", "愤怒", "愿意", "慌张", "慢慢", "憋屈", "成为", "成效", "成果", "我们", "我等", "或者", "或许", "截至", "所以", "所以说", "所有", "手段", "打从", "打听", "打算", "托词", "承诺", "抛弃", "护卫", "报答", "抵达", "担心", "担忧", "拌嘴", "拒绝", "拜托", "拯救", "拷问", "持续", "指望", "按照", "换句话说", "推辞", "插嘴", "搭救", "撒谎", "操心", "改天", "改日", "放弃", "放心", "故意", "故而", "效果", "救援", "敬佩", "整夜", "整年", "整日", "斗嘴", "料想", "断不可", "方向", "方式", "方才", "方法", "方面", "旁人", "旁边", "无故", "无数", "无端", "无论", "既已", "既然", "早上", "早晚", "早晨", "时候", "时分", "时刻", "时常", "时间", "明夜", "明天", "明年", "明日", "明明", "明显", "明白", "昔日", "昨夜", "昨天", "昨日", "是因为", "显然", "晓得", "晚上", "景仰", "暂且", "暗暗", "更加", "曾经", "有些", "有时", "有朝一日", "有点", "有生之年", "有的", "望着", "朝着", "本官", "本宫", "本小姐", "本少", "本座", "本来", "本王", "权且", "来了", "来历", "来日", "极为", "极其", "果然", "果真", "架势", "某事", "某些", "某人", "某处", "样子", "根据", "根本", "根源", "格外", "模样", "次日", "欺骗", "正因为", "正在", "此人", "此地", "此处", "此外", "殊不知", "殊料", "毕竟", "毛病", "汇报", "汝等", "没有", "沿着", "法子", "涉及", "深夜", "清晨", "渐渐", "渴望", "源头", "点子", "热爱", "焦虑", "然而", "照料", "照顾", "爽快", "片刻", "特别", "特地", "特意", "状况", "状态", "犹如", "犹豫", "独自", "猛然", "猜测", "猜疑", "玩的", "现在", "现如今", "理由", "理解", "甘愿", "甚为", "甚好", "甚是", "甚至", "生怕", "生气", "用处", "用的", "田地", "由于", "由头", "略微", "略懂", "略知", "痛快", "痛苦", "白昼", "白白", "的是", "的确", "盘问", "目前", "盯着", "直到", "直至", "相信", "相助", "相当", "盼望", "省得", "省心", "看到", "看清", "看的", "看看", "看着", "看破", "看穿", "看见", "看轻", "看透", "看重", "真的", "眼下", "着实", "着急", "瞧不起", "瞧瞧", "瞧见", "瞪着", "瞬间", "知道", "硬是", "确实", "神情", "神色", "禀报", "离去", "离开", "程度", "稍微", "究竟", "穿的", "穿过", "突然", "立刻", "立即", "竞然", "竟然", "答应", "简直", "算了吧", "算作", "素日", "素来", "索性", "紧张", "纠结", "纵使", "纵然", "终于", "终局", "终日", "终止", "终究", "经常", "经过", "结局", "结束", "结果", "绕过", "绝对", "绝望", "统统", "继续", "缓缓", "缘故", "罢了", "罢了罢了", "羡慕", "翌日", "老夫", "老是", "老朽", "老身", "考虑", "而且", "而已", "聆听", "聊天", "肯定", "背叛", "背后", "能够", "脸色", "臣妾", "自从", "自古以来", "自己", "自打", "至于", "致谢", "舍弃", "良久", "若是", "范围", "莫不是", "莫怪", "莫要", "莫非", "虽然", "虽说", "行吧", "表情", "要不", "要不然", "要么", "要是", "见了", "视为", "觉得", "计划", "计较", "认为", "认得", "认识", "讨厌", "讨论", "议论", "记得", "讲话", "许多", "诚然", "询问", "说白了", "说的", "说话", "说谎", "说过", "请求", "诸位", "谁家", "谁料", "谁知", "谈话", "谢罪", "质问", "贫僧", "贫道", "赔礼", "赞成", "赶往", "起来", "起誓", "趁着", "越发", "越来越", "足下", "足矣", "足见", "跟前", "路过", "身旁", "身边", "转告", "转眼", "过几天", "过去", "过来", "近日", "还是", "这下", "这个", "这么", "这么些", "这么点", "这些", "这会儿", "这儿", "这样", "这段时间", "这种", "这类", "这边", "这里", "这阵子", "进去", "进来", "连日", "迟早", "追问", "逆着", "逐渐", "途径", "通知", "通过", "通通", "造成", "道歉", "那下", "那个", "那么", "那么些", "那么点", "那些", "那会儿", "那儿", "那样", "那种", "那类", "那边", "那里", "部分", "鄙人", "酬谢", "针对", "门路", "闭嘴", "问候", "问题", "阁下", "附近", "除了", "除却", "除去", "除此之外", "除非", "险些", "随便", "随意", "随手", "随着", "隐瞒", "隔壁", "难怪", "难过", "霎时间", "非常", "靠着", "面前", "顶嘴", "顺便", "顺着", "须臾", "顿时", "颇为", "饶恕", "马上", "骤然", "高估", "高兴", "黄昏"],
    "edge_chars": ["上", "下", "不", "与", "丢", "个", "中", "为", "举", "乃", "么", "之", "乎", "乐", "也", "买", "了", "事", "些", "仍", "从", "他", "令", "件", "休", "但", "位", "何", "你", "使", "依", "侧", "俱", "俺", "借", "偷", "催", "全", "兮", "关", "其", "内", "再", "写", "凭", "刚", "别", "刷", "刺", "前", "剪", "副", "勿", "卖", "卧", "即", "却", "卿", "去", "又", "及", "双", "只", "叫", "可", "右", "吃", "各", "同", "名", "后", "吐", "向", "吗", "吞", "吧", "听", "吸", "吹", "吾", "呀", "呐", "呗", "呢", "和", "咬", "咱", "咸", "哀", "哇", "哈", "哉", "哟", "哦", "哪", "哭", "哼", "唉", "唱", "啊", "啦", "喂", "喊", "喜", "喝", "嗯", "嘛", "嘿", "噻", "嚼", "回", "在", "场", "均", "坐", "块", "堆", "声", "外", "夺", "套", "她", "好", "孤", "它", "寡", "射", "将", "尔", "尚", "尤", "左", "已", "带", "帮", "底", "开", "张", "彼", "往", "很", "忘", "快", "念", "怒", "怕", "思", "总", "恨", "悉", "想", "愁", "我", "或", "戴", "才", "打", "扔", "扫", "扶", "批", "把", "抓", "抢", "抬", "拉", "拾", "拿", "挂", "按", "挺", "捡", "换", "推", "握", "摆", "摸", "擦", "放", "救", "教", "敲", "旁", "无", "是", "更", "曾", "最", "有", "朕", "望", "朝", "未", "本", "杀", "条", "来", "极", "某", "样", "欠", "次", "此", "步", "每", "汝", "没", "沿", "洗", "游", "滴", "点", "焉", "照", "爱", "片", "甚", "由", "画", "番", "的", "皆", "盯", "省", "看", "真", "着", "睡", "瞒", "瞧", "瞪", "矣", "砍", "砸", "碰", "种", "租", "穿", "立", "站", "笑", "等", "答", "类", "系", "给", "缝", "罢", "群", "者", "而", "耳", "聊", "背", "脱", "自", "花", "莫", "藏", "被", "见", "让", "记", "讲", "该", "说", "请", "读", "谁", "谈", "谢", "贴", "赔", "赚", "走", "赶", "趁", "趟", "跑", "跟", "跳", "踏", "踢", "踩", "躲", "躺", "辞", "过", "迎", "还", "这", "追", "送", "逃", "遍", "避", "那", "都", "醒", "里", "锁", "闭", "问", "间", "闻", "阵", "陪", "随", "露", "非", "靠", "顶", "顺", "颇", "飞", "骗"],
    "verb_suffixes": ["一下", "一些", "一回", "一声", "一次", "一点", "一番", "一眼", "一遍", "一阵", "上去", "上头", "上来", "上面", "下去", "下头", "下来", "下面", "不下", "不了", "不住", "不到", "不动", "不懂", "不清", "不见", "不起", "不过", "中间", "之中", "之内", "之外", "之间", "出来", "前面", "右边", "后面", "回去", "回来", "外头", "外面", "左边", "开来", "得下", "得了", "得住", "得到", "得动", "得懂", "得清", "得见", "得起", "得过", "拢来", "旁边", "背后", "起来", "跟前", "过去", "过来", "进去", "里头", "里面", "面前", "么", "也", "买", "了", "住", "做", "关", "到", "去", "叫", "吃", "吗", "吧", "听", "呀", "呗", "呢", "哇", "哈", "哉", "哦", "啊", "啦", "喝", "嗯", "嘛", "好", "完", "开", "想", "成", "找", "拿", "掉", "是", "有", "来", "死", "活", "烂", "看", "着", "矣", "破", "碎", "穿", "答", "给", "罢", "耳", "要", "见", "让", "说", "走", "跑", "过", "透", "问"],
    "common_nouns": {
        "门口": {"en": "doorway / entrance", "sv": "dörröppning / entré"},
        "牛奶": {"en": "milk", "sv": "mjölk"},
        "电话": {"en": "phone / phone call", "sv": "telefon / telefonsamtal"},
        "微信": {"en": "WeChat", "sv": "WeChat"},
        "咖啡": {"en": "coffee", "sv": "kaffe"},
        "奶茶": {"en": "milk tea / bubble tea", "sv": "mjölkte"},
        "外卖": {"en": "takeout / food delivery", "sv": "hämtmat"},
        "快递": {"en": "express delivery / parcel", "sv": "paket / leverans"},
        "公司": {"en": "company / office", "sv": "företag / kontor"},
        "老板": {"en": "boss", "sv": "chef"},
        "同事": {"en": "colleague", "sv": "kollega"},
        "朋友": {"en": "friend", "sv": "vän"},
        "同学": {"en": "classmate", "sv": "klasskamrat"},
        "秘密": {"en": "secret", "sv": "hemlighet"},
        "真相": {"en": "the truth", "sv": "sanningen"},
        "证据": {"en": "evidence / proof", "sv": "bevis"},
        "线索": {"en": "clue / lead", "sv": "ledtråd"},
        "结局": {"en": "ending", "sv": "slut"},
    },
    "seed_lexicon_nouns": {
        "热搜": {"en": "trending search topic", "sv": "trendande ämne"},
        "人设": {"en": "public persona / character image", "sv": "offentlig image"},
        "前任": {"en": "ex-partner", "sv": "ex"},
        "误会": {"en": "misunderstanding", "sv": "missförstånd"},
        "江湖": {"en": "jianghu (martial arts / itinerant world)", "sv": "jianghu (kampsportsvärlden)"},
        "朝堂": {"en": "imperial court", "sv": "kejserliga hovet"},
        "服化道": {"en": "costumes, makeup, and props", "sv": "kostym, smink och rekvisita"},
        "老太爷": {"en": "old master / patriarch", "sv": "gamle husbonden / patriark"},
        "刚正不阿": {"en": "upright and incorruptible", "sv": "rättrådig och omutlig"},
        "诗礼传家": {"en": "family tradition of poetry and etiquette", "sv": "familjetradition av poesi och etikett"},
        "清名": {"en": "clean reputation / good name", "sv": "gott rykte"},
        "志士": {"en": "person of high ideals / patriot", "sv": "idealist / patriot"},
    },
}

FALLBACK_BULK_NOUNS: dict[str, tuple[str, str, str]] = {
    "圣旨": ("imperial edict", "kejsarpåbud", "古装宫廷"),
    "奏折": ("memorial to the throne", "inlagor till tronen", "古装官场"),
    "朝廷": ("imperial court", "kejsarhovet", "古装官场"),
    "御书房": ("imperial study", "kejsarens studerkammare", "古装宫廷"),
    "冷宫": ("cold palace", "det kalla palatset", "古装宫廷"),
    "凤印": ("empress's seal", "kejsarinnans sigill", "古装宫廷"),
    "玉玺": ("imperial jade seal", "kejserligt jadesigill", "古装宫廷"),
    "兵符": ("military tally", "militärt sigill / fälttecken", "古装军事"),
    "官银": ("official silver ingot", "statligt silver", "古装官场"),
    "俸禄": ("official salary / stipend", "ämbetslön", "古装官场"),
    "爵位": ("noble title / peerage", "adlig titel", "古装官场"),
    "嫡女": ("legitimate daughter of primary wife", "huvudhustruns dotter", "古装宗族"),
    "庶女": ("daughter of concubine", "bihustruns dotter", "古装宗族"),
    "世子": ("heir apparent to a princedom", "tronföljare / arvsprins", "古装宗族"),
    "太监": ("eunuch", "eunuck", "古装宫廷"),
    "嬷嬷": ("senior palace maid / wet nurse", "äldre hovkvinna / amma", "古装宫廷"),
    "暗卫": ("secret shadow guard", "hemlig livvakt", "古装权谋"),
    "刺客": ("assassin", "lönnmördare", "古装权谋"),
    "驿站": ("post station / courier relay", "poststation", "古装出行"),
    "客栈": ("inn / tavern", "värdshus", "古装出行"),
    "酒楼": ("restaurant / tavern", "restaurang / värdshus", "古装生活"),
    "茶馆": ("teahouse", "tehus", "古装生活"),
    "戏台": ("opera stage", "teaterscen", "古装文化"),
    "灯笼": ("lantern", "lykta", "古装器物"),
    "折扇": ("folding fan", "solfjäder", "古装器物"),
    "长袍": ("long gown / robe", "lång rock / dräkt", "古装服饰"),
    "盔甲": ("armor", "rustning", "古装军事"),
    "密函": ("secret letter", "hemligt brev", "古装权谋"),
    "卷宗": ("case file / dossier", "ärendeakt / dokumentation", "古装探案"),
    "大牢": ("imperial prison / dungeon", "fängelsehåla", "古装探案"),
    "钦差": ("imperial envoy", "kejserligt sändebud", "古装官场"),
    "状元": ("top scholar in imperial exam", "högsta examensvinnare", "古装科举"),
    "榜眼": ("second-place imperial exam scholar", "andraplats i kejsarexamen", "古装科举"),
    "探花": ("third-place imperial exam scholar", "tredjeplats i kejsarexamen", "古装科举"),
    "科举": ("imperial civil service exam", "kejserligt ämbetsprov", "古装科举"),
    "殿试": ("palace examination", "palatsexamen", "古装科举"),
    "太医": ("imperial physician", "hovläkare", "古装医术"),
    "药铺": ("apothecary / herbal shop", "örtapotek", "古装医术"),
    "药材": ("medicinal herbs / ingredients", "medicinalörter", "古装医术"),
    "聘礼": ("betrothal gifts", "förlovningsgåvor", "古装婚嫁"),
    "嫁妆": ("dowry", "hemgift", "古装婚嫁"),
    "花轿": ("bridal sedan chair", "brudbärstol", "古装婚嫁"),
    "合卺酒": ("nuptial wine cup", "bröllopsvin", "古装婚嫁"),
    "府邸": ("residence / mansion", "herrgård / residens", "古装建筑"),
    "书院": ("academy / classical school", "akademi / skola", "古装文化"),
    "画舫": ("painted pleasure boat", "utsmyckad nöjesbåt", "古装文化"),
    "香炉": ("incense burner", "rökelsekar", "古装器物"),
    "青铜器": ("bronze vessel", "bronskärl", "古装器物"),
    "玉佩": ("jade pendant", "jadehänge", "古装器物"),
    "发簪": ("hairpin", "hårnål", "古装器物"),
    "绣帕": ("embroidered handkerchief", "broderad näsduk", "古装器物"),
    "绫罗绸缎": ("fine silks and satins", "fina siden och satiner", "古装服饰"),
    "锦衣": ("brocade robe", "brokadmantel", "古装服饰"),
    "龙袍": ("imperial dragon robe", "kejsarens drakdräkt", "古装服饰"),
    "凤冠": ("phoenix coronet", "fenixkrona", "古装服饰"),
    "虎符": ("tiger-shaped military tally", "tigersigill", "古装军事"),
    "军饷": ("military pay / provisions", "militär sold och proviant", "古装军事"),
    "粮草": ("army provisions / fodder", "militär proviant", "古装军事"),
    "烽火台": ("beacon tower", "vårdkase / signaltorn", "古装军事"),
    "城楼": ("gate tower of a city wall", "stadsmurstornet", "古装建筑"),
    "镖局": ("escort agency", "eskortbyrå", "古装江湖"),
    "镖师": ("armed escort / bodyguard", "eskortvakt", "古装江湖"),
    "侠客": ("chivalrous knight-errant", "ridderlig vandringsman", "古装江湖"),
    "武馆": ("martial arts school", "kampsportsskola", "古装江湖"),
    "比武": ("martial arts contest", "kampsportsturnering", "古装江湖"),
    "擂台": ("fighting arena / ring", "kamparena", "古装江湖"),
    "剑谱": ("sword manual", "svärdsmanual", "武侠仙侠"),
    "内力": ("internal energy / martial power", "inre energi", "武侠仙侠"),
    "经脉": ("meridians / energy channels", "energibanor / meridianer", "武侠仙侠"),
    "灵力": ("spiritual power", "andlig kraft", "武侠仙侠"),
    "仙丹": ("elixir of immortality", "odödlighetselixir", "武侠仙侠"),
    "法器": ("magical artifact / ritual tool", "magiskt föremål", "武侠仙侠"),
    "宗门": ("sect / martial or cultivation clan", "klan / skola", "武侠仙侠"),
    "掌门": ("sect leader / head of school", "klanledare / mästare", "武侠仙侠"),
    "师父": ("master / mentor", "mästare / läromästare", "武侠仙侠"),
    "徒弟": ("disciple / apprentice", "lärling", "武侠仙侠"),
    "师兄": ("senior male fellow disciple", "äldre manlig kurskamrat", "武侠仙侠"),
    "师姐": ("senior female fellow disciple", "äldre kvinnlig kurskamrat", "武侠仙侠"),
    "宿敌": ("arch-enemy / sworn rival", "ärkefiende", "武侠仙侠"),
    "红颜": ("beauty / beloved woman", "skönhet / älskad kvinna", "文言意象"),
    "知己": ("bosom friend / soulmate", "själsvän / förtrogen", "文言意象"),
    "天命": ("destiny / Mandate of Heaven", "öde / himlens mandat", "文言哲学"),
    "气运": ("fortune / aura of luck", "lycka / ödeskraft", "文言哲学"),
    "因果": ("karma / cause and effect", "karma / orsak och verkan", "文言哲学"),
    "执念": ("obsession / lingering attachment", "fixering / starkt begär", "文言哲学"),
    "尘缘": ("worldly ties / mortal attachment", "världsliga band", "文言意象"),
    "山河": ("mountains and rivers / land", "berg och floder / rike", "文言意象"),
    "社稷": ("the state / altars of soil and grain", "riket / staten", "文言政治"),
    "苍生": ("common people / all living beings", "folket / alla levande varelser", "文言哲学"),
    "前尘": ("past events / former life", "det förflutna / tidigare liv", "文言意象"),
    "梦境": ("dreamscape / dream", "drömvärld / dröm", "文言意象"),
    "渡劫": ("tribulation ascending to immortality", "prövning vid uppstigning", "仙侠修真"),
    "元神": ("primordial spirit / soul", "ursprungsande / själ", "仙侠修真"),
    "灵根": ("spiritual root / talent", "andlig rot / talang", "仙侠修真"),
    "丹炉": ("alchemy furnace", "alkemiugn", "仙侠修真"),
    "灵兽": ("spirit beast", "andedjur", "仙侠修真"),
    "神剑": ("divine sword", "gudomligt svärd", "武侠仙侠"),
    "秘籍": ("secret martial manual", "hemlig handbok", "武侠仙侠"),
    "轻功": ("lightness kung fu / leaping skill", "lätthetsfärdighet", "武侠仙侠"),
    "暗器": ("hidden weapon", "kastvapen / dolt vapen", "武侠仙侠"),
    "侠义": ("chivalry / sense of justice", "ridderlighet / rättvisa", "武侠精神"),
    "恩怨": ("grudges and debts / love and hate", "gammalt agg och skulder", "武侠江湖"),
    "道心": ("dao heart / spiritual resolve", "andlig övertygelse", "仙侠修真"),
    "轮回": ("reincarnation / cycle of rebirth", "återfödelse / kretslopp", "文言哲学"),
    "宿命": ("predestined fate", "förutbestämt öde", "文言哲学"),
    "红尘": ("mortal world / bustling society", "världslivet / jordelivet", "文言意象"),
    "墨宝": ("calligraphy or painting by a master", "mästerlig kalligrafi", "文言文化"),
    "琴音": ("sound of the guqin zither", "klangen från guqin-cittra", "文言文化"),
    "诗集": ("collection of poems", "diktsamling", "文言文化"),
    "典故": ("literary allusion / classical reference", "litterär anspelning", "文言文化"),
    "臣子": ("court minister / subject", "hovminister / undersåte", "古装官场"),
    "帝王": ("emperor / monarch", "kejsare / monark", "古装宫廷"),
    "皇室": ("imperial family / royalty", "kejserliga familjen", "古装宫廷"),
    "藩王": ("feudal prince / regional vassal king", "vasallfurste", "古装权谋"),
    "密室": ("secret chamber", "hemligt rum", "古装悬疑"),
    "悬案": ("unsolved case / mystery", "olöst fall", "古装悬疑"),
    "老太爷": ("old master / patriarch", "gamle husbonden / patriark", "古装宗族"),
    "刚正不阿": ("upright and incorruptible", "rättrådig och omutlig", "文言成语"),
    "诗礼传家": ("family tradition of poetry and etiquette", "familjetradition av poesi och etikett", "文言成语"),
    "清名": ("clean reputation / good name", "gott rykte", "文言品德"),
    "志士": ("person of high ideals / patriot", "idealist / patriot", "文言人物"),
    "加班": ("overtime work", "övertid", "现代职场"),
    "绩效": ("performance / KPI", "prestation / resultat", "现代职场"),
    "预算": ("budget", "budget", "现代职场"),
    "报销": ("expense reimbursement", "utläggsersättning", "现代职场"),
    "会议室": ("meeting room", "mötesrum", "现代职场"),
    "工位": ("workstation / desk", "arbetsplats", "现代职场"),
    "朋友圈": ("WeChat Moments", "WeChat-flöde", "现代社交"),
    "聊天记录": ("chat history", "chatthistorik", "现代社交"),
    "密码": ("password / code", "lösenord / kod", "现代生活"),
    "钥匙": ("key", "nyckel", "现代生活"),
    "行李箱": ("suitcase", "resväska", "现代出行"),
    "机票": ("flight ticket", "flygbiljett", "现代出行"),
    "酒店": ("hotel", "hotell", "现代出行"),
    "房租": ("rent", "hyra", "现代居住"),
    "押金": ("security deposit", "deposition", "现代居住"),
    "默契": ("tacit understanding", "outtalad samförståelse", "现代情感"),
    "闺蜜": ("close female confidante / bestie", "nära väninna", "现代社交"),
    "兄弟": ("brother / close male friend", "bror / nära vän", "现代社交"),
    "早高峰": ("morning rush hour", "morgonrusning", "现代通勤"),
    "晚高峰": ("evening rush hour", "eftermiddagsrusning", "现代通勤"),
    "地铁站": ("subway station", "tunnelbanestation", "现代通勤"),
    "充电宝": ("power bank", "powerbank", "现代生活"),
    "耳机": ("earphones / headphones", "hörlurar", "现代生活"),
    "账单": ("bill / invoice", "räkning / faktura", "现代生活"),
    "存款": ("savings / bank deposit", "sparande / insättning", "现代理财"),
    "房贷": ("mortgage loan", "bolån", "现代生活"),
    "物业费": ("property management fee", "fastighetsavgift", "现代居住"),
    "室友": ("roommate / flatmate", "rumskamrat", "现代居住"),
    "外卖员": ("delivery rider / courier", "budförare", "现代生活"),
    "快递柜": ("parcel locker", "paketbox", "现代生活"),
    "优惠券": ("coupon / voucher", "kupong / rabattkod", "现代消费"),
    "性价比": ("cost-performance ratio / value for money", "prisvärde", "现代消费"),
    "体检": ("health checkup", "hälsokontroll", "现代健康"),
    "处方": ("medical prescription", "recept", "现代健康"),
    "健身房": ("gym / fitness center", "gym", "现代健康"),
    "自律": ("self-discipline", "självdisciplin", "现代成长"),
    "安全感": ("sense of security", "trygghetskänsla", "现代情感"),
    "边界感": ("sense of boundaries", "känsla för gränser", "现代情感"),
    "冷战": ("silent treatment / cold war", "tystnad / kallt krig", "现代情感"),
    "婚礼": ("wedding ceremony", "bröllop", "现代婚恋"),
    "彩礼": ("bride price / betrothal gift", "brudpris / gåva", "现代婚恋"),
    "代沟": ("generation gap", "generationsklyfta", "现代家庭"),
    "原生家庭": ("family of origin", "ursprungsfamilj", "现代家庭"),
    "童年": ("childhood", "barndom", "现代生活"),
    "回忆": ("memory / recollection", "minne", "现代情感"),
    "遗憾": ("regret", "ånger / saknad", "现代情感"),
    "勇气": ("courage", "mod", "现代成长"),
    "底线": ("bottom line / non-negotiable limit", "smärtgräns", "现代处世"),
    "分寸": ("sense of propriety / discretion", "omdöme / fingertoppskänsla", "现代处世"),
    "人情世故": ("social etiquette and worldly wisdom", "socialt samspel och livserfarenhet", "现代处世"),
    "体面": ("dignity / decency", "värdighet / anständighet", "现代处世"),
    "口碑": ("reputation / word of mouth", "rykte / mun-till-mun", "现代商业"),
    "品牌": ("brand", "varumärke", "现代商业"),
    "合同": ("contract", "kontrakt", "现代职场"),
    "方案": ("proposal / plan", "förslag / plan", "现代职场"),
    "进度": ("progress / schedule", "framsteg / tidsplan", "现代职场"),
    "面试": ("job interview", "anställningsintervju", "现代职场"),
    "简历": ("resume / CV", "CV", "现代职场"),
}

ONLINE_BATCH_SOURCES: list[tuple[str, str]] = [
    (f"wiki_zh_random_{i}", "https://zh.wikipedia.org/api/rest_v1/page/random/summary")
    for i in range(1, 13)
]

DEFAULT_ONLINE_HOT_URLS: list[str] = [
    "https://zh.wikipedia.org/api/rest_v1/page/random/summary"
    for _ in range(6)
]

DEFAULT_ONLINE_CORPUS_URLS: list[str] = [
    "https://zh.wikipedia.org/api/rest_v1/page/random/summary"
    for _ in range(6)
]

NON_NOUN_CANDIDATES: set[str] = set(INITIAL_SEEDS_PAYLOAD["stop_tokens"])

UPDATE_MODULES: list[tuple[str, str, str]] = [
    ("seeds", "超大边界词清单与种子词表 (drama_cache/default_seeds.json -> boundary_filter_lexicon.json)", "更新边界词库（用于剔除边界词后切分出 Non-Expression 核心词块）"),
    ("seed_file", "手工补充名词文件 (--seed-nouns)", "读取外部手工标注名词文件并合并到 high_freq_nouns_lexicon.json"),
    ("lessons", "已生成课程扫描 (drama_fetched/*/*/lesson.json)", "统计现有课程词汇出现频次并补充高频名词"),
    ("corpus", "字幕/语料边界剔除提取 (--corpus 或自动联网语料)", "利用边界词切分残余核心词块并统计高频词"),
    ("hot_url", "外部热词 JSON 接口 (--hot-url 或内置在线热词源)", "从 --hot-url 或内置在线热词源拉取新词"),
    ("tmdb", "TMDB 热门/热播剧名与关键词", "自动从 TMDB API 拉取最新中文剧名与关键词"),
    ("custom_nouns_bulk", "高质量剧集核心词库同步 (drama_cache/custom_nouns.json)", "同步沉淀经边界过滤与词典校验的高质量核心词"),
]


def _save_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default, ensure_ascii=False))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else json.loads(json.dumps(default, ensure_ascii=False))
    except Exception:
        return json.loads(json.dumps(default, ensure_ascii=False))


def _compute_pinyin_safe(word: str) -> str:
    if _pypinyin is not None and _PyPinyinStyle is not None:
        try:
            rows = _pypinyin(word, style=_PyPinyinStyle.TONE, heteronym=False)
            return " ".join(x[0] for x in rows if x and x[0])
        except Exception:
            return ""
    return ""


def load_or_init_seeds(seeds_path: Path = DEFAULT_SEEDS_PATH, dry_run: bool = False) -> dict[str, Any]:
    if seeds_path.exists():
        existing = _load_json(seeds_path, INITIAL_SEEDS_PAYLOAD)
        merged_stop = list(dict.fromkeys(list(INITIAL_SEEDS_PAYLOAD["stop_tokens"]) + list(existing.get("stop_tokens") or [])))
        merged_edge = list(dict.fromkeys(list(INITIAL_SEEDS_PAYLOAD["edge_chars"]) + list(existing.get("edge_chars") or [])))
        merged_suf = sorted(
            list(dict.fromkeys(list(INITIAL_SEEDS_PAYLOAD["verb_suffixes"]) + list(existing.get("verb_suffixes") or []))),
            key=lambda s: (-len(s), s),
        )
        existing["version"] = max(int(existing.get("version") or 1), 2)
        existing["stop_tokens"] = merged_stop
        existing["edge_chars"] = merged_edge
        existing["verb_suffixes"] = merged_suf
        if not dry_run:
            _save_json(seeds_path, existing)
        return existing

    seeds = json.loads(json.dumps(INITIAL_SEEDS_PAYLOAD, ensure_ascii=False))
    if not dry_run:
        _save_json(seeds_path, seeds)
    return seeds


def _read_lines(file_path: Optional[Path]) -> list[str]:
    if not file_path or not file_path.exists():
        return []
    out: list[str] = []
    for raw in file_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.append(line)
    return out


def _http_get_json(url: str, headers: Optional[dict[str, str]] = None, timeout: int = 12) -> Any:
    req = request.Request(
        url=url,
        headers=headers or {"User-Agent": "Mozilla/5.0 (DramaNounBot/1.0)"},
        method="GET",
    )
    with request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_get_text(url: str, headers: Optional[dict[str, str]] = None, timeout: int = 12) -> str:
    req = request.Request(
        url=url,
        headers=headers or {"User-Agent": "Mozilla/5.0 (DramaNounBot/1.0)"},
        method="GET",
    )
    with request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _extract_terms_from_payload(payload: Any) -> list[str]:
    if isinstance(payload, list):
        terms: list[str] = []
        for item in payload:
            if isinstance(item, str) and item.strip():
                terms.append(item.strip())
            elif isinstance(item, dict):
                for key in ("term", "word", "noun", "name", "title", "extract"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        terms.append(val.strip())
                        break
        return terms
    if isinstance(payload, dict):
        terms: list[str] = []
        for key in ("title", "extract", "description"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                terms.append(val.strip())
        for key in ("terms", "words", "nouns", "items", "data", "results"):
            if isinstance(payload.get(key), list):
                terms.extend(_extract_terms_from_payload(payload[key]))
        return terms
    return []


def _is_valid_noun_entry(word: str) -> bool:
    w = re.sub(r"[^\u4e00-\u9fff]", "", str(word or ""))
    if not PURE_CN_2_6_RE.match(w):
        return False
    if w in NON_NOUN_CANDIDATES:
        return False
    if len(set(w)) == 1:
        return False
    if w[0] in ("的", "了", "是", "为", "在", "于", "和", "及", "或", "由", "被", "曾", "将", "把"):
        return False
    if w[-1] in ("的", "了", "是", "为", "在", "于", "和", "及", "或", "由", "被", "之", "而", "且"):
        return False
    return True


def _fetch_online_hot_terms(hot_url: Optional[str] = None, rounds: int = 6) -> list[str]:
    urls = [hot_url.strip()] if (hot_url and hot_url.strip()) else DEFAULT_ONLINE_HOT_URLS[:rounds]
    collected: list[str] = []
    seen: set[str] = set()

    for u in urls:
        try:
            raw_text = _http_get_text(u, timeout=8)
            try:
                parsed = json.loads(raw_text)
                raw_items = _extract_terms_from_payload(parsed)
            except Exception:
                raw_items = [raw_text]

            for item in raw_items:
                cleaned = re.sub(r"（[^）]*）|\([^)]*\)", "", str(item))
                if jieba is not None:
                    tokens = [cleaned] + list(jieba.cut(cleaned))
                else:
                    tokens = [cleaned] + re.findall(r"[\u4e00-\u9fff]{2,5}", cleaned)
                for tok in tokens:
                    w = re.sub(r"[^\u4e00-\u9fff]", "", tok).strip()
                    if _is_valid_noun_entry(w) and w not in seen:
                        seen.add(w)
                        collected.append(w)
        except Exception:
            continue
    return collected


def _fetch_online_corpus_text(corpus_file: Optional[Path] = None, rounds: int = 6) -> str:
    if corpus_file and corpus_file.exists():
        return corpus_file.read_text(encoding="utf-8", errors="ignore")

    chunks: list[str] = []
    for u in DEFAULT_ONLINE_CORPUS_URLS[:rounds]:
        try:
            payload = _http_get_json(u, timeout=8)
            for t in _extract_terms_from_payload(payload):
                if t:
                    chunks.append(str(t))
        except Exception:
            continue
    return "\n".join(chunks)


def build_custom_nouns_lexicon(
    out_path: Path = CUSTOM_NOUNS_PATH,
    min_new_per_run: int = 100,
    dry_run: bool = False,
) -> tuple[dict[str, Any], list[str], list[str]]:
    existing = _load_json(out_path, {})
    nouns_map: dict[str, dict[str, Any]] = {}
    cleaned_noise_cnt = 0

    for k, v in existing.items():
        w = re.sub(r"[^\u4e00-\u9fff]", "", str(k or ""))
        if not _is_valid_noun_entry(w):
            cleaned_noise_cnt += 1
            continue
        if isinstance(v, dict):
            cat = str(v.get("category") or "custom").strip()
            en_val = str(v.get("en") or "").strip()
            if cat == "auto_supplement" or (cat.startswith("web:") and en_val.startswith("term (")):
                cleaned_noise_cnt += 1
                continue
            nouns_map[w] = {
                "en": en_val or f"term ({w})",
                "sv": str(v.get("sv") or f"term ({w})").strip(),
                "pinyin": str(v.get("pinyin") or _compute_pinyin_safe(w)).strip(),
                "category": cat,
            }
        elif isinstance(v, (list, tuple)) and len(v) >= 2:
            nouns_map[w] = {
                "en": str(v[0]).strip(),
                "sv": str(v[1]).strip(),
                "pinyin": _compute_pinyin_safe(w),
                "category": "custom",
            }

    prev_keys = set(nouns_map.keys())
    notes: list[str] = []
    added_words: list[str] = []

    for w, (en_g, sv_g, cat_tag) in FALLBACK_BULK_NOUNS.items():
        if _is_valid_noun_entry(w) and w not in nouns_map:
            nouns_map[w] = {
                "en": en_g,
                "sv": sv_g,
                "pinyin": _compute_pinyin_safe(w),
                "category": cat_tag,
            }
            added_words.append(w)

    added_words = [w for w in added_words if w not in prev_keys]
    ordered_nouns = dict(sorted(nouns_map.items(), key=lambda kv: kv[0]))

    if not dry_run:
        _save_json(out_path, ordered_nouns)

    if cleaned_noise_cnt > 0:
        notes.append(f"已自动清理 custom_nouns.json 中的历史拼接/切片噪音 {cleaned_noise_cnt} 条。")
    notes.append(f"本次 custom_nouns.json 新增高质量剧集词 {len(added_words)} 条，当前总计 {len(ordered_nouns)} 条。")
    return ordered_nouns, added_words, notes


def _fetch_tmdb_nouns(api_key: str, region: str = "CN", language: str = "zh-CN") -> list[str]:
    candidates: list[str] = []
    for endpoint_path in ("tv/popular", "tv/on_the_air"):
        query = parse.urlencode({"api_key": api_key, "language": language, "region": region, "page": 1})
        data = _http_get_json(f"https://api.themoviedb.org/3/{endpoint_path}?{query}")
        if not isinstance(data, dict):
            continue
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip()
            if PURE_CN_2_6_RE.match(name):
                candidates.append(name)

            tv_id = item.get("id")
            if tv_id:
                kw_query = parse.urlencode({"api_key": api_key})
                kw_data = _http_get_json(f"https://api.themoviedb.org/3/tv/{tv_id}/keywords?{kw_query}")
                if isinstance(kw_data, dict):
                    for kw in kw_data.get("results") or kw_data.get("keywords") or []:
                        if not isinstance(kw, dict):
                            continue
                        kw_name = (kw.get("name") or "").strip()
                        if PURE_CN_2_6_RE.match(kw_name):
                            candidates.append(kw_name)
    return list(dict.fromkeys(candidates))


def build_boundary_filter_lexicon(
    seeds: dict[str, Any],
    out_path: Path = BOUNDARY_LEXICON_PATH,
    extra_stop_tokens_file: Optional[Path] = None,
    extra_edge_chars_file: Optional[Path] = None,
    extra_verb_suffixes_file: Optional[Path] = None,
    protected_nouns: Optional[set[str]] = None,
    dry_run: bool = False,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    default_stop = list(seeds.get("stop_tokens") or [])
    default_edges = list(seeds.get("edge_chars") or [])
    default_suffixes = list(seeds.get("verb_suffixes") or [])

    default_doc = {
        "version": 2,
        "stop_tokens": default_stop,
        "edge_chars": default_edges,
        "verb_suffixes": default_suffixes,
    }
    doc = _load_json(out_path, default_doc)
    protected = protected_nouns or set()

    prev_stop = set(str(x).strip() for x in (doc.get("stop_tokens") or []) if str(x).strip())
    prev_edges = set(str(x).strip() for x in (doc.get("edge_chars") or []) if str(x).strip())
    prev_suffixes = set(str(x).strip() for x in (doc.get("verb_suffixes") or []) if str(x).strip())

    stop_tokens = list(
        dict.fromkeys(
            [
                str(x).strip()
                for x in (default_stop + list(doc.get("stop_tokens") or []))
                if str(x).strip() and str(x).strip() not in protected
            ]
            + [
                m.group(0)
                for x in _read_lines(extra_stop_tokens_file)
                for m in [CHINESE_WORD_RE.search(x)]
                if m and m.group(0) not in protected
            ]
        )
    )
    stop_tokens.sort(key=lambda s: (-len(s), s))

    raw_edges = list(default_edges) + list(doc.get("edge_chars") or [])
    for line in _read_lines(extra_edge_chars_file):
        for ch in CHINESE_WORD_RE.findall(line):
            raw_edges.extend(list(ch))
    edge_chars = list(dict.fromkeys([str(c).strip() for c in raw_edges if str(c).strip()]))

    verb_suffixes = list(
        dict.fromkeys(
            [str(x).strip() for x in (default_suffixes + list(doc.get("verb_suffixes") or [])) if str(x).strip()]
            + [
                m.group(0)
                for x in _read_lines(extra_verb_suffixes_file)
                for m in [CHINESE_WORD_RE.search(x)]
                if m
            ]
        )
    )

    result = {
        "version": max(int(doc.get("version") or 1), 2),
        "stop_tokens": stop_tokens,
        "edge_chars": edge_chars,
        "verb_suffixes": sorted(verb_suffixes, key=lambda s: (-len(s), s)),
    }
    if not dry_run:
        _save_json(out_path, result)

    diffs = {
        "stop_tokens": [x for x in stop_tokens if x not in prev_stop],
        "edge_chars": [x for x in edge_chars if x not in prev_edges],
        "verb_suffixes": [x for x in result["verb_suffixes"] if x not in prev_suffixes],
    }
    return result, diffs


def _collect_existing_lesson_nouns(out_root: Path = OUT_ROOT) -> Counter:
    counts: Counter = Counter()
    if not out_root.exists():
        return counts
    for lesson_file in out_root.glob("*/*/lesson.json"):
        try:
            data = json.loads(lesson_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        for item in data.get("vocabulary") or []:
            if not isinstance(item, dict):
                continue
            pos = str(item.get("pos") or "").strip().lower()
            m = CHINESE_WORD_RE.search(str(item.get("word") or ""))
            if not m:
                continue
            w = m.group(0)
            if 2 <= len(w) <= 6 and (not pos or "noun" in pos or "名词" in pos or "expr" in pos):
                counts[w] += 1
    return counts


def build_high_freq_nouns_lexicon(
    seeds: dict[str, Any],
    out_path: Path = HIGH_FREQ_NOUNS_PATH,
    seed_nouns_file: Optional[Path] = None,
    corpus_file: Optional[Path] = None,
    hot_url: Optional[str] = None,
    scan_lessons: bool = True,
    min_corpus_freq: int = 2,
    enabled_modules: Optional[set[str]] = None,
    dry_run: bool = False,
) -> tuple[dict[str, Any], dict[str, list[str]], list[str]]:
    active = enabled_modules if enabled_modules is not None else {m[0] for m in UPDATE_MODULES}
    default_doc: dict[str, Any] = {
        "version": 2,
        "min_corpus_freq": min_corpus_freq,
        "nouns": {},
    }
    doc = _load_json(out_path, default_doc)
    stop_set = set(seeds.get("stop_tokens") or [])
    nouns_map: dict[str, dict[str, Any]] = {
        str(k).strip(): dict(v)
        for k, v in (doc.get("nouns") or {}).items()
        if str(k).strip() and str(k).strip() not in stop_set and isinstance(v, dict)
    }
    prev_keys = set(nouns_map.keys())
    added_by_source: dict[str, list[str]] = {}
    notes: list[str] = []

    def record_new(source_label: str, word: str, meta: dict[str, Any]) -> None:
        if word not in nouns_map and word not in stop_set:
            nouns_map[word] = meta
            added_by_source.setdefault(source_label, []).append(word)

    if "seeds" in active:
        merged_seed_nouns: dict[str, tuple[str, str]] = {}
        for group_key in ("common_nouns", "seed_lexicon_nouns"):
            group = seeds.get(group_key) or {}
            if isinstance(group, dict):
                for word, meta in group.items():
                    w = str(word).strip()
                    if not PURE_CN_2_6_RE.match(w) or not isinstance(meta, dict):
                        continue
                    en_g = str(meta.get("en") or f"Expression ({w})").strip()
                    sv_g = str(meta.get("sv") or f"Uttryck ({w})").strip()
                    merged_seed_nouns[w] = (en_g, sv_g)

        for word, (en_g, sv_g) in merged_seed_nouns.items():
            if word not in nouns_map:
                record_new("seeds_json", word, {"en": en_g, "sv": sv_g, "count": 3, "source": "seeds_json"})
            else:
                nouns_map[word].setdefault("en", en_g)
                nouns_map[word].setdefault("sv", sv_g)
                nouns_map[word]["count"] = max(int(nouns_map[word].get("count") or 1), 3)

    if "seed_file" in active and seed_nouns_file:
        for line in _read_lines(seed_nouns_file):
            parts = [p.strip() for p in re.split(r"[\t|]", line)]
            m = CHINESE_WORD_RE.search(parts[0])
            if not m:
                continue
            w = m.group(0)
            if not PURE_CN_2_6_RE.match(w):
                continue
            en_g = parts[1] if len(parts) >= 2 and parts[1] else f"Expression ({w})"
            sv_g = parts[2] if len(parts) >= 3 and parts[2] else f"Uttryck ({w})"
            if w not in nouns_map:
                record_new("seed_file", w, {"en": en_g, "sv": sv_g, "count": 3, "source": "seed_file"})
            else:
                if parts[1:]:
                    nouns_map[w]["en"] = en_g
                if parts[2:]:
                    nouns_map[w]["sv"] = sv_g
                nouns_map[w]["count"] = max(int(nouns_map[w].get("count") or 1), 3)

    if "lessons" in active and scan_lessons:
        lesson_counts = _collect_existing_lesson_nouns(OUT_ROOT)
        for w, c in lesson_counts.items():
            if w in nouns_map:
                nouns_map[w]["count"] = int(nouns_map[w].get("count") or 1) + c
            elif c >= min_corpus_freq:
                record_new(
                    "lessons_scan",
                    w,
                    {
                        "en": f"High-freq expression ({w})",
                        "sv": f"Högfrekvent uttryck ({w})",
                        "count": c,
                        "source": "lessons_scan",
                    },
                )

    if "corpus" in active and corpus_file and corpus_file.exists():
        txt = _fetch_online_corpus_text(corpus_file=corpus_file, rounds=4)
        if txt.strip():
            freq_counter: Counter = Counter()
            sorted_stops = sorted([re.escape(s) for s in stop_set if s], key=len, reverse=True)
            edge_str = "".join(seeds.get("edge_chars") or [])
            punct_class = f"[，。！？、；：“”\"\'（）()【】《》\\s{re.escape(edge_str)}]"
            split_pattern = (
                rf"(?:{'|'.join(sorted_stops)}|{punct_class})+"
                if sorted_stops
                else rf"{punct_class}+"
            )
            split_re = re.compile(split_pattern)
            for chunk in split_re.split(txt):
                w = chunk.strip()
                if 2 <= len(w) <= 4 and _is_valid_noun_entry(w):
                    freq_counter[w] += 1
            for w, c in freq_counter.items():
                if w in nouns_map:
                    nouns_map[w]["count"] = int(nouns_map[w].get("count") or 1) + c
                elif c >= max(min_corpus_freq, 2):
                    record_new(
                        "corpus_boundary_split",
                        w,
                        {
                            "en": f"Corpus expression ({w})",
                            "sv": f"Korpusuttryck ({w})",
                            "count": c,
                            "source": "corpus_boundary_split",
                        },
                    )

    if "hot_url" in active and hot_url and hot_url.strip():
        try:
            hot_terms = _fetch_online_hot_terms(hot_url=hot_url, rounds=6)
            for raw_term in hot_terms:
                m = CHINESE_WORD_RE.search(raw_term)
                if not m:
                    continue
                w = m.group(0)
                if _is_valid_noun_entry(w) and w not in nouns_map:
                    record_new(
                        "hot_url",
                        w,
                        {
                            "en": f"Trending term ({w})",
                            "sv": f"Trendterm ({w})",
                            "count": max(int(min_corpus_freq), 2),
                            "source": "hot_url",
                        },
                    )
        except Exception as exc:
            notes.append(f"热词接口拉取失败，已跳过: {exc}")

    if "tmdb" in active:
        tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
        if tmdb_key:
            try:
                tmdb_words = _fetch_tmdb_nouns(tmdb_key)
                for w in tmdb_words:
                    if _is_valid_noun_entry(w) and w not in nouns_map:
                        record_new(
                            "tmdb_expand",
                            w,
                            {
                                "en": f"Drama term ({w})",
                                "sv": f"Dramaterm ({w})",
                                "count": max(int(min_corpus_freq), 2),
                                "source": "tmdb_expand",
                            },
                        )
            except Exception as exc:
                notes.append(f"TMDB 接口拉取失败，已跳过: {exc}")

    sorted_nouns = dict(
        sorted(nouns_map.items(), key=lambda kv: (-int(kv[1].get("count") or 0), kv[0]))
    )
    result = {
        "version": max(int(doc.get("version") or 1), 2),
        "min_corpus_freq": int(min_corpus_freq),
        "nouns": sorted_nouns,
    }
    if not dry_run:
        _save_json(out_path, result)

    for src_key in list(added_by_source.keys()):
        added_by_source[src_key] = [w for w in added_by_source[src_key] if w not in prev_keys]
        if not added_by_source[src_key]:
            del added_by_source[src_key]

    return result, added_by_source, notes


def prompt_interactive_selection() -> tuple[set[str], bool]:
    print("\n" + "=" * 68)
    print("📚 中文影视剧词库更新向导 (build_noun_lexicons.py -> drama_cache/)")
    print("=" * 68)
    print("  [0] 全部更新（默认：执行以下所有可用更新项）")
    for idx, (_key, title, desc) in enumerate(UPDATE_MODULES, start=1):
        print(f"  [{idx}] {title}")
        print(f"      └─ {desc}")
    print("-" * 68)
    print("提示：直接按回车默认为 [0] 全部更新；也可输入多个编号（如 1,3,7）。")

    raw = input("请选择要执行的更新项 [默认 0]: ").strip()
    if not raw or raw == "0":
        selected = {m[0] for m in UPDATE_MODULES}
    else:
        selected = set()
        for part in re.split(r"[,，\s]+", raw):
            if not part.isdigit():
                continue
            num = int(part)
            if num == 0:
                selected = {m[0] for m in UPDATE_MODULES}
                break
            if 1 <= num <= len(UPDATE_MODULES):
                selected.add(UPDATE_MODULES[num - 1][0])
        if not selected:
            print("⚠️ 未识别到有效编号，将默认执行 [0] 全部更新。")
            selected = {m[0] for m in UPDATE_MODULES}

    dry_ans = input("是否仅预览而不写入文件 (Dry-Run)? [y/N]: ").strip().lower()
    dry_run = dry_ans in {"y", "yes", "1", "true"}
    return selected, dry_run


def print_detailed_report(
    seeds_path: Path,
    boundary_out: Path,
    nouns_out: Path,
    custom_nouns_out: Path,
    b_doc: dict[str, Any],
    b_diffs: dict[str, list[str]],
    n_doc: dict[str, Any],
    added_by_source: dict[str, list[str]],
    custom_nouns_doc: dict[str, Any],
    custom_added: list[str],
    notes: list[str],
    selected_modules: set[str],
    dry_run: bool,
) -> None:
    mode_tag = "[DRY-RUN 预览模式 - 未写入磁盘]" if dry_run else "[已正式写入磁盘]"
    print("\n" + "=" * 68)
    print(f"📊 词库更新明细报告 {mode_tag}")
    print("=" * 68)
    print(f"工作体系: 单一词库目录 {CACHE_ROOT}/（供 fetch_lessons.py 直接读取）")
    print(f"种子配置: {seeds_path}")

    enabled_titles = [title for key, title, _ in UPDATE_MODULES if key in selected_modules]
    print("\n本次启用更新项：")
    for t in enabled_titles:
        print(f"  • {t}")

    print("\n1) 词边界过滤库 (核心减法切分库):", boundary_out)
    print(
        f"   总计: stop_tokens={len(b_doc['stop_tokens'])}, "
        f"edge_chars={len(b_doc['edge_chars'])}, "
        f"verb_suffixes={len(b_doc['verb_suffixes'])}"
    )
    total_b_new = sum(len(v) for v in b_diffs.values())
    if total_b_new == 0:
        print("   本次新增边界条目: 0 条（无变更）")
    else:
        for field, items in b_diffs.items():
            if items:
                preview = items[:25]
                print(f"   + 新增 {field} ({len(items)} 条): {preview}{' ...' if len(items) > 25 else ''}")

    print("\n2) 高频核心词库:", nouns_out)
    print(f"   总计词条数: {len(n_doc['nouns'])}")
    total_n_new = sum(len(v) for v in added_by_source.values())
    print(f"   本次累计新增词条: {total_n_new} 条")
    for src, words in added_by_source.items():
        print(f"   + 来源 [{src}] 新增 ({len(words)} 条): {words[:30]}")

    print("\n3) 剧集扩展核心词库:", custom_nouns_out)
    print(f"   总计词条数: {len(custom_nouns_doc)}")
    print(f"   本次新增词条数: {len(custom_added)} 条")
    if custom_added:
        preview = custom_added[:30]
        print(f"   + 新增预览 ({len(preview)}/{len(custom_added)}): {preview}")

    if notes:
        print("\nℹ️ 运行提示：")
        for note in notes:
            print(f"  - {note}")
    print("=" * 68 + "\n")


def generate_both_lexicons(
    seeds_path: Path = DEFAULT_SEEDS_PATH,
    boundary_out: Path = BOUNDARY_LEXICON_PATH,
    nouns_out: Path = HIGH_FREQ_NOUNS_PATH,
    custom_nouns_out: Path = CUSTOM_NOUNS_PATH,
    seed_nouns_file: Optional[Path] = None,
    corpus_file: Optional[Path] = None,
    hot_url: Optional[str] = None,
    extra_stop_tokens_file: Optional[Path] = None,
    extra_edge_chars_file: Optional[Path] = None,
    extra_verb_suffixes_file: Optional[Path] = None,
    min_corpus_freq: int = 2,
    min_custom_new: int = 100,
    scan_lessons: bool = True,
    enabled_modules: Optional[set[str]] = None,
    dry_run: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    active = enabled_modules if enabled_modules is not None else {m[0] for m in UPDATE_MODULES}
    seeds = load_or_init_seeds(seeds_path=seeds_path, dry_run=dry_run)
    n_doc, added_by_source, notes = build_high_freq_nouns_lexicon(
        seeds=seeds,
        out_path=nouns_out,
        seed_nouns_file=seed_nouns_file,
        corpus_file=corpus_file,
        hot_url=hot_url,
        scan_lessons=scan_lessons,
        min_corpus_freq=min_corpus_freq,
        enabled_modules=active,
        dry_run=dry_run,
    )
    if "custom_nouns_bulk" in active:
        custom_doc, custom_added, c_notes = build_custom_nouns_lexicon(
            out_path=custom_nouns_out,
            min_new_per_run=max(100, int(min_custom_new)),
            dry_run=dry_run,
        )
        notes.extend(c_notes)
    else:
        custom_doc = _load_json(custom_nouns_out, {})
        custom_added = []

    protected_set = set((n_doc.get("nouns") or {}).keys()) | set(custom_doc.keys())
    b_doc, b_diffs = build_boundary_filter_lexicon(
        seeds=seeds,
        out_path=boundary_out,
        extra_stop_tokens_file=extra_stop_tokens_file,
        extra_edge_chars_file=extra_edge_chars_file,
        extra_verb_suffixes_file=extra_verb_suffixes_file,
        protected_nouns=protected_set,
        dry_run=dry_run,
    )
    print_detailed_report(
        seeds_path=seeds_path,
        boundary_out=boundary_out,
        nouns_out=nouns_out,
        custom_nouns_out=custom_nouns_out,
        b_doc=b_doc,
        b_diffs=b_diffs,
        n_doc=n_doc,
        added_by_source=added_by_source,
        custom_nouns_doc=custom_doc,
        custom_added=custom_added,
        notes=notes,
        selected_modules=active,
        dry_run=dry_run,
    )
    return b_doc, n_doc


def main() -> None:
    parser = argparse.ArgumentParser(description="生成与扩充中文词边界过滤库、高频核心词库与扩展词库（统一输出至 drama_cache/）")
    parser.add_argument("--seeds-file", type=Path, default=DEFAULT_SEEDS_PATH, help="种子词 JSON 路径")
    parser.add_argument("--boundary-out", type=Path, default=BOUNDARY_LEXICON_PATH)
    parser.add_argument("--nouns-out", type=Path, default=HIGH_FREQ_NOUNS_PATH)
    parser.add_argument("--custom-nouns-out", type=Path, default=CUSTOM_NOUNS_PATH, help="外部扩充名词库 JSON 路径")
    parser.add_argument("--min-custom-new", type=int, default=100, help="每次运行 custom_nouns.json 保底新增数量（默认 100）")
    parser.add_argument("--seed-nouns", type=Path, default=None, help="手工补充独立名词文件路径")
    parser.add_argument("--corpus", type=Path, default=None, help="外部字幕/语料文本路径")
    parser.add_argument("--hot-url", type=str, default=None, help="外部热词 JSON 接口 URL")
    parser.add_argument("--add-stop-tokens", type=Path, default=None, help="扩充停用片段文件路径")
    parser.add_argument("--add-edge-chars", type=Path, default=None, help="扩充边界过滤字文件路径")
    parser.add_argument("--add-verb-suffixes", type=Path, default=None, help="扩充动词/语气后缀文件路径")
    parser.add_argument("--min-freq", type=int, default=2, help="语料/课程自动扩充最小频次")
    parser.add_argument("--no-scan-lessons", action="store_true", help="不扫描现有 drama_fetched 课程")
    parser.add_argument("-i", "--interactive", action="store_true", help="启动交互式菜单选择更新项")
    parser.add_argument("--non-interactive", action="store_true", help="跳过交互界面，直接按默认全部项运行")
    parser.add_argument("--dry-run", action="store_true", help="仅预览统计与新增明细，不写入文件")
    args = parser.parse_args()

    has_explicit_flags = any([
        args.seed_nouns,
        args.corpus,
        args.hot_url,
        args.add_stop_tokens,
        args.add_edge_chars,
        args.add_verb_suffixes,
        args.no_scan_lessons,
        args.dry_run,
        args.min_custom_new != 100,
    ])
    use_interactive = args.interactive or (not args.non_interactive and not has_explicit_flags and sys.stdin.isatty())

    if use_interactive:
        selected_modules, interactive_dry_run = prompt_interactive_selection()
        dry_run = args.dry_run or interactive_dry_run
    else:
        selected_modules = {m[0] for m in UPDATE_MODULES}
        if args.no_scan_lessons:
            selected_modules.discard("lessons")
        dry_run = args.dry_run

    generate_both_lexicons(
        seeds_path=args.seeds_file,
        boundary_out=args.boundary_out,
        nouns_out=args.nouns_out,
        custom_nouns_out=args.custom_nouns_out,
        seed_nouns_file=args.seed_nouns,
        corpus_file=args.corpus,
        hot_url=args.hot_url,
        extra_stop_tokens_file=args.add_stop_tokens,
        extra_edge_chars_file=args.add_edge_chars,
        extra_verb_suffixes_file=args.add_verb_suffixes,
        min_corpus_freq=args.min_freq,
        min_custom_new=args.min_custom_new,
        scan_lessons="lessons" in selected_modules,
        enabled_modules=selected_modules,
        dry_run=dry_run,
    )


if __name__ == "__main__":
    main()
