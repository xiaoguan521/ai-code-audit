"""管理端数据底座（零外部依赖）：SQLite (WAL) 用户体系、RBAC 权限、会话、操作审计日志与中文姓名转全拼。

持久化位置：`${output_dir}/state/platform.db`（权限 0600）。
"""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import queue
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from . import vcs
except ImportError:
    import vcs  # type: ignore[no-redef]

ROLES = ("superadmin", "admin", "user")
EMAIL_NOTIFY_MODES = ("batch", "risk_only", "off")
ISSUE_TRIAGE_STATUSES = ("open", "planned", "fixed", "exempted")
SESSION_TTL_SEC = 24 * 3600
PROMPT_KEYS = ("skill_md", "dispatch_extra", "summary_prompt")
PROMPT_FILENAMES = {
    "skill_md": "SKILL.md",
    "dispatch_extra": "dispatch_extra.txt",
    "summary_prompt": "summary_prompt.txt",
}
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
VALID_PROJECT_STATUSES = ("在研", "停用", "归档")
PROJECT_CSV_FIELDS = (
    "project_id",
    "project_name",
    "app_name",
    "app_code",
    "department",
    "owner",
    "vcs_type",
    "git_url",
    "branch",
    "status",
    "tech_stack",
    "project_type",
    "core_flows",
    "scope_out",
    "materials_dir",
    "weights",
    "notes",
)
_EXT_LANG_MAP: dict[str, str] = {
    ".java": "Java", ".kt": "Kotlin", ".scala": "Scala", ".groovy": "Groovy",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".js": "JavaScript", ".jsx": "JavaScript",
    ".vue": "Vue", ".py": "Python", ".go": "Go", ".rs": "Rust",
    ".c": "C", ".h": "C/C++", ".cpp": "C++", ".cc": "C++", ".hpp": "C++",
    ".cs": "C#", ".php": "PHP", ".rb": "Ruby", ".swift": "Swift", ".dart": "Dart",
    ".sql": "SQL", ".sh": "Shell", ".bash": "Shell",
    ".html": "HTML", ".htm": "HTML", ".css": "CSS", ".scss": "SCSS", ".less": "Less",
    ".xml": "XML", ".yml": "YAML", ".yaml": "YAML", ".json": "JSON",
}
_SKIP_DIR_PARTS = {"node_modules", "dist", "build", "target", "vendor", ".git", ".svn", ".idea", ".vscode", "__pycache__", "out"}

# GB2312 一级汉字（3755 个常用字）按拼音顺序编码的边界码表（GBK 两字节整数 -> 拼音）
_GB2312_PINYIN_BOUNDARIES: tuple[tuple[int, str], ...] = (
    (0xB0A1, "a"), (0xB0A3, "ai"), (0xB0B0, "an"), (0xB0B9, "ang"), (0xB0BC, "ao"),
    (0xB0C5, "ba"), (0xB0D7, "bai"), (0xB0DF, "ban"), (0xB0EE, "bang"), (0xB0FA, "bao"),
    (0xB1AD, "bei"), (0xB1BC, "ben"), (0xB1C0, "beng"), (0xB1C6, "bi"), (0xB1DE, "bian"),
    (0xB1EA, "biao"), (0xB1EE, "bie"), (0xB1F2, "bin"), (0xB1F8, "bing"), (0xB2A3, "bo"),
    (0xB2B8, "bu"), (0xB2C1, "ca"), (0xB2C2, "cai"), (0xB2CD, "can"), (0xB2D4, "cang"),
    (0xB2D9, "cao"), (0xB2DE, "ce"), (0xB2E3, "ceng"), (0xB2E5, "cha"), (0xB2F0, "chai"),
    (0xB2F3, "chan"), (0xB2FD, "chang"), (0xB3AC, "chao"), (0xB3B5, "che"), (0xB3BB, "chen"),
    (0xB3C5, "cheng"), (0xB3D4, "chi"), (0xB3E4, "chong"), (0xB3E9, "chou"), (0xB3F5, "chu"),
    (0xB4A7, "chuai"), (0xB4A8, "chuan"), (0xB4AF, "chuang"), (0xB4B5, "chui"), (0xB4BA, "chun"),
    (0xB4C1, "chuo"), (0xB4C3, "ci"), (0xB4CF, "cong"), (0xB4D5, "cou"), (0xB4D6, "cu"),
    (0xB4DA, "cuan"), (0xB4DD, "cui"), (0xB4E5, "cun"), (0xB4E8, "cuo"), (0xB4EE, "da"),
    (0xB4F4, "dai"), (0xB5A2, "dan"), (0xB5B1, "dang"), (0xB5B6, "dao"), (0xB5C2, "de"),
    (0xB5C5, "deng"), (0xB5CC, "di"), (0xB5DF, "dian"), (0xB5EF, "diao"), (0xB5F8, "die"),
    (0xB6A1, "ding"), (0xB6AA, "diu"), (0xB6AB, "dong"), (0xB6B5, "dou"), (0xB6BC, "du"),
    (0xB6CB, "duan"), (0xB6D1, "dui"), (0xB6D5, "dun"), (0xB6DE, "duo"), (0xB6EA, "e"),
    (0xB6F7, "en"), (0xB6F8, "er"), (0xB7A2, "fa"), (0xB7AA, "fan"), (0xB7BB, "fang"),
    (0xB7C6, "fei"), (0xB7D2, "fen"), (0xB7E1, "feng"), (0xB7F0, "fo"), (0xB7F1, "fou"),
    (0xB7F2, "fu"), (0xB8C1, "ga"), (0xB8C3, "gai"), (0xB8C9, "gan"), (0xB8D4, "gang"),
    (0xB8DD, "gao"), (0xB8E7, "ge"), (0xB8F8, "gei"), (0xB8F9, "gen"), (0xB8FB, "geng"),
    (0xB9A4, "gong"), (0xB9B3, "gou"), (0xB9BC, "gu"), (0xB9CE, "gua"), (0xB9D4, "guai"),
    (0xB9D7, "guan"), (0xB9E2, "guang"), (0xB9E5, "gui"), (0xB9F5, "gun"), (0xB9F8, "guo"),
    (0xB9FE, "ha"), (0xBAA1, "hai"), (0xBAA8, "han"), (0xBABB, "hang"), (0xBABE, "hao"),
    (0xBAC7, "he"), (0xBAD9, "hei"), (0xBADB, "hen"), (0xBADF, "heng"), (0xBAE4, "hong"),
    (0xBAED, "hou"), (0xBAF4, "hu"), (0xBBA8, "hua"), (0xBBB1, "huai"), (0xBBB6, "huan"),
    (0xBBC4, "huang"), (0xBBD2, "hui"), (0xBBE7, "hun"), (0xBBED, "huo"), (0xBBF7, "ji"),
    (0xBCCE, "jia"), (0xBCDF, "jian"), (0xBDA9, "jiang"), (0xBDB6, "jiao"), (0xBDD2, "jie"),
    (0xBDED, "jin"), (0xBEA3, "jing"), (0xBEBC, "jiong"), (0xBEBE, "jiu"), (0xBECF, "ju"),
    (0xBEE8, "juan"), (0xBEEF, "jue"), (0xBEF9, "jun"), (0xBFA6, "ka"), (0xBFAA, "kai"),
    (0xBFAF, "kan"), (0xBFB5, "kang"), (0xBFBC, "kao"), (0xBFC0, "ke"), (0xBFCF, "ken"),
    (0xBFD3, "keng"), (0xBFD5, "kong"), (0xBFD9, "kou"), (0xBFDD, "ku"), (0xBFE4, "kua"),
    (0xBFE9, "kuai"), (0xBFED, "kuan"), (0xBFEF, "kuang"), (0xBFF7, "kui"), (0xC0A4, "kun"),
    (0xC0A8, "kuo"), (0xC0AC, "la"), (0xC0B3, "lai"), (0xC0B6, "lan"), (0xC0C5, "lang"),
    (0xC0CC, "lao"), (0xC0D5, "le"), (0xC0D7, "lei"), (0xC0E2, "leng"), (0xC0E5, "li"),
    (0xC1A9, "lia"), (0xC1AA, "lian"), (0xC1B8, "liang"), (0xC1C3, "liao"), (0xC1D0, "lie"),
    (0xC1D5, "lin"), (0xC1E1, "ling"), (0xC1EF, "liu"), (0xC1FA, "long"), (0xC2A5, "lou"),
    (0xC2AB, "lu"), (0xC2BF, "lv"), (0xC2CD, "luan"), (0xC2D3, "lue"), (0xC2D5, "lun"),
    (0xC2DC, "luo"), (0xC2E8, "ma"), (0xC2F1, "mai"), (0xC2F7, "man"), (0xC3A2, "mang"),
    (0xC3A8, "mao"), (0xC3B4, "me"), (0xC3B5, "mei"), (0xC3C5, "men"), (0xC3C8, "meng"),
    (0xC3D0, "mi"), (0xC3DE, "mian"), (0xC3E7, "miao"), (0xC3EF, "mie"), (0xC3F1, "min"),
    (0xC3F7, "ming"), (0xC3FD, "miu"), (0xC3FE, "mo"), (0xC4B1, "mou"), (0xC4B4, "mu"),
    (0xC4C3, "na"), (0xC4CA, "nai"), (0xC4CF, "nan"), (0xC4D2, "nang"), (0xC4D3, "nao"),
    (0xC4D8, "ne"), (0xC4D9, "nei"), (0xC4DB, "nen"), (0xC4DC, "neng"), (0xC4DD, "ni"),
    (0xC4E8, "nian"), (0xC4EF, "niang"), (0xC4F1, "niao"), (0xC4F3, "nie"), (0xC4FA, "nin"),
    (0xC4FB, "ning"), (0xC5A3, "niu"), (0xC5A7, "nong"), (0xC5AB, "nu"), (0xC5AE, "nv"),
    (0xC5AF, "nuan"), (0xC5B0, "nue"), (0xC5B2, "nuo"), (0xC5B6, "o"), (0xC5B7, "ou"),
    (0xC5BE, "pa"), (0xC5C4, "pai"), (0xC5CA, "pan"), (0xC5D2, "pang"), (0xC5D7, "pao"),
    (0xC5DE, "pei"), (0xC5E7, "pen"), (0xC5E9, "peng"), (0xC5F7, "pi"), (0xC6AA, "pian"),
    (0xC6AE, "piao"), (0xC6B2, "pie"), (0xC6B4, "pin"), (0xC6B9, "ping"), (0xC6C2, "po"),
    (0xC6CB, "pu"), (0xC6DA, "qi"), (0xC6FE, "qia"), (0xC7A3, "qian"), (0xC7B9, "qiang"),
    (0xC7C1, "qiao"), (0xC7D0, "qie"), (0xC7D5, "qin"), (0xC7E0, "qing"), (0xC7ED, "qiong"),
    (0xC7EF, "qiu"), (0xC7F7, "qu"), (0xC8A6, "quan"), (0xC8B1, "que"), (0xC8B9, "qun"),
    (0xC8BB, "ran"), (0xC8BF, "rang"), (0xC8C4, "rao"), (0xC8C7, "re"), (0xC8C9, "ren"),
    (0xC8D3, "reng"), (0xC8D5, "ri"), (0xC8D6, "rong"), (0xC8E0, "rou"), (0xC8E3, "ru"),
    (0xC8ED, "ruan"), (0xC8EF, "rui"), (0xC8F2, "run"), (0xC8F4, "ruo"), (0xC8F6, "sa"),
    (0xC8F9, "sai"), (0xC8FD, "san"), (0xC9A3, "sang"), (0xC9A6, "sao"), (0xC9AA, "se"),
    (0xC9AD, "sen"), (0xC9AE, "seng"), (0xC9AF, "sha"), (0xC9B8, "shai"), (0xC9BA, "shan"),
    (0xC9CA, "shang"), (0xC9D2, "shao"), (0xC9DD, "she"), (0xC9E9, "shen"), (0xC9F9, "sheng"),
    (0xCAA6, "shi"), (0xCAD5, "shou"), (0xCADF, "shu"), (0xCBA2, "shua"), (0xCBA4, "shuai"),
    (0xCBA8, "shuan"), (0xCBAA, "shuang"), (0xCBAD, "shui"), (0xCBB1, "shun"), (0xCBB5, "shuo"),
    (0xCBB9, "si"), (0xCBC9, "song"), (0xCBD1, "sou"), (0xCBD4, "su"), (0xCBE1, "suan"),
    (0xCBE4, "sui"), (0xCBEF, "sun"), (0xCBF2, "suo"), (0xCBFA, "ta"), (0xCCA5, "tai"),
    (0xCCAE, "tan"), (0xCCC0, "tang"), (0xCCCD, "tao"), (0xCCD8, "te"), (0xCCD9, "teng"),
    (0xCCDD, "ti"), (0xCCEC, "tian"), (0xCCF4, "tiao"), (0xCCF9, "tie"), (0xCCFC, "ting"),
    (0xCDA8, "tong"), (0xCDB5, "tou"), (0xCDB9, "tu"), (0xCDC4, "tuan"), (0xCDC6, "tui"),
    (0xCDCC, "tun"), (0xCDCF, "tuo"), (0xCDDA, "wa"), (0xCDE1, "wai"), (0xCDE3, "wan"),
    (0xCDF4, "wang"), (0xCDFE, "wei"), (0xCEC1, "wen"), (0xCECB, "weng"), (0xCECE, "wo"),
    (0xCED7, "wu"), (0xCEF4, "xi"), (0xCFB9, "xia"), (0xCFC6, "xian"), (0xCFE0, "xiang"),
    (0xCFF4, "xiao"), (0xD0A8, "xie"), (0xD0BD, "xin"), (0xD0C7, "xing"), (0xD0D6, "xiong"),
    (0xD0DD, "xiu"), (0xD0E6, "xu"), (0xD0F9, "xuan"), (0xD1A5, "xue"), (0xD1AB, "xun"),
    (0xD1B9, "ya"), (0xD1C9, "yan"), (0xD1EA, "yang"), (0xD1FB, "yao"), (0xD2AC, "ye"),
    (0xD2BB, "yi"), (0xD2F0, "yin"), (0xD3A2, "ying"), (0xD3B4, "yo"), (0xD3B5, "yong"),
    (0xD3C4, "you"), (0xD3D9, "yu"), (0xD4A7, "yuan"), (0xD4BB, "yue"), (0xD4C5, "yun"),
    (0xD4D1, "za"), (0xD4D4, "zai"), (0xD4DB, "zan"), (0xD4DF, "zang"), (0xD4E2, "zao"),
    (0xD4F0, "ze"), (0xD4F4, "zei"), (0xD4F5, "zen"), (0xD4F6, "zeng"), (0xD4FA, "zha"),
    (0xD5AA, "zhai"), (0xD5B0, "zhan"), (0xD5C1, "zhang"), (0xD5D0, "zhao"), (0xD5DA, "zhe"),
    (0xD5E4, "zhen"), (0xD5F4, "zheng"), (0xD6A5, "zhi"), (0xD6D0, "zhong"), (0xD6DB, "zhou"),
    (0xD6E9, "zhu"), (0xD7A5, "zhua"), (0xD7A7, "zhuai"), (0xD7A8, "zhuan"), (0xD7AE, "zhuang"),
    (0xD7B5, "zhui"), (0xD7BB, "zhun"), (0xD7BD, "zhuo"), (0xD7C8, "zi"), (0xD7D7, "zong"),
    (0xD7DE, "zou"), (0xD7E2, "zu"), (0xD7EA, "zuan"), (0xD7EC, "zui"), (0xD7F0, "zun"),
    (0xD7F2, "zuo"),
)

# 常见姓氏多音字与二级人名常用字补充
_SURNAME_OVERRIDES: dict[str, str] = {
    "单": "shan", "解": "xie", "仇": "qiu", "查": "zha", "曾": "zeng",
    "区": "ou", "繁": "po", "翟": "zhai", "覃": "qin", "朴": "piao",
    "盖": "ge", "乐": "yue", "任": "ren", "沈": "shen", "盛": "sheng",
    "尉": "yu", "万": "wan", "缪": "miao", "宁": "ning", "纪": "ji",
    "华": "hua", "俞": "yu", "柏": "bai", "贾": "jia", "殷": "yin",
    "应": "ying", "员": "yun", "折": "she", "秘": "bi", "冼": "xian",
    "褚": "chu", "费": "fei", "庞": "pang", "樊": "fan", "莫": "mo",
    "肖": "xiao", "陆": "lu", "叶": "ye", "钱": "qian", "赵": "zhao",
    "孙": "sun", "周": "zhou", "吴": "wu", "郑": "zheng", "冯": "feng",
    "陈": "chen", "蒋": "jiang", "韩": "han", "杨": "yang", "朱": "zhu",
    "秦": "qin", "许": "xu", "何": "he", "吕": "lv", "施": "shi",
    "张": "zhang", "孔": "kong", "曹": "cao", "严": "yan", "金": "jin",
    "魏": "wei", "陶": "tao", "姜": "jiang", "戚": "qi", "谢": "xie",
    "邹": "zou", "喻": "yu", "苏": "su", "潘": "pan", "葛": "ge",
    "范": "fan", "彭": "peng", "鲁": "lu", "韦": "wei", "昌": "chang",
    "马": "ma", "苗": "miao", "凤": "feng", "花": "hua", "方": "fang",
    "袁": "yuan", "柳": "liu", "鲍": "bao", "史": "shi", "唐": "tang",
    "薛": "xue", "雷": "lei", "贺": "he", "倪": "ni", "汤": "tang",
    "滕": "teng", "罗": "luo", "毕": "bi", "郝": "hao", "邬": "wu",
    "安": "an", "常": "chang", "于": "yu", "时": "shi", "傅": "fu",
    "皮": "pi", "卞": "bian", "齐": "qi", "康": "kang", "伍": "wu",
    "余": "yu", "元": "yuan", "卜": "bu", "顾": "gu", "孟": "meng",
    "平": "ping", "黄": "huang", "和": "he", "穆": "mu", "萧": "xiao",
    "尹": "yin", "姚": "yao", "邵": "shao", "湛": "zhan", "汪": "wang",
    "祁": "qi", "毛": "mao", "禹": "yu", "狄": "di", "米": "mi",
    "贝": "bei", "明": "ming", "臧": "zang", "计": "ji", "伏": "fu",
    "成": "cheng", "戴": "dai", "谈": "tan", "宋": "song", "茅": "mao",
    "熊": "xiong", "舒": "shu", "屈": "qu", "项": "xiang", "祝": "zhu",
    "董": "dong", "梁": "liang", "杜": "du", "阮": "ruan", "蓝": "lan",
    "闵": "min", "席": "xi", "季": "ji", "麻": "ma", "强": "qiang",
    "路": "lu", "娄": "lou", "危": "wei", "江": "jiang", "童": "tong",
    "颜": "yan", "郭": "guo", "梅": "mei", "林": "lin", "刁": "diao",
    "钟": "zhong", "徐": "xu", "邱": "qiu", "骆": "luo", "高": "gao",
    "夏": "xia", "蔡": "cai", "田": "tian", "樊": "fan", "胡": "hu",
    "凌": "ling", "霍": "huo", "虞": "yu", "支": "zhi", "柯": "ke",
    "管": "guan", "卢": "lu", "经": "jing", "房": "fang", "裘": "qiu",
    "干": "gan", "应": "ying", "宗": "zong", "丁": "ding", "宣": "xuan",
    "贲": "ben", "邓": "deng", "郁": "yu", "杭": "hang", "洪": "hong",
    "包": "bao", "诸": "zhu", "左": "zuo", "石": "shi", "崔": "cui",
    "吉": "ji", "钮": "niu", "龚": "gong", "程": "cheng", "嵇": "ji",
    "邢": "xing", "滑": "hua", "裴": "pei", "荣": "rong", "翁": "weng",
    "荀": "xun", "羊": "yang", "惠": "hui", "甄": "zhen", "曲": "qu",
    "家": "jia", "封": "feng", "芮": "rui", "羿": "yi", "储": "chu",
    "靳": "jin", "汲": "ji", "邴": "bing", "糜": "mi", "松": "song",
    "井": "jing", "段": "duan", "富": "fu", "巫": "wu", "乌": "wu",
    "焦": "jiao", "巴": "ba", "弓": "gong", "牧": "mu", "隗": "kui",
    "山": "shan", "谷": "gu", "车": "che", "侯": "hou", "宓": "mi",
    "蓬": "peng", "全": "quan", "郗": "xi", "班": "ban", "仰": "yang",
    "秋": "qiu", "仲": "zhong", "伊": "yi", "宫": "gong", "仇": "qiu",
    "栾": "luan", "暴": "bao", "甘": "gan", "钭": "tou", "厉": "li",
    "戎": "rong", "祖": "zu", "武": "wu", "符": "fu", "刘": "liu",
    "景": "jing", "詹": "zhan", "束": "shu", "龙": "long", "幸": "xing",
    "司": "si", "韶": "shao", "郜": "gao", "黎": "li", "蓟": "ji",
    "薄": "bo", "印": "yin", "宿": "su", "白": "bai", "怀": "huai",
    "蒲": "pu", "邰": "tai", "从": "cong", "鄂": "e", "索": "suo",
    "咸": "xian", "籍": "ji", "赖": "lai", "卓": "zhuo", "蔺": "lin",
    "屠": "tu", "蒙": "meng", "池": "chi", "乔": "qiao", "阴": "yin",
    "胥": "xu", "能": "nai", "苍": "cang", "双": "shuang", "闻": "wen",
    "莘": "shen", "党": "dang", "翟": "zhai", "谭": "tan", "贡": "gong",
    "劳": "lao", "逄": "pang", "姬": "ji", "申": "shen", "扶": "fu",
    "堵": "du", "冉": "ran", "宰": "zai", "郦": "li", "雍": "yong",
    "却": "que", "璩": "qu", "桑": "sang", "桂": "gui", "濮": "pu",
    "牛": "niu", "寿": "shou", "通": "tong", "边": "bian", "扈": "hu",
    "燕": "yan", "冀": "ji", "郏": "jia", "浦": "pu", "尚": "shang",
    "农": "nong", "温": "wen", "别": "bie", "庄": "zhuang", "晏": "yan",
    "柴": "chai", "瞿": "qu", "阎": "yan", "充": "chong", "慕": "mu",
    "连": "lian", "茹": "ru", "习": "xi", "宦": "huan", "艾": "ai",
    "鱼": "yu", "容": "rong", "向": "xiang", "古": "gu", "易": "yi",
    "慎": "shen", "戈": "ge", "廖": "liao", "庾": "yu", "终": "zhong",
    "暨": "ji", "居": "ju", "衡": "heng", "步": "bu", "都": "du",
    "耿": "geng", "满": "man", "弘": "hong", "匡": "kuang", "国": "guo",
    "文": "wen", "寇": "kou", "广": "guang", "禄": "lu", "阙": "que",
    "东": "dong", "欧": "ou", "殳": "shu", "沃": "wo", "利": "li",
    "蔚": "yu", "越": "yue", "夔": "kui", "隆": "long", "师": "shi",
    "巩": "gong", "厍": "she", "聂": "nie", "晁": "chao", "勾": "gou",
    "敖": "ao", "融": "rong", "冷": "leng", "訾": "zi", "辛": "xin",
    "阚": "kan", "那": "na", "简": "jian", "饶": "rao", "空": "kong",
    "曾": "zeng", "毋": "wu", "沙": "sha", "乜": "nie", "养": "yang",
    "鞠": "ju", "须": "xu", "丰": "feng", "巢": "chao", "关": "guan",
    "蒯": "kuai", "相": "xiang", "查": "zha", "后": "hou", "荆": "jing",
    "红": "hong", "游": "you", "竺": "zhu", "权": "quan", "逯": "lu",
    "盖": "ge", "益": "yi", "桓": "huan", "公": "gong", "王": "wang",
    "李": "li",
}

_GIVEN_NAME_EXTRAS: dict[str, str] = {
    "鑫": "xin", "楠": "nan", "皓": "hao", "睿": "rui", "琪": "qi",
    "婷": "ting", "梓": "zi", "怡": "yi", "婧": "jing", "媛": "yuan",
    "淼": "miao", "轩": "xuan", "涵": "han", "璧": "bi", "壁": "bi",
    "岚": "lan", "煜": "yu", "昊": "hao", "晟": "sheng", "铭": "ming",
    "钰": "yu", "锐": "rui", "铮": "zheng", "霖": "lin", "雯": "wen",
    "霏": "fei", "馨": "xin", "玥": "yue", "琳": "lin", "琦": "qi",
    "瑶": "yao", "璐": "lu", "璇": "xuan", "彤": "tong", "彦": "yan",
    "彬": "bin", "炫": "xuan", "烨": "ye", "炜": "wei", "焕": "huan",
    "茜": "qian", "茗": "ming", "菲": "fei", "萱": "xuan", "薇": "wei",
    "宸": "chen", "宇": "yu", "泽": "ze", "浩": "hao", "涛": "tao",
    "瀚": "han", "泓": "hong", "潇": "xiao", "沐": "mu", "沛": "pei",
    "峻": "jun", "峥": "zheng", "嵘": "rong", "昱": "yu", "昕": "xin",
    "晨": "chen", "曦": "xi", "晗": "han", "昭": "zhao", "晖": "hui",
    "旭": "xu", "畅": "chang", "奕": "yi", "弈": "yi", "翊": "yi",
    "翔": "xiang", "翰": "han", "翱": "ao", "喆": "zhe", "哲": "zhe",
    "嘉": "jia", "硕": "shuo", "磊": "lei", "磊": "lei", "坤": "kun",
    "培": "pei", "均": "jun", "城": "cheng", "峰": "feng", "凯": "kai",
    "博": "bo", "毅": "yi", "恒": "heng", "悦": "yue", "慧": "hui",
    "思": "si", "念": "nian", "悠": "you", "然": "ran", "熙": "xi",
    "阳": "yang", "明": "ming", "亮": "liang", "杰": "jie", "俊": "jun",
    "伟": "wei", "勇": "yong", "军": "jun", "刚": "gang", "强": "qiang",
    "敏": "min", "静": "jing", "丽": "li", "娟": "juan", "燕": "yan",
    "艳": "yan", "玲": "ling", "霞": "xia", "芳": "fang", "秀": "xiu",
    "华": "hua", "平": "ping", "波": "bo", "鹏": "peng", "朋": "peng",
    "超": "chao", "飞": "fei", "龙": "long", "辉": "hui", "斌": "bin",
    "兵": "bing", "涛": "tao", "健": "jian", "宁": "ning", "乐": "le",
    "萌": "meng", "蕾": "lei", "萍": "ping", "颖": "ying", "雪": "xue",
    "梅": "mei", "兰": "lan", "竹": "zhu", "菊": "ju", "欣": "xin",
    "佳": "jia", "美": "mei", "晓": "xiao", "小": "xiao", "大": "da",
    "志": "zhi", "建": "jian", "国": "guo", "文": "wen", "海": "hai",
    "东": "dong", "南": "nan", "西": "xi", "北": "bei", "中": "zhong",
    "正": "zheng", "清": "qing", "新": "xin", "荣": "rong", "春": "chun",
    "夏": "xia", "秋": "qiu", "冬": "dong", "云": "yun", "风": "feng",
    "雨": "yu", "霜": "shuang", "冰": "bing", "洁": "jie", "玉": "yu",
    "珍": "zhen", "珠": "zhu", "瑞": "rui", "祥": "xiang", "福": "fu",
    "安": "an", "康": "kang", "顺": "shun", "兴": "xing", "发": "fa",
    "财": "cai", "富": "fu", "贵": "gui", "雅": "ya", "韵": "yun",
    "诗": "shi", "书": "shu", "画": "hua", "琴": "qin", "棋": "qi",
    "剑": "jian", "锋": "feng", "威": "wei", "武": "wu", "雄": "xiong",
    "英": "ying", "豪": "hao", "杰": "jie", "才": "cai", "德": "de",
    "仁": "ren", "义": "yi", "礼": "li", "智": "zhi", "信": "xin",
    "忠": "zhong", "孝": "xiao", "诚": "cheng", "谦": "qian", "恭": "gong",
    "敬": "jing", "勤": "qin", "勉": "mian", "励": "li", "进": "jin",
    "达": "da", "通": "tong", "成": "cheng", "功": "gong", "业": "ye",
    "立": "li", "宏": "hong", "伟": "wei", "博": "bo", "远": "yuan",
    "广": "guang", "深": "shen", "厚": "hou", "重": "zhong", "高": "gao",
    "山": "shan", "川": "chuan", "河": "he", "湖": "hu", "江": "jiang",
    "森": "sen", "林": "lin", "木": "mu", "松": "song", "柏": "bo",
    "杨": "yang", "柳": "liu", "枫": "feng", "桦": "hua", "桐": "tong",
    "榕": "rong", "樱": "ying", "桃": "tao", "杏": "xing", "桂": "gui",
    "荷": "he", "莲": "lian", "蓉": "rong", "芝": "zhi", "芷": "zhi",
    "若": "ruo", "芸": "yun", "苏": "su", "苏": "su", "茉": "mo",
    "莉": "li", "莎": "sha", "萌": "meng", "蔚": "wei", "蔓": "man",
    "蔡": "cai", "加": "jia", "涌": "yong", "会": "hui", "岩": "yan",
    "园": "yuan", "力": "li", "丁": "ding", "特": "te", "周": "zhou",
}


def _char_to_pinyin(ch: str, is_first: bool = False) -> str:
    if ch.isascii():
        return ch.lower() if ch.isalnum() else ""
    if is_first and ch in _SURNAME_OVERRIDES:
        return _SURNAME_OVERRIDES[ch]
    if ch in _GIVEN_NAME_EXTRAS:
        return _GIVEN_NAME_EXTRAS[ch]
    try:
        gb = ch.encode("gb2312")
    except UnicodeEncodeError:
        return ""
    if len(gb) != 2:
        return ""
    code = (gb[0] << 8) + gb[1]
    if code < 0xB0A1 or code > 0xD7F9:
        return ""
    # 二分查找 GB2312 一级字表边界
    lo, hi = 0, len(_GB2312_PINYIN_BOUNDARIES) - 1
    ans = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        if _GB2312_PINYIN_BOUNDARIES[mid][0] <= code:
            ans = _GB2312_PINYIN_BOUNDARIES[mid][1]
            lo = mid + 1
        else:
            hi = mid - 1
    return ans


def name_to_pinyin(name: str) -> str:
    """将中文姓名转为小写全拼（例如 '王秀丽' -> 'wangxiuli'）。"""
    cleaned = re.sub(r"\s+", "", (name or "").strip())
    if not cleaned:
        return ""
    parts = [_char_to_pinyin(ch, is_first=(idx == 0)) for idx, ch in enumerate(cleaned)]
    out = "".join(p for p in parts if p)
    return re.sub(r"[^a-z0-9]", "", out.lower())


def split_owners(raw: str | None) -> list[str]:
    """拆分项目负责人字段（支持 '李力丁、康特'、'张三,李四' 等多负责人格式）。"""
    if not raw:
        return []
    tokens = re.split(r"[、,，;/；|]+", str(raw).strip())
    return [t.strip() for t in tokens if t.strip()]


def owner_matches_user(user: dict | None, owner_raw: str | None) -> bool:
    """严格判断某项目的 owner 字段是否显式指向该用户（用于邮件投递，不因 admin 角色匹配全量项目）。"""
    if not user:
        return False
    owners = split_owners(owner_raw)
    if not owners:
        return False
    display = str(user.get("display_name") or "").strip()
    username = str(user.get("username") or "").strip().lower()
    for owner in owners:
        if display and owner == display:
            return True
        if username and owner.lower() == username:
            return True
        if username and name_to_pinyin(owner) == username:
            return True
    return False


def user_owns_project(user: dict | None, project: dict) -> bool:
    """判断用户是否有权访问该项目（superadmin/admin 全部可见；普通用户按负责人匹配）。"""
    if not user:
        return False
    role = user.get("role")
    if role in ("superadmin", "admin"):
        return True
    return owner_matches_user(user, project.get("owner"))


def hash_password(password: str, salt: str | None = None) -> str:
    s = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256$120000${s}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, iter_str, salt, expected_hex = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iter_str)
    except (ValueError, AttributeError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iters)
    return hmac.compare_digest(dk.hex(), expected_hex)


def _now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


class PlatformDB:
    """线程安全的轻量 SQLite 管理端存储。"""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=16)
        self._cache_lock = threading.Lock()
        self._filter_options_cache: dict[tuple | None, tuple[float, dict]] = {}
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _new_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA cache_size=-64000")
        conn.execute("PRAGMA temp_store=MEMORY")
        try:
            conn.execute("PRAGMA mmap_size=268435456")
        except sqlite3.OperationalError:
            pass
        return conn

    def _borrow_conn(self) -> sqlite3.Connection:
        try:
            return self._pool.get_nowait()
        except queue.Empty:
            return self._new_conn()

    def _return_conn(self, conn: sqlite3.Connection, *, discard: bool = False) -> None:
        if discard:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        while True:
            try:
                c = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                c.close()
            except Exception:
                pass

    def _invalidate_ledger_cache(self) -> None:
        with self._cache_lock:
            self._filter_options_cache.clear()

    @contextlib.contextmanager
    def _connect(self):
        conn = self._borrow_conn()
        broken = False
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                broken = True
            raise
        finally:
            self._return_conn(conn, discard=broken)

    @contextlib.contextmanager
    def _read_conn(self):
        """只读查询连接：从有界连接池借出，不持有 Python 全局写锁，充分发挥 SQLite WAL 并发读能力。"""
        conn = self._borrow_conn()
        broken = False
        try:
            yield conn
        except Exception:
            try:
                conn.rollback()
            except Exception:
                broken = True
            raise
        finally:
            self._return_conn(conn, discard=broken)

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    email TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    email_notify TEXT NOT NULL DEFAULT 'batch',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_login_at TEXT
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_username TEXT NOT NULL,
                    actor_role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    client_ip TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
                CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(id DESC);
                CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY,
                    project_name TEXT NOT NULL DEFAULT '',
                    app_name TEXT NOT NULL DEFAULT '',
                    app_code TEXT NOT NULL DEFAULT '',
                    department TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    git_url TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT 'main',
                    status TEXT NOT NULL DEFAULT '在研',
                    tech_stack TEXT NOT NULL DEFAULT '',
                    project_type TEXT NOT NULL DEFAULT '',
                    core_flows TEXT NOT NULL DEFAULT '',
                    scope_out TEXT NOT NULL DEFAULT '',
                    materials_dir TEXT NOT NULL DEFAULT '',
                    weights TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    loc_total INTEGER,
                    file_count INTEGER,
                    languages_json TEXT NOT NULL DEFAULT '{}',
                    last_commit_at TEXT,
                    last_commit_author TEXT NOT NULL DEFAULT '',
                    last_commit_subject TEXT NOT NULL DEFAULT '',
                    metrics_updated_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS platform_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS prompt_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt_key TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_prompt_versions_key ON prompt_versions(prompt_key, version DESC);
                CREATE TABLE IF NOT EXISTS git_credentials (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL DEFAULT '',
                    protocol TEXT NOT NULL DEFAULT 'https',
                    host TEXT NOT NULL,
                    path_prefix TEXT NOT NULL DEFAULT '',
                    username TEXT NOT NULL,
                    secret TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS email_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_date TEXT NOT NULL DEFAULT '',
                    run_id TEXT NOT NULL DEFAULT '',
                    recipient_email TEXT NOT NULL,
                    recipient_name TEXT NOT NULL DEFAULT '',
                    recipient_type TEXT NOT NULL DEFAULT 'owner',
                    project_ids_json TEXT NOT NULL DEFAULT '[]',
                    subject TEXT NOT NULL DEFAULT '',
                    attachment_names_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'sent',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_email_logs_created ON email_logs(id DESC);
                CREATE TABLE IF NOT EXISTS issue_triages (
                    project_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    item_id TEXT NOT NULL DEFAULT '',
                    level TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    evidence_text TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    reason TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_role TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, fingerprint)
                );
                CREATE INDEX IF NOT EXISTS idx_issue_triages_project ON issue_triages(project_id, status);
                CREATE TABLE IF NOT EXISTS audit_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_key TEXT NOT NULL,
                    run_date TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    project_name TEXT NOT NULL DEFAULT '',
                    department TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT '',
                    dimension TEXT NOT NULL DEFAULT '',
                    item_id TEXT NOT NULL DEFAULT '',
                    item_name TEXT NOT NULL DEFAULT '',
                    level TEXT NOT NULL DEFAULT 'P3',
                    issue_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL,
                    need_fix TEXT NOT NULL DEFAULT '是',
                    planned_due_date TEXT NOT NULL DEFAULT '',
                    is_fixed TEXT NOT NULL DEFAULT '否',
                    actual_fix_date TEXT NOT NULL DEFAULT '',
                    remark TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(run_date, run_id, project_id, fingerprint)
                );
                CREATE INDEX IF NOT EXISTS idx_audit_ledger_batch ON audit_ledger(run_date DESC, run_id DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_ledger_fp ON audit_ledger(project_id, fingerprint, id DESC);
                CREATE TABLE IF NOT EXISTS audit_ledger_synced_batches (
                    run_date TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY(run_date, run_id)
                );
                CREATE TABLE IF NOT EXISTS audit_ledger_app_anchor (
                    project_id TEXT PRIMARY KEY,
                    first_week_monday TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_ledger_app_weeks (
                    project_id TEXT NOT NULL,
                    level_group TEXT NOT NULL,
                    week_monday TEXT NOT NULL,
                    run_date TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    PRIMARY KEY(project_id, level_group, week_monday)
                );
                """
            )
            # 兼容已有数据库：为 projects 表补齐应用名称/应用标识、VCS 类型、连通性巡检及近 7 天代码修改量字段
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
            added_app_cols = ("app_name" not in cols) or ("app_code" not in cols)
            for col_name, col_def in (
                ("app_name", "TEXT NOT NULL DEFAULT ''"),
                ("app_code", "TEXT NOT NULL DEFAULT ''"),
                ("vcs_type", "TEXT NOT NULL DEFAULT 'git'"),
                ("git_check_ok", "INTEGER"),
                ("git_check_error", "TEXT NOT NULL DEFAULT ''"),
                ("git_checked_at", "TEXT"),
                ("weekly_churn_lines", "INTEGER"),
                ("weekly_added_lines", "INTEGER"),
                ("weekly_deleted_lines", "INTEGER"),
                ("weekly_commits", "INTEGER"),
            ):
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE projects ADD COLUMN {col_name} {col_def}")
            if added_app_cols:
                # 首次升级时，将备注中的「应用 / 应用标识」迁移到独立字段，并将「项目名 / 仓库名」规范为纯项目名
                legacy_rows = conn.execute(
                    "SELECT project_id, project_name, app_name, app_code, git_url, notes FROM projects"
                ).fetchall()
                for lr in legacy_rows:
                    if (lr["app_name"] or "").strip() or (lr["app_code"] or "").strip():
                        continue
                    old_pname = str(lr["project_name"] or "").strip()
                    p_app, p_code, p_src_proj = parse_app_meta_from_notes(str(lr["notes"] or ""))
                    new_pname = p_src_proj or extract_project_group(old_pname) or old_pname
                    new_app = p_app or derive_app_name(old_pname, str(lr["git_url"] or ""), str(lr["project_id"] or ""))
                    conn.execute(
                        "UPDATE projects SET project_name = ?, app_name = ?, app_code = ? WHERE project_id = ?",
                        (new_pname, new_app, p_code, lr["project_id"]),
                    )
            # 兼容已有数据库：为 audit_ledger 表补齐应用名、代码地址、分支、证据/影响拆分列、人工修改时限与删除标记字段
            ledger_cols = {r["name"] for r in conn.execute("PRAGMA table_info(audit_ledger)").fetchall()}
            added_manual_col = "planned_due_manual" not in ledger_cols
            for col_name, col_def in (
                ("app_name", "TEXT NOT NULL DEFAULT ''"),
                ("git_url", "TEXT NOT NULL DEFAULT ''"),
                ("branch", "TEXT NOT NULL DEFAULT ''"),
                ("evidence_text", "TEXT NOT NULL DEFAULT ''"),
                ("impact", "TEXT NOT NULL DEFAULT ''"),
                ("planned_due_manual", "INTEGER NOT NULL DEFAULT 0"),
                ("occurrence_count", "INTEGER NOT NULL DEFAULT 0"),
                ("occurrence_dates", "TEXT NOT NULL DEFAULT ''"),
                ("deleted_at", "TEXT"),
            ):
                if col_name not in ledger_cols:
                    conn.execute(f"ALTER TABLE audit_ledger ADD COLUMN {col_name} {col_def}")
            # 兼容已有数据库：为 audit_ledger_synced_batches 补齐批次变更标记 run_marker
            sb_cols = {r["name"] for r in conn.execute("PRAGMA table_info(audit_ledger_synced_batches)").fetchall()}
            if "run_marker" not in sb_cols:
                conn.execute("ALTER TABLE audit_ledger_synced_batches ADD COLUMN run_marker TEXT NOT NULL DEFAULT ''")
            # 补齐台账高频查询复合索引（部分索引跳过软删除行）
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_ledger_active_batch_level
                    ON audit_ledger(batch_key, level, project_name, item_id) WHERE deleted_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_ledger_active_project_batch
                    ON audit_ledger(project_id, batch_key, level) WHERE deleted_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_ledger_active_overdue
                    ON audit_ledger(need_fix, is_fixed, planned_due_date) WHERE deleted_at IS NULL;
                """
            )
            if added_manual_col:
                # 首次升级：对尚未人工修改过的历史台账行按各自批次日期重新纠正计划完成时间
                rows_to_fix = conn.execute(
                    "SELECT id, run_date, level, planned_due_date, updated_by FROM audit_ledger"
                ).fetchall()
                for r in rows_to_fix:
                    if str(r["updated_by"] or "").strip():
                        conn.execute("UPDATE audit_ledger SET planned_due_manual = 1 WHERE id = ?", (int(r["id"]),))
                    else:
                        expected_due = calc_planned_due_date(str(r["run_date"] or ""), str(r["level"] or "P3"))
                        if str(r["planned_due_date"] or "") != expected_due:
                            conn.execute(
                                "UPDATE audit_ledger SET planned_due_date = ? WHERE id = ?",
                                (expected_due, int(r["id"])),
                            )

    @staticmethod
    def _public_user(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "email": row["email"] or "",
            "must_change_password": bool(row["must_change_password"]),
            "email_notify": row["email_notify"] or "batch",
            "is_active": bool(row["is_active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_login_at": row["last_login_at"],
        }

    def ensure_initial_superadmin(self, legacy_token: str = "") -> tuple[str, str] | None:
        """若尚无超级管理员，自动初始化一个（返回 (username, initial_password) 仅在新建时非空）。"""
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM users WHERE role = 'superadmin' LIMIT 1"
            ).fetchone()
            if existing:
                return None
            username = (os.environ.get("AUDIT_INIT_ADMIN_USER") or "admin").strip()
            if not USERNAME_RE.match(username):
                username = "admin"
            env_pass = (os.environ.get("AUDIT_INIT_ADMIN_PASS") or "").strip()
            if env_pass:
                password = env_pass
                must_change = 0
            elif legacy_token and len(legacy_token.strip()) >= 6:
                password = legacy_token.strip()
                must_change = 1
            else:
                password = secrets.token_urlsafe(12)
                must_change = 1
            now = _now_iso()
            conn.execute(
                """
                INSERT INTO users (username, display_name, role, email, password_hash,
                                   must_change_password, email_notify, is_active, created_at, updated_at)
                VALUES (?, ?, 'superadmin', ?, ?, ?, 'batch', 1, ?, ?)
                """,
                (username, "系统运维管理员", f"{username}@shineyue.com",
                 hash_password(password), must_change, now, now),
            )
            return username, password

    # ---------- 认证与会话 ----------

    def authenticate(self, username: str, password: str) -> dict | None:
        uname = (username or "").strip()
        if not uname or not password:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE lower(username) = lower(?) LIMIT 1",
                (uname,),
            ).fetchone()
            if not row or not row["is_active"]:
                return None
            if not verify_password(password, row["password_hash"]):
                return None
            now = _now_iso()
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
            return self._public_user(updated)

    def create_session(self, user_id: int, ttl_sec: int = SESSION_TTL_SEC) -> str:
        token = secrets.token_urlsafe(32)
        now = dt.datetime.now()
        exp = now.timestamp() + ttl_sec
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now.timestamp(),))
            conn.execute(
                "INSERT INTO sessions (token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                (token, user_id, exp, now.isoformat(timespec="seconds")),
            )
        return token

    def get_session_user(self, token: str | None) -> dict | None:
        if not token:
            return None
        now_ts = dt.datetime.now().timestamp()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.* FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = ? AND s.expires_at > ? AND u.is_active = 1
                LIMIT 1
                """,
                (token, now_ts),
            ).fetchone()
            return self._public_user(row)

    def revoke_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    def revoke_user_sessions(self, user_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    # ---------- 用户 CRUD ----------

    def list_users(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY CASE role WHEN 'superadmin' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END, id ASC"
            ).fetchall()
            return [self._public_user(r) for r in rows if r is not None]

    def get_user(self, user_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._public_user(row)

    def create_user(self, *, username: str, display_name: str, role: str,
                    password: str, email: str = "", must_change_password: bool = True,
                    email_notify: str = "batch") -> dict:
        uname = (username or "").strip().lower()
        dname = (display_name or "").strip() or uname
        em = (email or "").strip()
        if not USERNAME_RE.match(uname):
            raise ValueError("用户名需为 2-64 位字母、数字、点、横线或下划线")
        if role not in ROLES:
            raise ValueError(f"角色必须是 {', '.join(ROLES)}")
        if len(password or "") < 6:
            raise ValueError("密码长度不能少于 6 位")
        if em and not EMAIL_RE.match(em):
            raise ValueError(f"邮箱格式无效：{em}")
        if email_notify not in EMAIL_NOTIFY_MODES:
            email_notify = "batch"
        now = _now_iso()
        with self._lock, self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO users (username, display_name, role, email, password_hash,
                                       must_change_password, email_notify, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (uname, dname, role, em, hash_password(password),
                     1 if must_change_password else 0, email_notify, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"用户名已存在：{uname}") from exc
            row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            return self._public_user(row)  # type: ignore[return-value]

    def update_user(self, user_id: int, *, display_name: str | None = None,
                    role: str | None = None, email: str | None = None,
                    is_active: bool | None = None, email_notify: str | None = None) -> dict:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise KeyError("用户不存在")
            next_role = role if role is not None else row["role"]
            next_active = int(bool(is_active)) if is_active is not None else int(row["is_active"])
            if next_role not in ROLES:
                raise ValueError(f"角色必须是 {', '.join(ROLES)}")
            # 防止停用或降级最后一个启用的超级管理员
            if row["role"] == "superadmin" and (next_role != "superadmin" or not next_active):
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'superadmin' AND is_active = 1 AND id != ?",
                    (user_id,),
                ).fetchone()[0]
                if cnt < 1:
                    raise ValueError("系统至少须保留一个启用的超级管理员")
            next_display = (display_name.strip() if display_name is not None else row["display_name"]) or row["username"]
            next_email = email.strip() if email is not None else (row["email"] or "")
            if next_email and not EMAIL_RE.match(next_email):
                raise ValueError(f"邮箱格式无效：{next_email}")
            next_notify = email_notify if email_notify in EMAIL_NOTIFY_MODES else (row["email_notify"] or "batch")
            conn.execute(
                """
                UPDATE users
                SET display_name = ?, role = ?, email = ?, is_active = ?, email_notify = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_display, next_role, next_email, next_active, next_notify, _now_iso(), user_id),
            )
            if not next_active:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            assert updated is not None
            return self._public_user(updated)  # type: ignore[return-value]

    def change_password(self, user_id: int, new_password: str, *,
                        old_password: str | None = None, must_change_password: bool = False) -> None:
        if len(new_password or "") < 6:
            raise ValueError("新密码长度不能少于 6 位")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise KeyError("用户不存在")
            if old_password is not None and not verify_password(old_password, row["password_hash"]):
                raise ValueError("原密码不正确")
            conn.execute(
                "UPDATE users SET password_hash = ?, must_change_password = ?, updated_at = ? WHERE id = ?",
                (hash_password(new_password), 1 if must_change_password else 0, _now_iso(), user_id),
            )

    def delete_user(self, user_id: int, actor_id: int | None = None) -> None:
        if actor_id is not None and user_id == actor_id:
            raise ValueError("不能删除当前正在登录的账号")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise KeyError("用户不存在")
            if row["role"] == "superadmin":
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'superadmin' AND is_active = 1 AND id != ?",
                    (user_id,),
                ).fetchone()[0]
                if cnt < 1:
                    raise ValueError("不能删除系统最后一个超级管理员")
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def preview_users_from_owners(self, owner_names: list[str], email_domain: str = "shineyue.com") -> list[dict]:
        """从项目负责人名单生成建议的用户名与 <姓名全拼>@shineyue.com 邮箱预览列表。"""
        domain = (email_domain or "shineyue.com").strip().lstrip("@") or "shineyue.com"
        existing = self.list_users()
        existing_by_name = {u["display_name"]: u for u in existing}
        existing_usernames = {u["username"].lower() for u in existing}
        used_usernames = set(existing_usernames)

        unique_names: list[str] = []
        seen_names: set[str] = set()
        for raw in owner_names:
            for name in split_owners(raw):
                if name not in seen_names:
                    seen_names.add(name)
                    unique_names.append(name)

        preview: list[dict] = []
        for display_name in sorted(unique_names):
            ex = existing_by_name.get(display_name)
            if ex:
                preview.append({
                    "display_name": display_name,
                    "username": ex["username"],
                    "email": ex["email"],
                    "role": ex["role"],
                    "exists": True,
                })
                continue
            base = name_to_pinyin(display_name)
            if not base or len(base) < 2:
                base = f"user_{hashlib.md5(display_name.encode('utf-8')).hexdigest()[:6]}"
            cand = base
            suffix = 2
            while cand in used_usernames:
                cand = f"{base}{suffix}"
                suffix += 1
            used_usernames.add(cand)
            preview.append({
                "display_name": display_name,
                "username": cand,
                "email": f"{cand}@{domain}",
                "role": "user",
                "exists": False,
            })
        return preview

    # ---------- 审计日志 ----------

    def record_audit(self, actor: dict | None, action: str, target: str = "",
                     detail: str | dict = "", client_ip: str = "") -> None:
        uname = (actor or {}).get("username", "system")
        role = (actor or {}).get("role", "system")
        detail_str = json.dumps(detail, ensure_ascii=False) if isinstance(detail, dict) else str(detail or "")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (actor_username, actor_role, action, target, detail, client_ip, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (uname, role, action, target[:200], detail_str[:1000], client_ip[:64], _now_iso()),
            )

    def list_audit_logs(self, limit: int = 150) -> list[dict]:
        lim = max(1, min(500, int(limit or 150)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (lim,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- 平台配置键值 ----------

    def get_setting(self, key: str, default: object = None) -> object:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM platform_settings WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except ValueError:
                return row["value"]

    def set_setting(self, key: str, value: object) -> None:
        raw = json.dumps(value, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO platform_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, raw, _now_iso()),
            )

    def get_stale_thresholds(self) -> dict[str, int]:
        raw = self.get_setting("stale_thresholds")
        warn_days, crit_days = 90, 180
        if isinstance(raw, dict):
            try:
                w = int(raw.get("warn_days", 90))
                c = int(raw.get("critical_days", 180))
                if 7 <= w < c <= 3650:
                    warn_days, crit_days = w, c
            except (TypeError, ValueError):
                pass
        return {"warn_days": warn_days, "critical_days": crit_days}

    def set_stale_thresholds(self, warn_days: int, critical_days: int) -> dict[str, int]:
        try:
            w = int(warn_days)
            c = int(critical_days)
        except (TypeError, ValueError) as exc:
            raise ValueError("长期未维护阈值必须为整数天数") from exc
        if w < 7 or c <= w or c > 3650:
            raise ValueError("预警天数须满足 7 <= 黄色预警天数 < 红色预警天数 <= 3650")
        data = {"warn_days": w, "critical_days": c}
        self.set_setting("stale_thresholds", data)
        return data

    # ---------- 项目管理与 CSV 双向同步 ----------

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> dict:
        try:
            langs = json.loads(row["languages_json"] or "{}")
            if not isinstance(langs, dict):
                langs = {}
        except ValueError:
            langs = {}
        keys = set(row.keys())
        out = {field: (row[field] or "") if field in keys else "" for field in PROJECT_CSV_FIELDS}
        out["vcs_type"] = vcs.detect_vcs_type(out.get("git_url", ""), out.get("vcs_type") or None)
        out.update({
            "loc_total": row["loc_total"],
            "file_count": row["file_count"],
            "languages": langs,
            "last_commit_at": row["last_commit_at"],
            "last_commit_author": row["last_commit_author"] or "",
            "last_commit_subject": row["last_commit_subject"] or "",
            "weekly_churn_lines": row["weekly_churn_lines"] if "weekly_churn_lines" in keys else None,
            "weekly_added_lines": row["weekly_added_lines"] if "weekly_added_lines" in keys else None,
            "weekly_deleted_lines": row["weekly_deleted_lines"] if "weekly_deleted_lines" in keys else None,
            "weekly_commits": row["weekly_commits"] if "weekly_commits" in keys else None,
            "metrics_updated_at": row["metrics_updated_at"],
            "git_check_ok": None if row["git_check_ok"] is None else bool(row["git_check_ok"]),
            "git_check_error": row["git_check_error"] or "",
            "git_checked_at": row["git_checked_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
        return out

    @staticmethod
    def validate_project_payload(data: dict) -> dict[str, str]:
        pid = str(data.get("project_id") or "").strip()
        if not PROJECT_ID_RE.match(pid):
            raise ValueError("project_id 仅允许字母/数字开头，包含字母、数字、点、横线或下划线（1-128 位）")
        raw_url = str(data.get("git_url") or data.get("repo_url") or "").strip()
        explicit_vcs = str(data.get("vcs_type") or "").strip().lower()
        if explicit_vcs and explicit_vcs not in vcs.VALID_VCS_TYPES:
            raise ValueError("仓库类型仅支持 git 或 svn")
        vcs_type = vcs.detect_vcs_type(raw_url, explicit_vcs or None)
        git_url = validate_git_url(raw_url, vcs_type=vcs_type)
        raw_branch = str(data.get("branch") or "").strip()
        if vcs_type == "svn":
            branch = raw_branch
            if branch:
                vcs.compose_svn_url(git_url, branch)
        else:
            branch = raw_branch or "main"
            if branch.startswith("-") or any(ch.isspace() for ch in branch) or ".." in branch:
                raise ValueError(f"分支名格式无效：{branch}")
        status = str(data.get("status") or "在研").strip() or "在研"
        if status not in VALID_PROJECT_STATUSES:
            raise ValueError(f"状态必须是 {' / '.join(VALID_PROJECT_STATUSES)}")
        cleaned = {field: str(data.get(field) or "").strip() for field in PROJECT_CSV_FIELDS}
        cleaned["project_id"] = pid
        cleaned["project_name"] = cleaned["project_name"] or str(data.get("项目") or "").strip() or pid
        cleaned["app_name"] = cleaned["app_name"] or str(data.get("应用名称") or "").strip()
        cleaned["app_code"] = cleaned["app_code"] or str(data.get("应用标识") or "").strip()
        cleaned["department"] = cleaned["department"] or str(data.get("业务板块") or "").strip()
        cleaned["owner"] = cleaned["owner"] or str(data.get("项目经理") or "").strip()
        cleaned["vcs_type"] = vcs_type
        cleaned["git_url"] = git_url
        cleaned["branch"] = branch
        cleaned["status"] = status
        return cleaned

    def export_projects_csv(self, target_csv: Path) -> None:
        rows = self.list_projects()
        target_csv.parent.mkdir(parents=True, exist_ok=True)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(PROJECT_CSV_FIELDS), extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in PROJECT_CSV_FIELDS})
        tmp = target_csv.with_suffix(".csv.tmp")
        tmp.write_text(buf.getvalue(), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target_csv)

    def seed_projects_from_csv(self, source_csv: Path, managed_csv: Path) -> int:
        """首次升级时把只读挂载的 projects.csv 迁移进 SQLite，并生成可写 managed CSV。"""
        with self._lock, self._connect() as conn:
            existing_cnt = conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        if existing_cnt > 0:
            if not managed_csv.is_file():
                self.export_projects_csv(managed_csv)
            return 0
        if not source_csv.is_file():
            return 0
        imported = 0
        now = _now_iso()
        with source_csv.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            with self._lock, self._connect() as conn:
                for row in reader:
                    pid = str(row.get("project_id") or "").strip()
                    if not pid or pid.startswith("#"):
                        continue
                    git_url = str(row.get("git_url") or row.get("repo_url") or "").strip()
                    vcs_type = vcs.detect_vcs_type(git_url, str(row.get("vcs_type") or "").strip() or None)
                    raw_branch = str(row.get("branch") or "").strip()
                    branch = raw_branch if vcs_type == "svn" else (raw_branch or "main")
                    vals = [
                        pid,
                        str(row.get("project_name") or pid).strip(),
                        str(row.get("app_name") or "").strip(),
                        str(row.get("app_code") or "").strip(),
                        str(row.get("department") or "").strip(),
                        str(row.get("owner") or "").strip(),
                        vcs_type,
                        git_url,
                        branch,
                        str(row.get("status") or "在研").strip() or "在研",
                        str(row.get("tech_stack") or "").strip(),
                        str(row.get("project_type") or "").strip(),
                        str(row.get("core_flows") or "").strip(),
                        str(row.get("scope_out") or "").strip(),
                        str(row.get("materials_dir") or "").strip(),
                        str(row.get("weights") or "").strip(),
                        str(row.get("notes") or "").strip(),
                        now,
                        now,
                    ]
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO projects (
                            project_id, project_name, app_name, app_code, department, owner, vcs_type, git_url, branch, status,
                            tech_stack, project_type, core_flows, scope_out, materials_dir, weights, notes,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        vals,
                    )
                    imported += 1
        if imported > 0:
            self.export_projects_csv(managed_csv)
        return imported

    def list_projects(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY CASE status WHEN '在研' THEN 0 WHEN '停用' THEN 1 ELSE 2 END, department ASC, project_id ASC"
            ).fetchall()
            return [self._row_to_project(r) for r in rows]

    def get_project(self, project_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            return self._row_to_project(row) if row else None

    def upsert_project(self, data: dict, *, create_only: bool = False,
                       managed_csv: Path | None = None) -> dict:
        cleaned = self.validate_project_payload(data)
        now = _now_iso()
        with self._lock, self._connect() as conn:
            exists = conn.execute(
                "SELECT project_id, vcs_type, git_url, branch FROM projects WHERE project_id = ?", (cleaned["project_id"],)
            ).fetchone()
            if create_only and exists:
                raise ValueError(f"项目 ID 已存在：{cleaned['project_id']}")
            if exists:
                git_changed = (
                    (exists["vcs_type"] or "git") != cleaned["vcs_type"]
                    or exists["git_url"] != cleaned["git_url"]
                    or exists["branch"] != cleaned["branch"]
                )
                conn.execute(
                    """
                    UPDATE projects
                    SET project_name=?, app_name=?, app_code=?, department=?, owner=?, vcs_type=?, git_url=?, branch=?, status=?,
                        tech_stack=?, project_type=?, core_flows=?, scope_out=?, materials_dir=?,
                        weights=?, notes=?, updated_at=?,
                        git_check_ok=CASE WHEN ? THEN NULL ELSE git_check_ok END,
                        git_check_error=CASE WHEN ? THEN '' ELSE git_check_error END
                    WHERE project_id=?
                    """,
                    (
                        cleaned["project_name"], cleaned["app_name"], cleaned["app_code"],
                        cleaned["department"], cleaned["owner"],
                        cleaned["vcs_type"], cleaned["git_url"], cleaned["branch"], cleaned["status"],
                        cleaned["tech_stack"], cleaned["project_type"], cleaned["core_flows"],
                        cleaned["scope_out"], cleaned["materials_dir"], cleaned["weights"],
                        cleaned["notes"], now,
                        1 if git_changed else 0, 1 if git_changed else 0,
                        cleaned["project_id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO projects (
                        project_id, project_name, app_name, app_code, department, owner, vcs_type, git_url, branch, status,
                        tech_stack, project_type, core_flows, scope_out, materials_dir, weights, notes,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cleaned["project_id"], cleaned["project_name"], cleaned["app_name"], cleaned["app_code"],
                        cleaned["department"],
                        cleaned["owner"], cleaned["vcs_type"], cleaned["git_url"], cleaned["branch"], cleaned["status"],
                        cleaned["tech_stack"], cleaned["project_type"], cleaned["core_flows"],
                        cleaned["scope_out"], cleaned["materials_dir"], cleaned["weights"],
                        cleaned["notes"], now, now,
                    ),
                )
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (cleaned["project_id"],)).fetchone()
            assert row is not None
            proj = self._row_to_project(row)
        if managed_csv is not None:
            self.export_projects_csv(managed_csv)
        return proj

    def batch_update_project_status(self, project_ids: list[str], status: str, *,
                                    managed_csv: Path | None = None) -> dict:
        target_status = (status or "").strip()
        if target_status not in VALID_PROJECT_STATUSES:
            raise ValueError(f"状态必须是 {' / '.join(VALID_PROJECT_STATUSES)}")
        clean_ids = [str(x).strip() for x in project_ids if str(x).strip()]
        clean_ids = list(dict.fromkeys(clean_ids))
        if not clean_ids:
            raise ValueError("请至少选择一个项目")
        now = _now_iso()
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock, self._connect() as conn:
            existing = [
                r["project_id"]
                for r in conn.execute(
                    f"SELECT project_id FROM projects WHERE project_id IN ({placeholders})",
                    clean_ids,
                ).fetchall()
            ]
            if existing:
                ph2 = ",".join("?" for _ in existing)
                conn.execute(
                    f"UPDATE projects SET status = ?, updated_at = ? WHERE project_id IN ({ph2})",
                    [target_status, now, *existing],
                )
        if managed_csv is not None and existing:
            self.export_projects_csv(managed_csv)
        return {"updated": len(existing), "status": target_status, "project_ids": existing}

    def batch_update_projects_meta(
        self,
        project_ids: list[str],
        *,
        department: str | None = None,
        owner: str | None = None,
        owner_mode: str = "replace",
        managed_csv: Path | None = None,
    ) -> dict:
        """原子批量调整项目所属部门和/或负责人（支持替换、追加、移除）。"""
        if owner_mode not in ("replace", "append", "remove"):
            raise ValueError("owner_mode 必须是 replace、append 或 remove")
        clean_ids = list(dict.fromkeys(str(x).strip() for x in project_ids if str(x).strip()))
        if not clean_ids:
            raise ValueError("请至少选择一个项目")
        set_dept = department is not None
        set_owner = owner is not None
        if not set_dept and not set_owner:
            raise ValueError("请至少指定要修改的板块或项目经理")
        dept_val = (department or "").strip()[:100]
        owner_tokens = [s.strip() for s in re.split(r"[、,，/;；]+", (owner or "").strip()) if s.strip()]
        if set_owner and owner_mode in ("append", "remove") and not owner_tokens:
            raise ValueError("追加或移除模式必须填写项目经理姓名")

        now = _now_iso()
        placeholders = ",".join("?" for _ in clean_ids)
        updated_ids: list[str] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT project_id, department, owner FROM projects WHERE project_id IN ({placeholders})",
                clean_ids,
            ).fetchall()
            for r in rows:
                pid = r["project_id"]
                new_dept = dept_val if set_dept else (r["department"] or "")
                new_owner = r["owner"] or ""
                if set_owner:
                    if owner_mode == "replace":
                        new_owner = "、".join(dict.fromkeys(owner_tokens))
                    else:
                        cur_list = [s.strip() for s in re.split(r"[、,，/;；]+", new_owner) if s.strip()]
                        if owner_mode == "append":
                            merged = list(dict.fromkeys([*cur_list, *owner_tokens]))
                            new_owner = "、".join(merged)
                        elif owner_mode == "remove":
                            rem_set = set(owner_tokens)
                            new_owner = "、".join([x for x in cur_list if x not in rem_set])
                conn.execute(
                    "UPDATE projects SET department = ?, owner = ?, updated_at = ? WHERE project_id = ?",
                    (new_dept, new_owner, now, pid),
                )
                updated_ids.append(pid)
        if managed_csv is not None and updated_ids:
            self.export_projects_csv(managed_csv)
        return {"updated": len(updated_ids), "project_ids": updated_ids}

    def list_project_triages(self, project_id: str) -> dict[str, dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM issue_triages WHERE project_id = ?",
                (project_id,),
            ).fetchall()
            return {
                r["fingerprint"]: {
                    "project_id": r["project_id"],
                    "fingerprint": r["fingerprint"],
                    "item_id": r["item_id"],
                    "level": r["level"],
                    "title": r["title"],
                    "evidence_text": r["evidence_text"],
                    "status": r["status"],
                    "reason": r["reason"],
                    "updated_by": r["updated_by"],
                    "updated_role": r["updated_role"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            }

    def count_exempted_by_project(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT project_id, COUNT(*) AS cnt FROM issue_triages WHERE status = 'exempted' GROUP BY project_id"
            ).fetchall()
            return {r["project_id"]: int(r["cnt"]) for r in rows}

    def upsert_issue_triage(
        self,
        *,
        project_id: str,
        fingerprint: str,
        status: str,
        reason: str = "",
        item_id: str = "",
        level: str = "",
        title: str = "",
        evidence_text: str = "",
        actor: dict | None = None,
    ) -> dict:
        st = (status or "open").strip().lower()
        if st not in ISSUE_TRIAGE_STATUSES:
            raise ValueError(f"处置状态仅支持 {' / '.join(ISSUE_TRIAGE_STATUSES)}")
        fp = (fingerprint or "").strip()
        if not fp or len(fp) > 64:
            raise ValueError("无效的问题指纹")
        rs = (reason or "").strip()[:500]
        if st == "exempted" and not rs:
            raise ValueError("标记为「误报 / 风险豁免」时必须填写豁免原因")
        now = _now_iso()
        actor_name = (actor or {}).get("display_name") or (actor or {}).get("username") or "system"
        actor_role = (actor or {}).get("role") or ""
        with self._lock, self._connect() as conn:
            if st == "open" and not rs:
                conn.execute(
                    "DELETE FROM issue_triages WHERE project_id = ? AND fingerprint = ?",
                    (project_id, fp),
                )
                return {
                    "project_id": project_id,
                    "fingerprint": fp,
                    "item_id": item_id,
                    "level": level,
                    "title": title,
                    "evidence_text": evidence_text,
                    "status": "open",
                    "reason": "",
                    "updated_by": actor_name,
                    "updated_role": actor_role,
                    "updated_at": now,
                }
            conn.execute(
                """
                INSERT INTO issue_triages (
                    project_id, fingerprint, item_id, level, title, evidence_text,
                    status, reason, updated_by, updated_role, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, fingerprint) DO UPDATE SET
                    item_id = excluded.item_id,
                    level = excluded.level,
                    title = excluded.title,
                    evidence_text = excluded.evidence_text,
                    status = excluded.status,
                    reason = excluded.reason,
                    updated_by = excluded.updated_by,
                    updated_role = excluded.updated_role,
                    updated_at = excluded.updated_at
                """,
                (
                    project_id, fp, item_id[:40], level[:16], title[:240], evidence_text[:300],
                    st, rs, actor_name[:80], actor_role[:32], now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM issue_triages WHERE project_id = ? AND fingerprint = ?",
                (project_id, fp),
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_retention_policy(self) -> dict[str, int]:
        raw = self.get_setting("storage_retention_policy")
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    days = max(7, min(3650, int(data.get("keep_days", 90))))
                    runs = max(5, min(500, int(data.get("keep_latest", 30))))
                    return {"keep_days": days, "keep_latest": runs}
            except (ValueError, TypeError):
                pass
        return {"keep_days": 90, "keep_latest": 30}

    def set_retention_policy(self, keep_days: int, keep_latest: int) -> dict[str, int]:
        days = int(keep_days)
        runs = int(keep_latest)
        if days < 7 or days > 3650:
            raise ValueError("保留天数必须在 7 到 3650 之间")
        if runs < 5 or runs > 500:
            raise ValueError("最少保留批次数必须在 5 到 500 之间")
        policy = {"keep_days": days, "keep_latest": runs}
        self.set_setting("storage_retention_policy", json.dumps(policy, ensure_ascii=False))
        return policy

    def create_hot_backup(self, dest_path: Path) -> int:
        """使用 SQLite 在线 backup API 生成一致性热备份（不阻塞读写，WAL 安全）。"""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._connect() as src:
            dst = sqlite3.connect(str(dest_path), timeout=30.0)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        try:
            os.chmod(dest_path, 0o600)
        except OSError:
            pass
        return dest_path.stat().st_size

    def delete_project(self, project_id: str, *, managed_csv: Path | None = None) -> dict:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row:
                raise KeyError(f"项目不存在：{project_id}")
            proj = self._row_to_project(row)
            conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
        if managed_csv is not None:
            self.export_projects_csv(managed_csv)
        return proj

    def import_projects_csv(self, csv_text: str, *, mode: str = "upsert",
                            managed_csv: Path | None = None) -> dict:
        if mode not in ("upsert", "replace"):
            raise ValueError("mode 必须是 upsert 或 replace")
        reader = csv.DictReader(io.StringIO((csv_text or "").lstrip("\ufeff")))
        if not reader.fieldnames or "project_id" not in reader.fieldnames:
            raise ValueError("CSV 缺少必需表头列：project_id")
        parsed_rows: list[dict[str, str]] = []
        errors: list[dict] = []
        for idx, raw_row in enumerate(reader, start=2):
            pid = str(raw_row.get("project_id") or "").strip()
            if not pid or pid.startswith("#"):
                continue
            try:
                parsed_rows.append(self.validate_project_payload(raw_row))
            except ValueError as exc:
                errors.append({"line": idx, "project_id": pid, "reason": str(exc)})
        if not parsed_rows and errors:
            raise ValueError(f"导入失败：{errors[0]['reason']}（第 {errors[0]['line']} 行）")
        now = _now_iso()
        created, updated = 0, 0
        with self._lock, self._connect() as conn:
            if mode == "replace":
                conn.execute("DELETE FROM projects")
            for cleaned in parsed_rows:
                ex = conn.execute(
                    "SELECT project_id FROM projects WHERE project_id = ?", (cleaned["project_id"],)
                ).fetchone()
                if ex:
                    conn.execute(
                        """
                        UPDATE projects
                        SET project_name=?, app_name=?, app_code=?, department=?, owner=?, vcs_type=?, git_url=?, branch=?, status=?,
                            tech_stack=?, project_type=?, core_flows=?, scope_out=?, materials_dir=?,
                            weights=?, notes=?, updated_at=?
                        WHERE project_id=?
                        """,
                        (
                            cleaned["project_name"], cleaned["app_name"], cleaned["app_code"],
                            cleaned["department"], cleaned["owner"],
                            cleaned["vcs_type"], cleaned["git_url"], cleaned["branch"], cleaned["status"],
                            cleaned["tech_stack"], cleaned["project_type"], cleaned["core_flows"],
                            cleaned["scope_out"], cleaned["materials_dir"], cleaned["weights"],
                            cleaned["notes"], now, cleaned["project_id"],
                        ),
                    )
                    updated += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO projects (
                            project_id, project_name, app_name, app_code, department, owner, vcs_type, git_url, branch, status,
                            tech_stack, project_type, core_flows, scope_out, materials_dir, weights, notes,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cleaned["project_id"], cleaned["project_name"], cleaned["app_name"], cleaned["app_code"],
                            cleaned["department"],
                            cleaned["owner"], cleaned["vcs_type"], cleaned["git_url"], cleaned["branch"], cleaned["status"],
                            cleaned["tech_stack"], cleaned["project_type"], cleaned["core_flows"],
                            cleaned["scope_out"], cleaned["materials_dir"], cleaned["weights"],
                            cleaned["notes"], now, now,
                        ),
                    )
                    created += 1
        if managed_csv is not None:
            self.export_projects_csv(managed_csv)
        return {"created": created, "updated": updated, "errors": errors}

    def update_project_metrics(self, project_id: str, *, loc_total: int | None,
                               file_count: int | None, languages: dict[str, int] | None,
                               last_commit_at: str | None, last_commit_author: str = "",
                               last_commit_subject: str = "",
                               weekly_churn_lines: int | None = None,
                               weekly_added_lines: int | None = None,
                               weekly_deleted_lines: int | None = None,
                               weekly_commits: int | None = None) -> None:
        now = _now_iso()
        lang_json = json.dumps(languages or {}, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE projects
                SET loc_total = COALESCE(?, loc_total),
                    file_count = COALESCE(?, file_count),
                    languages_json = CASE WHEN ? != '{}' THEN ? ELSE languages_json END,
                    last_commit_at = COALESCE(?, last_commit_at),
                    last_commit_author = CASE WHEN ? != '' THEN ? ELSE last_commit_author END,
                    last_commit_subject = CASE WHEN ? != '' THEN ? ELSE last_commit_subject END,
                    weekly_churn_lines = COALESCE(?, weekly_churn_lines),
                    weekly_added_lines = COALESCE(?, weekly_added_lines),
                    weekly_deleted_lines = COALESCE(?, weekly_deleted_lines),
                    weekly_commits = COALESCE(?, weekly_commits),
                    metrics_updated_at = ?
                WHERE project_id = ?
                """,
                (
                    loc_total, file_count, lang_json, lang_json, last_commit_at,
                    last_commit_author, last_commit_author, last_commit_subject, last_commit_subject,
                    weekly_churn_lines, weekly_added_lines, weekly_deleted_lines, weekly_commits,
                    now, project_id,
                ),
            )

    def update_project_git_check(self, project_id: str, *, ok: bool | None, error: str = "") -> None:
        now = _now_iso()
        val = None if ok is None else (1 if ok else 0)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE projects SET git_check_ok = ?, git_check_error = ?, git_checked_at = ? WHERE project_id = ?",
                (val, (error or "")[:300], now, project_id),
            )

    # ---------- 提示词模板版本管理 ----------

    @staticmethod
    def _sync_prompt_file(prompts_dir: Path | None, key: str, content: str | None) -> None:
        if prompts_dir is None:
            return
        fname = PROMPT_FILENAMES.get(key)
        if not fname:
            return
        target = prompts_dir / fname
        if content is None:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            return
        prompts_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(prompts_dir, 0o755)
        except OSError:
            pass
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        try:
            # Scanner 容器以非 root node 运行，需允许组/其他只读
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, target)

    def get_active_prompt(self, prompt_key: str) -> dict | None:
        if prompt_key not in PROMPT_KEYS:
            raise ValueError(f"不支持的提示词键：{prompt_key}")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM prompt_versions WHERE prompt_key = ? AND is_active = 1 ORDER BY version DESC LIMIT 1",
                (prompt_key,),
            ).fetchone()
            return dict(row) if row else None

    def list_prompt_versions(self, prompt_key: str, limit: int = 20) -> list[dict]:
        if prompt_key not in PROMPT_KEYS:
            raise ValueError(f"不支持的提示词键：{prompt_key}")
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, prompt_key, version, note, updated_by, is_active, created_at, length(content) AS char_count "
                "FROM prompt_versions WHERE prompt_key = ? ORDER BY version DESC LIMIT ?",
                (prompt_key, max(1, min(100, int(limit)))),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_prompt(self, prompt_key: str, content: str, *, updated_by: str,
                    note: str = "", prompts_dir: Path | None = None) -> dict:
        if prompt_key not in PROMPT_KEYS:
            raise ValueError(f"不支持的提示词键：{prompt_key}")
        text = str(content or "")
        if prompt_key == "skill_md" and len(text.strip()) < 200:
            raise ValueError("SKILL.md 核心提示词内容过短（至少 200 字符），请勿误清空")
        now = _now_iso()
        with self._lock, self._connect() as conn:
            max_ver = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM prompt_versions WHERE prompt_key = ?",
                (prompt_key,),
            ).fetchone()[0]
            next_ver = int(max_ver) + 1
            conn.execute("UPDATE prompt_versions SET is_active = 0 WHERE prompt_key = ?", (prompt_key,))
            cur = conn.execute(
                """
                INSERT INTO prompt_versions (prompt_key, version, content, note, updated_by, is_active, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (prompt_key, next_ver, text, (note or "").strip()[:200], updated_by, now),
            )
            row = conn.execute("SELECT * FROM prompt_versions WHERE id = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            saved = dict(row)
        self._sync_prompt_file(prompts_dir, prompt_key, text if text.strip() else None)
        return saved

    def rollback_prompt(self, prompt_key: str, version_id: int, *, updated_by: str,
                        prompts_dir: Path | None = None) -> dict:
        if prompt_key not in PROMPT_KEYS:
            raise ValueError(f"不支持的提示词键：{prompt_key}")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM prompt_versions WHERE id = ? AND prompt_key = ?",
                (version_id, prompt_key),
            ).fetchone()
            if not row:
                raise KeyError("未找到目标提示词历史版本")
            content = row["content"]
            src_ver = row["version"]
        return self.save_prompt(
            prompt_key,
            content,
            updated_by=updated_by,
            note=f"回滚至 v{src_ver}",
            prompts_dir=prompts_dir,
        )

    def reset_prompt(self, prompt_key: str, *, prompts_dir: Path | None = None) -> None:
        """恢复内置默认提示词（取消数据库自定义覆盖并删除热挂载文件）。"""
        if prompt_key not in PROMPT_KEYS:
            raise ValueError(f"不支持的提示词键：{prompt_key}")
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE prompt_versions SET is_active = 0 WHERE prompt_key = ?", (prompt_key,))
        self._sync_prompt_file(prompts_dir, prompt_key, None)

    def sync_all_active_prompts(self, prompts_dir: Path) -> None:
        for key in PROMPT_KEYS:
            active = self.get_active_prompt(key)
            if active and str(active.get("content") or "").strip():
                self._sync_prompt_file(prompts_dir, key, str(active["content"]))
            else:
                self._sync_prompt_file(prompts_dir, key, None)

    # ---------- Git 仓库账号凭据管理（仅超管） ----------

    @staticmethod
    def _public_git_cred(row: sqlite3.Row, include_secret: bool = False) -> dict:
        out = {
            "id": int(row["id"]),
            "label": row["label"] or "",
            "protocol": row["protocol"] or "https",
            "host": row["host"],
            "path_prefix": row["path_prefix"] or "",
            "username": row["username"],
            "has_secret": bool(row["secret"]),
            "secret_masked": mask_secret(row["secret"] or ""),
            "is_active": bool(row["is_active"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_secret:
            out["secret"] = row["secret"] or ""
        return out

    def list_git_credentials(self, include_secret: bool = False) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM git_credentials ORDER BY id ASC").fetchall()
            return [self._public_git_cred(r, include_secret=include_secret) for r in rows]

    def upsert_git_credential(self, data: dict, *, cred_id: int | None = None,
                              runtime_file: Path | None = None,
                              base_file: Path | None = None) -> dict:
        protocol = str(data.get("protocol") or "https").strip().lower()
        if protocol not in ("https", "http", "svn"):
            raise ValueError("协议仅支持 https、http 或 svn")
        host = (
            str(data.get("host") or "").strip().lower()
            .removeprefix("https://").removeprefix("http://").removeprefix("svn://")
            .strip("/")
        )
        if not host or any(ch.isspace() or ch in "@/" for ch in host):
            raise ValueError("Git 域名/地址格式无效，例如 git.shineyue.com 或 10.0.1.10:8080")
        path_prefix = str(data.get("path_prefix") or "").strip()
        if path_prefix and not path_prefix.startswith("/"):
            path_prefix = "/" + path_prefix
        if any(ch.isspace() for ch in path_prefix):
            raise ValueError("路径前缀不能包含空白字符")
        username = str(data.get("username") or "").strip()
        if not username or any(ch in "\r\n" for ch in username):
            raise ValueError("Git 用户名不能为空")
        secret_input = str(data.get("secret") or "")
        if any(ch in "\r\n" for ch in secret_input):
            raise ValueError("Git 密码/Token 不能包含换行符")
        label = str(data.get("label") or "").strip()[:100]
        is_active = 1 if bool(data.get("is_active", True)) else 0
        now = _now_iso()

        with self._lock, self._connect() as conn:
            if cred_id is not None:
                old = conn.execute("SELECT * FROM git_credentials WHERE id = ?", (cred_id,)).fetchone()
                if not old:
                    raise KeyError("未找到该 Git 账号配置")
                final_secret = secret_input if secret_input else old["secret"]
                if not final_secret:
                    raise ValueError("密码/访问令牌不能为空")
                conn.execute(
                    """
                    UPDATE git_credentials
                    SET label=?, protocol=?, host=?, path_prefix=?, username=?, secret=?, is_active=?, updated_at=?
                    WHERE id=?
                    """,
                    (label, protocol, host, path_prefix, username, final_secret, is_active, now, cred_id),
                )
                row = conn.execute("SELECT * FROM git_credentials WHERE id = ?", (cred_id,)).fetchone()
            else:
                if not secret_input:
                    raise ValueError("新增 Git 账号时密码/访问令牌不能为空")
                cur = conn.execute(
                    """
                    INSERT INTO git_credentials (label, protocol, host, path_prefix, username, secret, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (label, protocol, host, path_prefix, username, secret_input, is_active, now, now),
                )
                row = conn.execute("SELECT * FROM git_credentials WHERE id = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            saved = self._public_git_cred(row)
        if runtime_file is not None:
            self.export_git_credentials_file(runtime_file, base_file=base_file)
        return saved

    def delete_git_credential(self, cred_id: int, *, runtime_file: Path | None = None,
                              base_file: Path | None = None) -> dict:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM git_credentials WHERE id = ?", (cred_id,)).fetchone()
            if not row:
                raise KeyError("未找到该 Git 账号配置")
            deleted = self._public_git_cred(row)
            conn.execute("DELETE FROM git_credentials WHERE id = ?", (cred_id,))
        if runtime_file is not None:
            self.export_git_credentials_file(runtime_file, base_file=base_file)
        return deleted

    def export_git_credentials_file(self, runtime_file: Path, base_file: Path | None = None) -> int:
        """将超管维护的 Git 凭据与宿主机只读 git-credentials 合并导出为 0600 凭据文件。"""
        active_creds = [c for c in self.list_git_credentials(include_secret=True) if c["is_active"]]
        lines: list[str] = []
        managed_keys: set[tuple[str, str, str]] = set()
        for c in active_creds:
            u = urllib.parse.quote(str(c["username"]), safe="")
            s = urllib.parse.quote(str(c["secret"]), safe="")
            lines.append(f"{c['protocol']}://{u}:{s}@{c['host']}{c['path_prefix']}")
            managed_keys.add((c["protocol"], c["host"].lower(), c["path_prefix"]))

        # 合并只读挂载的初始凭据中未被 Web 覆盖的条目，确保兼容存量部署
        if base_file and base_file.is_file():
            try:
                for raw in base_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    try:
                        p = urllib.parse.urlparse(line)
                        key = (p.scheme.lower(), (p.hostname or "").lower() + (f":{p.port}" if p.port else ""), p.path or "")
                    except ValueError:
                        key = ("", "", "")
                    if key not in managed_keys:
                        lines.append(line)
            except OSError:
                pass

        if not lines:
            try:
                runtime_file.unlink(missing_ok=True)
            except OSError:
                pass
            return 0
        runtime_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = runtime_file.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, runtime_file)
        return len(lines)

    # ---------- SMTP 配置与邮件投递日志 ----------

    def get_smtp_config(self, include_password: bool = False) -> dict:
        defaults = {
            "enabled": False,
            "host": "",
            "port": 465,
            "security": "ssl",
            "username": "",
            "password": "",
            "from_email": "",
            "from_name": "八性代码质量审查平台",
            "portal_url": "",
            "attachment_format": "docx",
            "max_attach_mb": 15,
            "auto_send_on_batch": True,
            "summary_cc_emails": "",
        }
        stored = self.get_setting("smtp_config")
        if isinstance(stored, dict):
            defaults.update({k: v for k, v in stored.items() if k in defaults})
        out = dict(defaults)
        pwd = str(out.get("password") or "")
        out["password_set"] = bool(pwd)
        out["password_masked"] = mask_secret(pwd)
        if not include_password:
            out.pop("password", None)
        return out

    def save_smtp_config(self, payload: dict) -> dict:
        cur = self.get_smtp_config(include_password=True)
        enabled = bool(payload.get("enabled", cur["enabled"]))
        host = str(payload.get("host", cur["host"]) or "").strip()
        try:
            port = int(payload.get("port", cur["port"]))
        except (TypeError, ValueError) as exc:
            raise ValueError("SMTP 端口必须为整数") from exc
        if port < 1 or port > 65535:
            raise ValueError("SMTP 端口需在 1–65535 之间")
        security = str(payload.get("security", cur["security"]) or "ssl").strip().lower()
        if security not in ("ssl", "starttls", "none"):
            raise ValueError("加密方式仅支持 ssl / starttls / none")
        username = str(payload.get("username", cur["username"]) or "").strip()
        raw_pwd = str(payload.get("password") or "")
        if payload.get("clear_password"):
            password = ""
        elif raw_pwd:
            password = raw_pwd
        else:
            password = str(cur.get("password") or "")
        from_email = str(payload.get("from_email", cur["from_email"]) or "").strip() or (username if EMAIL_RE.match(username) else "")
        if from_email and not EMAIL_RE.match(from_email):
            raise ValueError(f"发件人邮箱格式无效：{from_email}")
        from_name = str(payload.get("from_name", cur["from_name"]) or "八性代码质量审查平台").strip()[:80]
        portal_url = str(payload.get("portal_url", cur["portal_url"]) or "").strip().rstrip("/")
        if portal_url and not portal_url.lower().startswith(("http://", "https://")):
            raise ValueError("平台访问地址需以 http:// 或 https:// 开头")
        att_fmt = str(payload.get("attachment_format", cur["attachment_format"]) or "docx").strip().lower()
        if att_fmt not in ("docx", "md", "both"):
            raise ValueError("附件格式仅支持 docx / md / both")
        try:
            max_mb = int(payload.get("max_attach_mb", cur["max_attach_mb"]))
        except (TypeError, ValueError):
            max_mb = 15
        max_mb = max(1, min(50, max_mb))
        auto_send = bool(payload.get("auto_send_on_batch", cur["auto_send_on_batch"]))
        raw_cc = str(payload.get("summary_cc_emails", cur["summary_cc_emails"]) or "").strip()
        cc_list = [e.strip() for e in re.split(r"[;,，、\s]+", raw_cc) if e.strip()]
        for cc in cc_list:
            if not EMAIL_RE.match(cc):
                raise ValueError(f"管理层汇总抄送邮箱格式无效：{cc}")
        if enabled and not host:
            raise ValueError("启用邮件投递时必须填写 SMTP 服务器地址")
        saved = {
            "enabled": enabled,
            "host": host,
            "port": port,
            "security": security,
            "username": username,
            "password": password,
            "from_email": from_email,
            "from_name": from_name,
            "portal_url": portal_url,
            "attachment_format": att_fmt,
            "max_attach_mb": max_mb,
            "auto_send_on_batch": auto_send,
            "summary_cc_emails": ", ".join(cc_list),
        }
        self.set_setting("smtp_config", saved)
        return self.get_smtp_config(include_password=False)

    def record_email_log(self, *, run_date: str, run_id: str, recipient_email: str,
                         recipient_name: str, recipient_type: str, project_ids: list[str],
                         subject: str, attachment_names: list[str], status: str, error: str = "") -> dict:
        now = _now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO email_logs (
                    run_date, run_id, recipient_email, recipient_name, recipient_type,
                    project_ids_json, subject, attachment_names_json, status, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_date, run_id, recipient_email, recipient_name[:80], recipient_type,
                    json.dumps(project_ids, ensure_ascii=False), subject[:300],
                    json.dumps(attachment_names, ensure_ascii=False), status, (error or "")[:500], now,
                ),
            )
            row = conn.execute("SELECT * FROM email_logs WHERE id = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            return self._row_to_email_log(row)

    @staticmethod
    def _row_to_email_log(row: sqlite3.Row) -> dict:
        try:
            pids = json.loads(row["project_ids_json"] or "[]")
        except ValueError:
            pids = []
        try:
            atts = json.loads(row["attachment_names_json"] or "[]")
        except ValueError:
            atts = []
        return {
            "id": int(row["id"]),
            "run_date": row["run_date"],
            "run_id": row["run_id"],
            "recipient_email": row["recipient_email"],
            "recipient_name": row["recipient_name"],
            "recipient_type": row["recipient_type"],
            "project_ids": pids if isinstance(pids, list) else [],
            "subject": row["subject"],
            "attachment_names": atts if isinstance(atts, list) else [],
            "status": row["status"],
            "error": row["error"],
            "created_at": row["created_at"],
        }

    def list_email_logs(self, limit: int = 150) -> list[dict]:
        lim = max(1, min(500, int(limit or 150)))
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM email_logs ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
            return [self._row_to_email_log(r) for r in rows]

    def get_email_log(self, log_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM email_logs WHERE id = ?", (log_id,)).fetchone()
            return self._row_to_email_log(row) if row else None

    # ---------- 代码检查记录台账（含工作日时限自动计算与跨批次同指纹继承） ----------

    @staticmethod
    def _row_to_ledger(row: sqlite3.Row) -> dict:
        keys = set(row.keys())
        pname = row["project_name"] or row["project_id"]
        git_url = (row["git_url"] or "") if "git_url" in keys else ""
        branch = (row["branch"] or "") if "branch" in keys else ""
        app_name = (row["app_name"] or "") if "app_name" in keys else ""
        if not app_name:
            app_name = derive_app_name(pname, git_url, row["project_id"])
        occ_count = int(row["occurrence_count"] or 0) if "occurrence_count" in keys else 0
        occ_dates = (row["occurrence_dates"] or "") if "occurrence_dates" in keys else ""
        if not occ_dates and row["run_date"]:
            occ_dates = str(row["run_date"])
        evidence_text = (row["evidence_text"] or "") if "evidence_text" in keys else ""
        impact = (row["impact"] or "") if "impact" in keys else ""
        return {
            "id": int(row["id"]),
            "batch_key": row["batch_key"],
            "run_date": row["run_date"],
            "run_id": row["run_id"],
            "project_id": row["project_id"],
            "project_name": pname,
            "app_name": app_name,
            "git_url": git_url,
            "branch": branch,
            "department": row["department"] or "",
            "owner": row["owner"] or "",
            "dimension": row["dimension"] or "",
            "item_id": row["item_id"] or "",
            "item_name": row["item_name"] or "",
            "level": row["level"] or "P3",
            "issue_id": row["issue_id"] or "",
            "title": row["title"] or "",
            "evidence_text": evidence_text,
            "impact": impact,
            "detail": row["detail"] or "",
            "fingerprint": row["fingerprint"],
            "occurrence_count": occ_count,
            "occurrence_dates": occ_dates,
            "need_fix": row["need_fix"] or "是",
            "planned_due_date": row["planned_due_date"] or "",
            "is_fixed": row["is_fixed"] or "否",
            "actual_fix_date": row["actual_fix_date"] or "",
            "remark": row["remark"] or "",
            "updated_by": row["updated_by"] or "",
            "updated_at": row["updated_at"],
            "created_at": row["created_at"],
        }

    def synced_ledger_batches(self) -> set[tuple[str, str]]:
        with self._read_conn() as conn:
            rows1 = conn.execute("SELECT DISTINCT run_date, run_id FROM audit_ledger_synced_batches").fetchall()
            rows2 = conn.execute("SELECT DISTINCT run_date, run_id FROM audit_ledger").fetchall()
            out = {(str(r["run_date"]), str(r["run_id"])) for r in rows1}
            out.update((str(r["run_date"]), str(r["run_id"])) for r in rows2)
            return out

    def synced_ledger_batch_markers(self) -> dict[tuple[str, str], str]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT run_date, run_id, run_marker FROM audit_ledger_synced_batches").fetchall()
            return {(str(r["run_date"]), str(r["run_id"])): str(r["run_marker"] or "") for r in rows}

    @staticmethod
    def _ledger_week_monday(date_str: str) -> dt.date:
        raw = str(date_str or "").strip()[:10]
        try:
            d = dt.date.fromisoformat(raw)
        except ValueError:
            d = dt.date.today()
        return d - dt.timedelta(days=d.weekday())

    @staticmethod
    def _ledger_level_rank(level: str) -> int:
        lv = str(level or "P3").strip().upper()
        return {"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get(lv, 4)

    @staticmethod
    def _ledger_level_group(level: str) -> str:
        lv = str(level or "P3").strip().upper()
        if lv == "P0":
            return "P0"
        if lv == "P1":
            return "P1"
        return "P2_P3"

    @staticmethod
    def _is_rel_week_eligible(level_group: str, rel_week: int) -> bool:
        w = max(1, int(rel_week))
        if level_group == "P0":
            return True
        if level_group == "P1":
            return w % 2 == 1
        return (w - 1) % 3 == 0

    @staticmethod
    def _merge_occurrence_dates(existing_dates: str, new_date: str) -> str:
        parts = [s.strip() for s in re.split(r"[、,，\s]+", str(existing_dates or "")) if s.strip()]
        nd = str(new_date or "").strip()[:10]
        if nd:
            parts.append(nd)
        return "、".join(sorted(set(parts)))

    def sync_ledger_entries(
        self,
        run_date: str,
        run_id: str,
        entries: list[dict],
        *,
        mark_synced: bool = True,
        run_marker: str = "",
        prune_stale: bool = False,
    ) -> dict:
        """将单个扫描批次的问题按批次忠实同步入台账，自动继承历史同指纹人工填报，并跳过已删记录。"""
        now = _now_iso()
        batch_key = f"{run_date} / {run_id}"
        inserted, inherited, updated, skipped_deleted, pruned = 0, 0, 0, 0, 0

        # 同批次内同一 (project_id, fingerprint) 若因模型判定波动出现多条（含不同等级），先按更高风险等级去重，避免撞上 UNIQUE(run_date, run_id, project_id, fingerprint)
        dedup_entries: dict[tuple[str, str], dict] = {}
        for item in entries:
            pid = str(item.get("project_id") or "").strip()
            fp = str(item.get("fingerprint") or "").strip()
            if not pid or not fp:
                continue
            key = (pid, fp)
            prev_item = dedup_entries.get(key)
            if prev_item is None:
                dedup_entries[key] = item
            else:
                new_rank = self._ledger_level_rank(str(item.get("level") or "P3"))
                old_rank = self._ledger_level_rank(str(prev_item.get("level") or "P3"))
                if new_rank < old_rank:
                    dedup_entries[key] = item

        with self._lock, self._connect() as conn:
            valid_keys: set[tuple[str, str]] = set()
            for item in dedup_entries.values():
                pid = str(item.get("project_id") or "").strip()
                fp = str(item.get("fingerprint") or "").strip()
                valid_keys.add((pid, fp))
                existing = conn.execute(
                    """
                    SELECT id, planned_due_manual, updated_by, deleted_at
                    FROM audit_ledger
                    WHERE run_date = ? AND run_id = ? AND project_id = ? AND fingerprint = ?
                    """,
                    (run_date, run_id, pid, fp),
                ).fetchone()
                pname = str(item.get("project_name") or pid)[:200]
                git_url = str(item.get("git_url") or "")[:500]
                branch = str(item.get("branch") or "")[:120]
                app_name = str(item.get("app_name") or derive_app_name(pname, git_url, pid))[:160]
                dept = str(item.get("department") or "")[:120]
                owner = str(item.get("owner") or "")[:120]
                dim = str(item.get("dimension") or "")[:60]
                item_id = str(item.get("item_id") or "")[:32]
                item_name = str(item.get("item_name") or "")[:120]
                level = str(item.get("level") or "P3").upper()[:8]
                issue_id = str(item.get("issue_id") or "")[:32]
                title = str(item.get("title") or "")[:300]
                evidence_text = str(item.get("evidence_text") or "")[:1500]
                impact = str(item.get("impact") or "")[:1000]
                detail = str(item.get("detail") or title)[:2000]
                default_due = calc_planned_due_date(run_date, level)

                if existing is not None:
                    if existing["deleted_at"]:
                        skipped_deleted += 1
                        continue
                    # 仅刷新非人工元数据；若计划完成时间未被人工修改，确保与当前批次日期对齐
                    is_manual_due = bool(existing["planned_due_manual"]) or bool(str(existing["updated_by"] or "").strip())
                    conn.execute(
                        """
                        UPDATE audit_ledger
                        SET project_name = ?,
                            app_name = CASE WHEN ? != '' THEN ? ELSE app_name END,
                            git_url = CASE WHEN ? != '' THEN ? ELSE git_url END,
                            branch = CASE WHEN ? != '' THEN ? ELSE branch END,
                            department = ?, owner = ?,
                            dimension = CASE WHEN ? != '' THEN ? ELSE dimension END,
                            item_id = CASE WHEN ? != '' THEN ? ELSE item_id END,
                            item_name = CASE WHEN ? != '' THEN ? ELSE item_name END,
                            level = ?,
                            title = CASE WHEN ? != '' THEN ? ELSE title END,
                            evidence_text = CASE WHEN ? != '' THEN ? ELSE evidence_text END,
                            impact = CASE WHEN ? != '' THEN ? ELSE impact END,
                            detail = CASE WHEN ? != '' THEN ? ELSE detail END,
                            planned_due_date = CASE WHEN ? = 0 THEN ? ELSE planned_due_date END
                        WHERE id = ?
                        """,
                        (
                            pname, app_name, app_name, git_url, git_url, branch, branch,
                            dept, owner, dim, dim, item_id, item_id, item_name, item_name,
                            level, title, title, evidence_text, evidence_text, impact, impact, detail, detail,
                            1 if is_manual_due else 0, default_due,
                            int(existing["id"]),
                        ),
                    )
                    updated += 1
                    continue

                # 新条目：先查找同一项目同一指纹的历史台账记录以继承人工填报
                # 计划完成时间默认按当前批次日期计算，仅当历史批次被人工修改过时才继承人工设定的计划时间
                prev = conn.execute(
                    """
                    SELECT need_fix, planned_due_date, planned_due_manual, is_fixed, actual_fix_date, remark
                    FROM audit_ledger
                    WHERE deleted_at IS NULL AND project_id = ? AND fingerprint = ?
                    ORDER BY run_date DESC, id DESC
                    LIMIT 1
                    """,
                    (pid, fp),
                ).fetchone()

                planned_manual = 0
                if prev is not None:
                    need_fix = str(prev["need_fix"] or "是")
                    if bool(prev["planned_due_manual"]) and str(prev["planned_due_date"] or "").strip():
                        planned_due = str(prev["planned_due_date"])
                        planned_manual = 1
                    else:
                        planned_due = default_due
                    is_fixed = str(prev["is_fixed"] or "否")
                    actual_fix = str(prev["actual_fix_date"] or "")
                    remark = str(prev["remark"] or "")
                    inherited += 1
                else:
                    # 若尚无历史台账，参考 issue_triages 已有误报/修复标记
                    tr = conn.execute(
                        "SELECT status, reason, updated_at FROM issue_triages WHERE project_id = ? AND fingerprint = ?",
                        (pid, fp),
                    ).fetchone()
                    need_fix = "是"
                    planned_due = default_due
                    is_fixed = "否"
                    actual_fix = ""
                    remark = ""
                    if tr is not None:
                        st_v = str(tr["status"] or "open")
                        if st_v == "exempted":
                            need_fix = "否"
                            remark = str(tr["reason"] or "")[:500]
                        elif st_v == "fixed":
                            is_fixed = "是"
                            actual_fix = str(tr["updated_at"] or "")[:10]
                            remark = str(tr["reason"] or "")[:500]
                        elif tr["reason"]:
                            remark = str(tr["reason"] or "")[:500]

                conn.execute(
                    """
                    INSERT INTO audit_ledger (
                        batch_key, run_date, run_id, project_id, project_name, app_name, git_url, branch,
                        department, owner,
                        dimension, item_id, item_name, level, issue_id, title, evidence_text, impact, detail, fingerprint,
                        occurrence_count, occurrence_dates, deleted_at,
                        need_fix, planned_due_date, planned_due_manual, is_fixed, actual_fix_date, remark,
                        updated_by, updated_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, ?, ?, ?, '', ?, ?)
                    """,
                    (
                        batch_key, run_date, run_id, pid, pname, app_name, git_url, branch,
                        dept, owner,
                        dim, item_id, item_name, level, issue_id, title, evidence_text, impact, detail, fp,
                        run_date,
                        need_fix, planned_due, planned_manual, is_fixed, actual_fix, remark,
                        now, now,
                    ),
                )
                inserted += 1

            if prune_stale:
                # 强制重同步时清理该批次中已失效且未被人工修改过的历史脏记录（如旧解析 Bug 产生的 IP/错位/空明细记录）
                existing_batch_rows = conn.execute(
                    """
                    SELECT id, project_id, fingerprint, updated_by, deleted_at
                    FROM audit_ledger
                    WHERE run_date = ? AND run_id = ? AND deleted_at IS NULL
                    """,
                    (run_date, run_id),
                ).fetchall()
                stale_ids = [
                    int(r["id"])
                    for r in existing_batch_rows
                    if (str(r["project_id"]), str(r["fingerprint"])) not in valid_keys
                    and not str(r["updated_by"] or "").strip()
                ]
                if stale_ids:
                    ph = ",".join("?" for _ in stale_ids)
                    conn.execute(f"DELETE FROM audit_ledger WHERE id IN ({ph})", stale_ids)
                    pruned = len(stale_ids)

            if mark_synced:
                conn.execute(
                    "INSERT OR REPLACE INTO audit_ledger_synced_batches (run_date, run_id, synced_at, run_marker) VALUES (?, ?, ?, ?)",
                    (run_date, run_id, now, str(run_marker or "")),
                )
            if inserted or pruned:
                try:
                    conn.execute("PRAGMA optimize")
                except sqlite3.OperationalError:
                    pass
        self._invalidate_ledger_cache()
        return {
            "inserted": inserted,
            "inherited": inherited,
            "updated": updated,
            "pruned": pruned,
            "skipped_cadence": 0,
            "skipped_deleted": skipped_deleted,
        }

    def delete_ledger_entries(self, entry_ids: list[int], *, deleted_by: str = "") -> dict:
        """软删除指定台账记录（写入 deleted_at 墓碑标记，后续同步不再拉回）。"""
        clean_ids = sorted({int(x) for x in entry_ids if str(x).strip().isdigit() or isinstance(x, int)})
        if not clean_ids:
            return {"deleted": 0, "ids": []}
        now = _now_iso()
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                f"SELECT id FROM audit_ledger WHERE deleted_at IS NULL AND id IN ({placeholders})",
                clean_ids,
            ).fetchall()
            target_ids = [int(r["id"]) for r in existing]
            if not target_ids:
                return {"deleted": 0, "ids": []}
            t_ph = ",".join("?" for _ in target_ids)
            conn.execute(
                f"UPDATE audit_ledger SET deleted_at = ?, updated_by = ?, updated_at = ? WHERE id IN ({t_ph})",
                [now, str(deleted_by or "")[:80], now, *target_ids],
            )
        self._invalidate_ledger_cache()
        return {"deleted": len(target_ids), "ids": target_ids}

    @staticmethod
    def _build_ledger_where(
        *,
        allowed_pids: set[str] | None = None,
        batch: str = "",
        level: str = "",
        project: str = "",
        dimension: str = "",
        item: str = "",
        q: str = "",
        planned_from: str = "",
        planned_to: str = "",
        overdue: bool = False,
        is_fixed: str = "",
        need_fix: str = "",
        actual_from: str = "",
        actual_to: str = "",
    ) -> tuple[str, list[object]] | None:
        clauses: list[str] = ["deleted_at IS NULL"]
        params: list[object] = []
        if allowed_pids is not None:
            if not allowed_pids:
                return None
            placeholders = ",".join("?" for _ in allowed_pids)
            clauses.append(f"project_id IN ({placeholders})")
            params.extend(sorted(allowed_pids))
        if batch:
            b_clean = batch.strip()
            # 优先命中 batch_key 索引，同时兼容 run_id 或 run_date/run_id
            if " / " in b_clean:
                clauses.append("batch_key = ?")
                params.append(b_clean)
            else:
                clauses.append("(batch_key = ? OR run_id = ? OR (run_date || '/' || run_id) = ?)")
                params.extend([b_clean, b_clean, b_clean])
        lv = (level or "").strip().upper()
        if lv in ("P2_P3", "P2/P3", "P2-P3"):
            clauses.append("level IN ('P2', 'P3')")
        elif lv in ("P0", "P1", "P2", "P3"):
            clauses.append("level = ?")
            params.append(lv)
        if project:
            like_p = f"%{project.strip()}%"
            clauses.append("(project_id = ? OR project_name LIKE ? OR app_name LIKE ? OR project_id LIKE ?)")
            params.extend([project.strip(), like_p, like_p, like_p])
        if dimension:
            clauses.append("dimension = ?")
            params.append(dimension.strip())
        if item:
            like_it = f"%{item.strip()}%"
            clauses.append("(item_id = ? OR item_id LIKE ? OR item_name LIKE ?)")
            params.extend([item.strip(), like_it, like_it])
        if q:
            like_q = f"%{q.strip()}%"
            clauses.append(
                "(CAST(id AS TEXT) LIKE ? OR project_id LIKE ? OR title LIKE ? OR evidence_text LIKE ? OR impact LIKE ? "
                "OR detail LIKE ? OR remark LIKE ? OR owner LIKE ? OR app_name LIKE ? OR git_url LIKE ? OR branch LIKE ?)"
            )
            params.extend([like_q] * 11)
        if planned_from:
            clauses.append("planned_due_date != '' AND planned_due_date >= ?")
            params.append(planned_from.strip()[:10])
        if planned_to:
            clauses.append("planned_due_date != '' AND planned_due_date <= ?")
            params.append(planned_to.strip()[:10])
        if overdue:
            today_str = dt.date.today().isoformat()
            clauses.append("need_fix = '是' AND is_fixed != '是' AND planned_due_date != '' AND planned_due_date < ?")
            params.append(today_str)
        if is_fixed in ("是", "否"):
            clauses.append("is_fixed = ?")
            params.append(is_fixed)
        if need_fix in ("是", "否"):
            clauses.append("need_fix = ?")
            params.append(need_fix)
        if actual_from:
            clauses.append("actual_fix_date != '' AND actual_fix_date >= ?")
            params.append(actual_from.strip()[:10])
        if actual_to:
            clauses.append("actual_fix_date != '' AND actual_fix_date <= ?")
            params.append(actual_to.strip()[:10])
        return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params

    def list_ledger_entries(
        self,
        *,
        allowed_pids: set[str] | None = None,
        batch: str = "",
        level: str = "",
        project: str = "",
        dimension: str = "",
        item: str = "",
        q: str = "",
        planned_from: str = "",
        planned_to: str = "",
        overdue: bool = False,
        is_fixed: str = "",
        need_fix: str = "",
        actual_from: str = "",
        actual_to: str = "",
    ) -> list[dict]:
        built = self._build_ledger_where(
            allowed_pids=allowed_pids, batch=batch, level=level, project=project,
            dimension=dimension, item=item, q=q, planned_from=planned_from,
            planned_to=planned_to, overdue=overdue, is_fixed=is_fixed,
            need_fix=need_fix, actual_from=actual_from, actual_to=actual_to,
        )
        if built is None:
            return []
        where_sql, params = built
        sql = (
            f"SELECT * FROM audit_ledger {where_sql} "
            "ORDER BY run_date DESC, run_id DESC, "
            "CASE level WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 ELSE 3 END ASC, "
            "project_name ASC, item_id ASC, id ASC"
        )
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_ledger(r) for r in rows]

    def query_ledger_page(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        today_str: str | None = None,
        allowed_pids: set[str] | None = None,
        batch: str = "",
        level: str = "",
        project: str = "",
        dimension: str = "",
        item: str = "",
        q: str = "",
        planned_from: str = "",
        planned_to: str = "",
        overdue: bool = False,
        is_fixed: str = "",
        need_fix: str = "",
        actual_from: str = "",
        actual_to: str = "",
    ) -> dict:
        """服务端分页查询台账 + 单条 SQL 聚合顶部统计卡片，大幅降低大表查询与传输耗时。"""
        today = today_str or dt.date.today().isoformat()
        empty_summary = {"total": 0, "p0": 0, "p1": 0, "p2_p3": 0, "fixed": 0, "unfixed": 0, "overdue": 0}
        built = self._build_ledger_where(
            allowed_pids=allowed_pids, batch=batch, level=level, project=project,
            dimension=dimension, item=item, q=q, planned_from=planned_from,
            planned_to=planned_to, overdue=overdue, is_fixed=is_fixed,
            need_fix=need_fix, actual_from=actual_from, actual_to=actual_to,
        )
        if built is None:
            return {"items": [], "summary": empty_summary, "page": 1, "page_size": page_size, "total": 0, "total_pages": 1}
        where_sql, params = built
        agg_sql = (
            "SELECT "
            "COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN level = 'P0' THEN 1 ELSE 0 END), 0) AS p0, "
            "COALESCE(SUM(CASE WHEN level = 'P1' THEN 1 ELSE 0 END), 0) AS p1, "
            "COALESCE(SUM(CASE WHEN level IN ('P2', 'P3') THEN 1 ELSE 0 END), 0) AS p2_p3, "
            "COALESCE(SUM(CASE WHEN is_fixed = '是' THEN 1 ELSE 0 END), 0) AS fixed, "
            "COALESCE(SUM(CASE WHEN need_fix = '是' AND is_fixed != '是' THEN 1 ELSE 0 END), 0) AS unfixed, "
            "COALESCE(SUM(CASE WHEN need_fix = '是' AND is_fixed != '是' AND planned_due_date != '' AND planned_due_date < ? THEN 1 ELSE 0 END), 0) AS overdue "
            f"FROM audit_ledger {where_sql}"
        )
        order_sql = (
            "ORDER BY run_date DESC, run_id DESC, "
            "CASE level WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 ELSE 3 END ASC, "
            "project_name ASC, item_id ASC, id ASC"
        )
        with self._read_conn() as conn:
            agg = conn.execute(agg_sql, [today, *params]).fetchone()
            total = int(agg["total"] or 0) if agg else 0
            summary = {
                "total": total,
                "p0": int(agg["p0"] or 0) if agg else 0,
                "p1": int(agg["p1"] or 0) if agg else 0,
                "p2_p3": int(agg["p2_p3"] or 0) if agg else 0,
                "fixed": int(agg["fixed"] or 0) if agg else 0,
                "unfixed": int(agg["unfixed"] or 0) if agg else 0,
                "overdue": int(agg["overdue"] or 0) if agg else 0,
            }
            if page_size <= 0:
                rows = conn.execute(f"SELECT * FROM audit_ledger {where_sql} {order_sql}", params).fetchall()
                return {
                    "items": [self._row_to_ledger(r) for r in rows],
                    "summary": summary,
                    "page": 1,
                    "page_size": total,
                    "total": total,
                    "total_pages": 1,
                }
            eff_size = max(1, min(500, int(page_size)))
            total_pages = max(1, (total + eff_size - 1) // eff_size)
            eff_page = max(1, min(int(page), total_pages))
            offset = (eff_page - 1) * eff_size
            rows = conn.execute(
                f"SELECT * FROM audit_ledger {where_sql} {order_sql} LIMIT ? OFFSET ?",
                [*params, eff_size, offset],
            ).fetchall()
            return {
                "items": [self._row_to_ledger(r) for r in rows],
                "summary": summary,
                "page": eff_page,
                "page_size": eff_size,
                "total": total,
                "total_pages": total_pages,
            }

    def ledger_filter_options(self, allowed_pids: set[str] | None = None) -> dict:
        cache_key = None if allowed_pids is None else tuple(sorted(allowed_pids))
        now_ts = time.monotonic()
        with self._cache_lock:
            cached = self._filter_options_cache.get(cache_key)
        if cached is not None and (now_ts - cached[0]) < 30.0:
            return cached[1]
        clauses = ["deleted_at IS NULL"]
        params: list[object] = []
        if allowed_pids is not None:
            if not allowed_pids:
                return {"batches": [], "projects": [], "dimensions": [], "items": []}
            placeholders = ",".join("?" for _ in allowed_pids)
            clauses.append(f"project_id IN ({placeholders})")
            params.extend(sorted(allowed_pids))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._read_conn() as conn:
            batches = [
                r["batch_key"]
                for r in conn.execute(
                    f"SELECT DISTINCT batch_key, run_date, run_id FROM audit_ledger {where_sql} ORDER BY run_date DESC, run_id DESC",
                    params,
                ).fetchall()
            ]
            projects = [
                {"project_id": r["project_id"], "project_name": r["project_name"] or r["project_id"]}
                for r in conn.execute(
                    f"SELECT DISTINCT project_id, project_name FROM audit_ledger {where_sql} ORDER BY project_name ASC",
                    params,
                ).fetchall()
            ]
            dims = [
                r["dimension"]
                for r in conn.execute(
                    f"SELECT DISTINCT dimension FROM audit_ledger {where_sql} ORDER BY dimension ASC",
                    params,
                ).fetchall()
                if r["dimension"]
            ]
            items = [
                {"item_id": r["item_id"], "item_name": r["item_name"] or ""}
                for r in conn.execute(
                    f"SELECT DISTINCT item_id, item_name FROM audit_ledger {where_sql} ORDER BY item_id ASC",
                    params,
                ).fetchall()
                if r["item_id"]
            ]
        res = {"batches": batches, "projects": projects, "dimensions": dims, "items": items}
        with self._cache_lock:
            if len(self._filter_options_cache) >= 128:
                self._filter_options_cache.clear()
            self._filter_options_cache[cache_key] = (now_ts, res)
        return res

    def get_ledger_entry(self, entry_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM audit_ledger WHERE id = ? AND deleted_at IS NULL", (int(entry_id),)).fetchone()
            return self._row_to_ledger(row) if row else None

    def update_ledger_entry(
        self,
        entry_id: int,
        *,
        need_fix: str | None = None,
        planned_due_date: str | None = None,
        is_fixed: str | None = None,
        actual_fix_date: str | None = None,
        remark: str | None = None,
        updated_by: str = "",
    ) -> dict | None:
        date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        sets: list[str] = []
        params: list[object] = []
        if need_fix is not None:
            nv = str(need_fix).strip()
            if nv not in ("是", "否"):
                raise ValueError("是否需整改只能填写「是」或「否」")
            sets.append("need_fix = ?")
            params.append(nv)
        if planned_due_date is not None:
            pv = normalize_ledger_date(planned_due_date)
            if str(planned_due_date).strip() and not pv:
                raise ValueError("整改计划完成时间格式必须为 YYYY-MM-DD")
            sets.append("planned_due_date = ?")
            params.append(pv)
            sets.append("planned_due_manual = 1")
        if is_fixed is not None:
            fv = str(is_fixed).strip()
            if fv not in ("是", "否"):
                raise ValueError("是否整改完成只能填写「是」或「否」")
            sets.append("is_fixed = ?")
            params.append(fv)
        if actual_fix_date is not None:
            av = normalize_ledger_date(actual_fix_date)
            if str(actual_fix_date).strip() and not av:
                raise ValueError("整改实际完成时间格式必须为 YYYY-MM-DD")
            sets.append("actual_fix_date = ?")
            params.append(av)
        if remark is not None:
            sets.append("remark = ?")
            params.append(str(remark).strip()[:500])
        if not sets:
            return self.get_ledger_entry(entry_id)
        now = _now_iso()
        sets.extend(["updated_by = ?", "updated_at = ?"])
        params.extend([str(updated_by or "")[:80], now, int(entry_id)])
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE audit_ledger SET {', '.join(sets)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM audit_ledger WHERE id = ?", (int(entry_id),)).fetchone()
            return self._row_to_ledger(row) if row else None

    def bulk_import_ledger_batch(
        self,
        headers: list[str],
        rows: list[list[str]],
        *,
        target_batch: str = "",
        allowed_pids: set[str] | None = None,
        updated_by: str = "",
    ) -> dict:
        """按批次导入 Excel/CSV 批量更新台账（支持匹配项目名/应用/检查项/问题明细，兼容 Excel 日期序列号）。"""
        norm_h = [str(h or "").strip() for h in headers]

        def col_idx(*candidates: str) -> int | None:
            for cand in candidates:
                for i, h in enumerate(norm_h):
                    if h == cand:
                        return i
            for cand in candidates:
                for i, h in enumerate(norm_h):
                    if cand in h:
                        return i
            return None

        c_id = col_idx("记录ID", "台账ID")
        if c_id is None:
            # 仅对英文 id / ledger_id 做大小写不敏感精确匹配，避免子串误命中 项目id / project_id / item_id / issue_id / run_id
            for i, h in enumerate(norm_h):
                if h.lower() in ("id", "ledger_id"):
                    c_id = i
                    break
        c_batch = col_idx("检查批次号", "批次号", "批次")
        c_proj = col_idx("项目名称", "项目")
        c_pid = col_idx("项目ID", "项目id", "project_id")
        c_app = col_idx("应用", "应用名")
        c_item = col_idx("检查项")
        c_level = col_idx("问题等级", "等级")
        c_title = col_idx("问题标题", "标题")
        c_detail = col_idx("问题明细", "明细")
        c_need_fix = col_idx("是否需整改")
        c_planned = col_idx("整改计划完成时间", "计划完成时间")
        c_is_fixed = col_idx("是否整改完成", "整改完成")
        c_actual = col_idx("整改实际完成时间", "实际完成时间")
        c_remark = col_idx("备注")

        if not any(x is not None for x in (c_need_fix, c_planned, c_is_fixed, c_actual, c_remark)):
            raise ValueError("导入文件未包含任何可修改列（是否需整改 / 整改计划完成时间 / 是否整改完成 / 整改实际完成时间 / 备注）")
        if c_id is None and (c_pid is None and c_proj is None and c_app is None):
            raise ValueError("导入文件缺少「台账ID」「项目ID」「项目名称」或「应用」列，无法定位台账记录")

        batch_filter = str(target_batch or "").strip()
        existing_rows = self.list_ledger_entries(batch=batch_filter) if batch_filter else self.list_ledger_entries()
        if not existing_rows:
            raise ValueError(f"批次「{batch_filter or '全部'}」暂无可匹配的台账记录")

        def _norm_txt(s: str) -> str:
            return re.sub(r"\s+", " ", str(s or "").strip()).lower()

        def _norm_batch(s: str) -> str:
            return re.sub(r"\s+", "", str(s or "").strip()).lower()

        def _extract_item_code(s: str) -> str:
            m = re.match(r"^\s*([1-8]\.\d{1,2})\b", str(s or ""))
            return m.group(1) if m else _norm_txt(s)

        by_id: dict[int, dict] = {int(r["id"]): r for r in existing_rows}
        by_exact: dict[tuple[str, str, str, str], list[dict]] = {}
        by_prefix: dict[tuple[str, str, str, str], list[dict]] = {}
        by_item_lv: dict[tuple[str, str, str, str], list[dict]] = {}
        for r in existing_rows:
            bk = _norm_batch(r["batch_key"])
            icode = _extract_item_code(r["item_id"])
            lv = str(r["level"] or "").upper()
            det_n = _norm_txt(r["detail"])
            tit_n = _norm_txt(r["title"])
            p_keys = {_norm_txt(r["project_name"]), _norm_txt(r["project_id"]), _norm_txt(r["app_name"])}
            p_keys.discard("")
            for pk in p_keys:
                by_exact.setdefault((bk, pk, icode, det_n), []).append(r)
                if tit_n:
                    by_exact.setdefault((bk, pk, icode, tit_n), []).append(r)
                if det_n:
                    by_prefix.setdefault((bk, pk, icode, det_n[:36]), []).append(r)
                if tit_n:
                    by_prefix.setdefault((bk, pk, icode, tit_n[:36]), []).append(r)
                by_item_lv.setdefault((bk, pk, icode, lv), []).append(r)

        def cell(row: list[str], idx: int | None) -> str:
            if idx is None or idx >= len(row):
                return ""
            return str(row[idx] or "").strip()

        def norm_yn(raw: str) -> str | None:
            s = raw.strip().lower()
            if not s:
                return None
            if s in ("是", "yes", "y", "true", "1", "已完成", "需整改"):
                return "是"
            if s in ("否", "no", "n", "false", "0", "未完成", "不需整改", "无需整改"):
                return "否"
            raise ValueError(f"无效的是/否值：{raw!r}（请填写「是」或「否」）")

        updated_cnt, unchanged_cnt, skipped_cnt = 0, 0, 0
        errors: list[dict] = []
        now = _now_iso()

        with self._lock, self._connect() as conn:
            for row_num, row in enumerate(rows, 2):
                if not any(str(v or "").strip() for v in row):
                    continue
                row_batch = cell(row, c_batch)
                if batch_filter and row_batch:
                    rb_norm = row_batch.replace(" ", "")
                    bf_norm = batch_filter.replace(" ", "")
                    if rb_norm != bf_norm and rb_norm not in bf_norm and bf_norm not in rb_norm:
                        skipped_cnt += 1
                        continue
                eff_batch = _norm_batch(batch_filter or row_batch)

                matched: dict | None = None
                explicit_id_provided = False
                if c_id is not None:
                    raw_id = cell(row, c_id)
                    if raw_id:
                        explicit_id_provided = True
                        if re.fullmatch(r"\d+(?:\.0+)?", raw_id):
                            parsed_id = int(raw_id.split(".", 1)[0])
                            matched = by_id.get(parsed_id)
                            if matched is None:
                                skipped_cnt += 1
                                if len(errors) < 30:
                                    errors.append({"row": row_num, "reason": f"未在目标批次中找到台账ID：{parsed_id}"})
                                continue
                        else:
                            skipped_cnt += 1
                            if len(errors) < 30:
                                errors.append({"row": row_num, "reason": f"台账ID格式无效：{raw_id!r}"})
                            continue

                if matched is None and not explicit_id_provided:
                    p_cands = [_norm_txt(cell(row, c_pid)), _norm_txt(cell(row, c_proj)), _norm_txt(cell(row, c_app))]
                    p_cands = [x for x in p_cands if x]
                    icode = _extract_item_code(cell(row, c_item))
                    det_n = _norm_txt(cell(row, c_detail) or cell(row, c_title))
                    lv = cell(row, c_level).upper()
                    for pk in p_cands:
                        hits = by_exact.get((eff_batch, pk, icode, det_n))
                        if not hits and det_n:
                            hits = by_prefix.get((eff_batch, pk, icode, det_n[:36]))
                        if not hits and lv:
                            cand_hits = by_item_lv.get((eff_batch, pk, icode, lv))
                            if cand_hits and len(cand_hits) == 1:
                                hits = cand_hits
                        if hits:
                            matched = hits[0]
                            break

                if matched is None:
                    skipped_cnt += 1
                    if len(errors) < 30:
                        errors.append({"row": row_num, "reason": f"未在目标批次中匹配到记录（{cell(row, c_proj) or cell(row, c_app)} · {cell(row, c_item)}）"})
                    continue

                if allowed_pids is not None and matched["project_id"] not in allowed_pids:
                    skipped_cnt += 1
                    if len(errors) < 30:
                        errors.append({"row": row_num, "reason": f"无权修改项目「{matched['project_name']}」的台账记录"})
                    continue

                try:
                    next_need = norm_yn(cell(row, c_need_fix)) if c_need_fix is not None else None
                    next_fixed = norm_yn(cell(row, c_is_fixed)) if c_is_fixed is not None else None
                    raw_planned = cell(row, c_planned) if c_planned is not None else None
                    raw_actual = cell(row, c_actual) if c_actual is not None else None
                    next_planned = None
                    if raw_planned:
                        next_planned = normalize_ledger_date(raw_planned)
                        if not next_planned:
                            raise ValueError(f"整改计划完成时间格式无效：{raw_planned!r}")
                    next_actual = None
                    if raw_actual is not None:
                        next_actual = normalize_ledger_date(raw_actual)
                        if raw_actual and not next_actual:
                            raise ValueError(f"整改实际完成时间格式无效：{raw_actual!r}")
                    next_remark = cell(row, c_remark)[:500] if c_remark is not None else None
                except ValueError as exc:
                    skipped_cnt += 1
                    if len(errors) < 30:
                        errors.append({"row": row_num, "reason": str(exc)})
                    continue

                sets: list[str] = []
                params: list[object] = []
                if next_need is not None and next_need != matched["need_fix"]:
                    sets.append("need_fix = ?")
                    params.append(next_need)
                    matched["need_fix"] = next_need
                if next_planned is not None and next_planned != matched["planned_due_date"]:
                    sets.append("planned_due_date = ?")
                    params.append(next_planned)
                    sets.append("planned_due_manual = 1")
                    matched["planned_due_date"] = next_planned
                if next_fixed is not None and next_fixed != matched["is_fixed"]:
                    sets.append("is_fixed = ?")
                    params.append(next_fixed)
                    matched["is_fixed"] = next_fixed
                if next_actual is not None and next_actual != matched["actual_fix_date"]:
                    sets.append("actual_fix_date = ?")
                    params.append(next_actual)
                    matched["actual_fix_date"] = next_actual
                if next_remark is not None and next_remark != matched["remark"]:
                    sets.append("remark = ?")
                    params.append(next_remark)
                    matched["remark"] = next_remark

                if not sets:
                    unchanged_cnt += 1
                    continue

                sets.extend(["updated_by = ?", "updated_at = ?"])
                params.extend([str(updated_by or "")[:80], now, int(matched["id"])])
                conn.execute(f"UPDATE audit_ledger SET {', '.join(sets)} WHERE id = ?", params)
                updated_cnt += 1

        return {
            "total_rows": len(rows),
            "updated": updated_cnt,
            "unchanged": unchanged_cnt,
            "skipped": skipped_cnt,
            "errors": errors,
        }


def normalize_ledger_date(raw: object) -> str:
    """将 YYYY-MM-DD、YYYY/M/D、YYYY.M.D 或 Excel 日期序列号（如 46365）规范化为 YYYY-MM-DD；空返回 ''，非法返回 ''。"""
    s = str(raw if raw is not None else "").strip()
    if not s or s in ("—", "-", "无"):
        return ""
    # 处理带时间戳的 ISO 字符串（如 2026-12-09 00:00:00 或 2026-12-09T00:00:00）
    s = s.split("T", 1)[0].split(" ", 1)[0].strip()
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return ""
    # Excel 日期序列号（1899-12-30 起算，常见区间 36526=2000-01-01 ~ 73050=2100-01-01）
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        try:
            serial = int(float(s))
            if 36526 <= serial <= 73050:
                return (dt.date(1899, 12, 30) + dt.timedelta(days=serial)).isoformat()
        except ValueError:
            pass
    return ""


_NOTES_APP_RE = re.compile(r"应用[:：]\s*(.+?)(?=\s+应用标识[:：]|\s*[|;；]|$)")
_NOTES_CODE_RE = re.compile(r"应用标识[:：]\s*([^\s|;；]+)")
_NOTES_SRC_PROJ_RE = re.compile(r"来源项目[:：]\s*([^|;；]+)")


def parse_app_meta_from_notes(notes: str) -> tuple[str, str, str]:
    """从历史备注中提取 (应用名称, 应用标识, 来源项目)。"""
    raw = str(notes or "").strip()
    if not raw:
        return "", "", ""
    m_app = _NOTES_APP_RE.search(raw)
    m_code = _NOTES_CODE_RE.search(raw)
    m_proj = _NOTES_SRC_PROJ_RE.search(raw)
    return (
        m_app.group(1).strip() if m_app else "",
        m_code.group(1).strip() if m_code else "",
        m_proj.group(1).strip() if m_proj else "",
    )


def extract_project_group(project_name: str) -> str:
    """从「项目名 / 应用名」提取 `/` 前面的项目名称；无 `/` 时回退为完整名称。"""
    pname = str(project_name or "").strip()
    if not pname:
        return ""
    if "/" in pname:
        left = pname.split("/", 1)[0].strip()
        if left:
            return left
    return pname


def derive_app_name(project_name: str, git_url: str = "", project_id: str = "", app_name: str = "") -> str:
    """优先使用显式填写的应用名称，缺失时再从「项目名 / 应用名」或仓库地址推导。"""
    explicit = str(app_name or "").strip()
    if explicit:
        return explicit
    pname = str(project_name or "").strip()
    if "/" in pname:
        right = pname.rsplit("/", 1)[1].strip()
        if right:
            return right
    url = str(git_url or "").strip().rstrip("/")
    if url:
        try:
            path_part = url.split(":", 1)[1] if (url.startswith("git@") and ":" in url) else urllib.parse.urlparse(url).path
            segs = [urllib.parse.unquote(s).strip() for s in path_part.split("/") if s.strip()]
            if segs:
                last = re.sub(r"\.git$", "", segs[-1], flags=re.IGNORECASE)
                if last:
                    return last
        except Exception:
            pass
    return str(project_id or pname).strip()


def calc_planned_due_date(base_date_str: str, level: str) -> str:
    """按问题等级自动顺延工作日（跳过周六、周日）：P0 +5 个工作日、P1 +10 个工作日、P2/P3 +15 个工作日。"""
    lv = str(level or "P3").strip().upper()
    workdays = 5 if lv == "P0" else (10 if lv == "P1" else 15)
    raw = str(base_date_str or "").strip()[:10]
    try:
        cur = dt.date.fromisoformat(raw)
    except ValueError:
        cur = dt.date.today()
    added = 0
    while added < workdays:
        cur += dt.timedelta(days=1)
        if cur.isoweekday() <= 5:
            added += 1
    return cur.isoformat()


def mask_secret(value: str) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "****"
    if len(s) <= 8:
        return s[:1] + "****" + s[-2:]
    return s[:3] + "****" + s[-4:]


def parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path or not path.is_file():
        return out
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip()
    except OSError:
        pass
    return out


def write_env_file(path: Path, data: dict[str, str]) -> None:
    lines = ["# Managed by AI Code Audit Portal (superadmin) — do not commit"]
    for k, v in data.items():
        key = str(k).strip()
        val = str(v).strip()
        if not ENV_KEY_RE.match(key):
            raise ValueError(f"环境变量名格式无效：{key}")
        if "\n" in val or "\r" in val:
            raise ValueError(f"环境变量 {key} 的值不能包含换行符")
        if val != "":
            lines.append(f"{key}={val}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def test_openai_endpoint(base_url: str, model: str, api_key: str, timeout_sec: int = 15) -> dict:
    """测试 OpenAI 兼容模型接口连通性与响应耗时（不泄露密钥）。"""
    url_root = (base_url or "").strip().rstrip("/")
    if not url_root.lower().startswith(("http://", "https://")):
        raise ValueError("模型接口地址必须以 http:// 或 https:// 开头")
    target = f"{url_root}/chat/completions"
    payload = {
        "model": (model or "").strip(),
        "messages": [{"role": "user", "content": "Reply with OK only."}],
        "max_tokens": 16,
        "temperature": 0,
    }
    headers = {"Content-Type": "application/json"}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    req = urllib.request.Request(
        target, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = round((time.perf_counter() - t0) * 1000)
            parsed = json.loads(raw) if raw else {}
            choices = parsed.get("choices") or []
            msg = choices[0].get("message", {}) if choices and isinstance(choices[0], dict) else {}
            content = str(msg.get("content") or "").strip()[:120]
            reasoning = msg.get("reasoning_content") or msg.get("reasoning")
            return {
                "ok": True,
                "status_code": resp.status,
                "elapsed_ms": elapsed_ms,
                "model": parsed.get("model") or model,
                "reply_preview": content,
                "has_thinking": bool(reasoning),
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000)
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        finally:
            exc.close()
        return {
            "ok": False,
            "status_code": exc.code,
            "elapsed_ms": elapsed_ms,
            "model": model,
            "reply_preview": "",
            "has_thinking": False,
            "error": f"HTTP {exc.code}: {body}",
        }
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "status_code": 0,
            "elapsed_ms": elapsed_ms,
            "model": model,
            "reply_preview": "",
            "has_thinking": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


def compute_issue_fingerprint(item_id: str, title: str, evidence_text: str = "") -> str:
    """为报告中的风险问题生成跨批次稳定指纹（忽略行号偏移，便于持续匹配豁免与整改状态）。"""
    norm_item = (item_id or "").strip().lower()
    norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
    # 提取证据中的文件路径部分并去掉 :line-line 行号偏移
    ev = (evidence_text or "").strip().lower()
    ev = re.sub(r":\d+(?:-\d+)?", "", ev)
    ev = re.sub(r"\s+", " ", ev)[:160]
    raw = f"{norm_item}|{norm_title}|{ev}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def validate_git_url(raw_url: str, vcs_type: str = "git") -> str:
    """校验 Git / SVN 仓库地址，防止参数注入与 file:// 本地路径泄露。"""
    return vcs.validate_repo_url(raw_url, vcs_type=vcs_type)


def probe_git_remote(git_url: str, branch: str = "", timeout_sec: int = 15,
                     credential_file: Path | None = None,
                     vcs_type: str = "") -> dict:
    """执行只读远端探测：Git 走 git ls-remote，SVN 走 svn info --xml。"""
    resolved_vcs = vcs.detect_vcs_type(git_url, vcs_type or None)
    if resolved_vcs == "svn":
        return vcs.probe_svn_remote(
            git_url, branch=branch, timeout_sec=timeout_sec, credential_file=credential_file
        )
    url = validate_git_url(git_url, vcs_type="git")
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if credential_file and credential_file.is_file():
        env["AUDIT_GIT_CREDENTIAL_FILE"] = str(credential_file)
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "--heads", "--symref", url],
            capture_output=True, text=True, timeout=timeout_sec, env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "vcs_type": "git", "branches": [], "default_branch": "", "branch_exists": False, "error": f"连接 Git 仓库超时（>{timeout_sec}s）"}
    except OSError as exc:
        return {"ok": False, "vcs_type": "git", "branches": [], "default_branch": "", "branch_exists": False, "error": f"无法调用 git：{exc}"}
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "git ls-remote 失败").strip().splitlines()
        return {"ok": False, "vcs_type": "git", "branches": [], "default_branch": "", "branch_exists": False, "error": " ".join(err[:2])[:300]}

    branches: list[str] = []
    default_branch = ""
    for line in proc.stdout.splitlines():
        if line.startswith("ref: refs/heads/"):
            default_branch = line[len("ref: refs/heads/"):].split("\t", 1)[0].strip()
        elif "\trefs/heads/" in line:
            b = line.split("\trefs/heads/", 1)[1].strip()
            if b:
                branches.append(b)
    branches = sorted(set(branches))
    target_branch = (branch or "").strip()
    return {
        "ok": True,
        "vcs_type": "git",
        "branches": branches,
        "default_branch": default_branch or ("main" if "main" in branches else ("master" if "master" in branches else (branches[0] if branches else ""))),
        "branch_exists": (target_branch in branches) if target_branch else bool(branches),
        "error": "",
    }


_CHURN_SKIP_FILENAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "cargo.lock", "go.sum", "composer.lock", "gemfile.lock", "uv.lock",
    "podfile.lock", "bun.lockb",
}
_CHURN_SKIP_SUFFIXES = (".min.js", ".min.css", ".map", ".pb.go", ".lock")


def _is_noisy_churn_path(rel_path: str) -> bool:
    p = (rel_path or "").strip()
    if not p:
        return True
    # 处理 git numstat 重命名路径，如 "a/{old => new}/foo.ts" 或 "old => new"
    if " => " in p:
        p = p.split(" => ")[-1].replace("}", "").replace("{", "")
    parts = Path(p).parts
    if any(pt in _SKIP_DIR_PARTS for pt in parts):
        return True
    lower_name = Path(p).name.lower()
    if lower_name in _CHURN_SKIP_FILENAMES:
        return True
    return any(lower_name.endswith(suf) for suf in _CHURN_SKIP_SUFFIXES)


def _parse_git_numstat_output(stdout: str) -> dict:
    added = 0
    deleted = 0
    commits = 0
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line == "__COMMIT__":
            commits += 1
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        a_str, d_str, path_str = parts[0], parts[1], parts[2]
        if a_str == "-" or d_str == "-":
            continue
        if _is_noisy_churn_path(path_str):
            continue
        try:
            added += int(a_str)
            deleted += int(d_str)
        except ValueError:
            continue
    return {"added": added, "deleted": deleted, "commits": commits}


def collect_git_churn_range(
    repo_dir: Path,
    *,
    since: str | None = None,
    until: str | None = None,
    timeout: int = 12,
) -> dict | None:
    """统计本地 Git 仓库在指定时间区间内的新增/删除代码行数与提交数（跳过合并提交、二进制与锁/产物文件）。"""
    if not repo_dir.is_dir() or vcs.is_svn_working_copy(repo_dir):
        return None
    cmd = ["git", "log", "--no-merges", "--numstat", "--format=format:__COMMIT__"]
    if since:
        cmd.append(f"--since={since}")
    if until:
        cmd.append(f"--until={until}")
    try:
        proc = subprocess.run(cmd, cwd=str(repo_dir), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return _parse_git_numstat_output(proc.stdout)


def _collect_git_weekly_churn(repo_dir: Path, days: int = 7) -> dict:
    """统计本地 Git 仓库近 N 天（默认 7 天滚动窗口）的代码修改量（跳过合并提交、二进制与锁/产物文件）。"""
    res = collect_git_churn_range(repo_dir, since=f"{int(days)} days ago", timeout=10)
    if not res:
        return {}
    added = res["added"]
    deleted = res["deleted"]
    return {
        "weekly_churn_lines": added + deleted,
        "weekly_added_lines": added,
        "weekly_deleted_lines": deleted,
        "weekly_commits": res["commits"],
    }


def collect_repo_metrics(repo_dir: Path, cloc_json_path: Path | None = None) -> dict:
    """零依赖快速采集本地 Git / SVN 仓库的代码行数、语言分布、最后提交时间与近 7 天代码修改量。"""
    out: dict = {
        "loc_total": None,
        "file_count": None,
        "languages": {},
        "last_commit_at": None,
        "last_commit_author": "",
        "last_commit_subject": "",
        "weekly_churn_lines": None,
        "weekly_added_lines": None,
        "weekly_deleted_lines": None,
        "weekly_commits": None,
    }
    if not repo_dir.is_dir():
        return out

    is_svn = vcs.is_svn_working_copy(repo_dir)
    # 1. 最后代码提交时间 / 作者 / 主题 + 近 7 天修改量
    if is_svn:
        svn_info = vcs.svn_working_copy_info(repo_dir)
        out["last_commit_at"] = svn_info.get("last_commit_at")
        out["last_commit_author"] = svn_info.get("last_commit_author") or ""
        out["last_commit_subject"] = svn_info.get("last_commit_subject") or ""
    else:
        try:
            proc = subprocess.run(
                ["git", "log", "-1", "--format=%cI\x1f%an\x1f%s"],
                cwd=str(repo_dir), capture_output=True, text=True, timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parts = proc.stdout.strip().split("\x1f", 2)
                out["last_commit_at"] = parts[0].strip() or None
                if len(parts) > 1:
                    out["last_commit_author"] = parts[1].strip()[:80]
                if len(parts) > 2:
                    out["last_commit_subject"] = parts[2].strip()[:140]
        except (OSError, subprocess.TimeoutExpired):
            pass
        churn = _collect_git_weekly_churn(repo_dir, days=7)
        if churn:
            out.update(churn)

    # 2. 代码行数与语言分布：优先读 cloc.json，否则快速遍历受控文件
    if cloc_json_path and cloc_json_path.is_file():
        try:
            cloc_data = json.loads(cloc_json_path.read_text(encoding="utf-8"))
            if isinstance(cloc_data, dict):
                s = cloc_data.get("SUM")
                if isinstance(s, dict):
                    out["loc_total"] = int(s.get("code") or 0)
                    out["file_count"] = int(s.get("nFiles") or 0)
                langs: dict[str, int] = {}
                for k, v in cloc_data.items():
                    if k in ("header", "SUM") or not isinstance(v, dict):
                        continue
                    code = int(v.get("code") or 0)
                    if code > 0:
                        langs[str(k)] = code
                if langs:
                    top = sorted(langs.items(), key=lambda kv: kv[1], reverse=True)[:8]
                    out["languages"] = dict(top)
                if out["loc_total"] is not None:
                    return out
        except (OSError, ValueError, TypeError):
            pass

    try:
        if is_svn:
            rel_paths = vcs.list_working_copy_files(repo_dir)
        else:
            ls = subprocess.run(
                ["git", "ls-files", "-z"], cwd=str(repo_dir), capture_output=True, timeout=12,
            )
            if ls.returncode == 0:
                rel_paths = [p.decode("utf-8", errors="ignore") for p in ls.stdout.split(b"\x00") if p]
            else:
                rel_paths = []
    except (OSError, subprocess.TimeoutExpired):
        rel_paths = []

    if rel_paths:
        total_loc = 0
        total_files = 0
        lang_counts: dict[str, int] = {}
        for rel in rel_paths:
            parts = Path(rel).parts
            if any(pt in _SKIP_DIR_PARTS for pt in parts):
                continue
            ext = Path(rel).suffix.lower()
            lang = _EXT_LANG_MAP.get(ext)
            if not lang:
                continue
            fpath = repo_dir / rel
            try:
                st = fpath.stat()
                if st.st_size > 1_048_576:
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw[:1024]:
                    continue
                loc = sum(1 for line in raw.splitlines() if line.strip())
            except OSError:
                continue
            total_files += 1
            total_loc += loc
            lang_counts[lang] = lang_counts.get(lang, 0) + loc
        out["loc_total"] = total_loc
        out["file_count"] = total_files
        top = sorted(lang_counts.items(), key=lambda kv: kv[1], reverse=True)[:8]
        out["languages"] = dict(top)
    return out


def compute_stale_info(last_commit_at: str | None, warn_days: int = 90,
                       critical_days: int = 180, now: dt.datetime | None = None) -> tuple[int | None, str]:
    """根据最后代码提交时间计算未维护天数及预警级别（active / warning / critical / unknown）。"""
    if not last_commit_at:
        return None, "unknown"
    try:
        ts = dt.datetime.fromisoformat(str(last_commit_at).strip().replace("Z", "+00:00"))
    except ValueError:
        return None, "unknown"
    ref = now or dt.datetime.now(ts.tzinfo or dt.timezone.utc)
    if ts.tzinfo is None and ref.tzinfo is not None:
        ref = ref.replace(tzinfo=None)
    elif ts.tzinfo is not None and ref.tzinfo is None:
        ref = ref.replace(tzinfo=ts.tzinfo)
    days = max(0, int((ref - ts).total_seconds() // 86400))
    if days >= critical_days:
        return days, "critical"
    if days >= warn_days:
        return days, "warning"
    return days, "active"
