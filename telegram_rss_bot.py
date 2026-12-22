from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler,
                          CommandHandler, MessageHandler, TypeHandler, filters)
from telegram.helpers import escape_markdown
from urllib.parse import urlparse
from html.parser import HTMLParser
from email.utils import parsedate_to_datetime
import asyncio
import re
import feedparser
import requests
import os
import json
import re
import secrets
import time
import tempfile
from types import SimpleNamespace

# 配置
DATA_DIR = os.getenv("DATA_DIR", ".")  # 本机部署默认仍使用当前目录
CACHE_FILE = os.path.join(DATA_DIR, "rss_cache3.txt")  # 本地缓存文件
DELIVERY_FILE = os.path.join(DATA_DIR, "delivery_queue.json")
AUTHOR_CACHE_FILE = os.path.join(DATA_DIR, "nodeseek_author_cache.json")
AUTHOR_LOOKUP_INTERVAL = 120
AUTHOR_BLOCK_COOLDOWN = 3600
AUTHOR_MISS_TTL = 1800
AUTHOR_PROFILE_TTL = 30 * 86400
RETRY_DELAYS = (120, 600, 1800)  # 首次发送失败后，最多再重试三次
USER_DATA_FILE = os.path.join(DATA_DIR, "user_data.json")  # 存储用户规则和 RSS 源
ALLOWED_USERS_FILE = os.path.join(DATA_DIR, "allowed_users.json")  # 存储白名单的文件
WHITELIST_STATUS_FILE = os.path.join(DATA_DIR, "whitelist_status.json")  # 白名单模式状态文件
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "Telegram_Bot_Token")
ROOT_ID = int(os.getenv("ROOT_ID", "0"))
_group_id = os.getenv("WHITELIST_GROUP_ID", "-123456")
WHITELIST_GROUP_ID = "false" if _group_id.lower() == "false" else int(_group_id)
UPDATE_INTERVAL = int(os.getenv("UPDATE_INTERVAL", "300"))

ENABLE_GROUP_VERIFY = os.getenv("ENABLE_GROUP_VERIFY", "false").lower() == "true"

# 加载白名单
def load_allowed_users():
    if os.path.exists(ALLOWED_USERS_FILE):
        with open(ALLOWED_USERS_FILE, "r") as f:
            try:
                return set(json.load(f))
            except json.JSONDecodeError:
                return set()
    return set()


# 保存白名单
def save_allowed_users(users):
    with open(ALLOWED_USERS_FILE, "w") as f:
        json.dump(list(users), f)


def is_allowed_user(user_id):
    # ROOT_ID 是唯一使用者；关闭白名单或添加白名单均不会开放访问。
    return ROOT_ID > 0 and user_id == ROOT_ID


# 检查用户是否在特定群组中
async def is_user_in_group(user_id, context):
    # 如果白名单已关闭（WHITELIST_GROUP_ID = false），直接返回 True
    if WHITELIST_GROUP_ID == "false":
        return True
    
    # 如果进群验证关闭，直接返回 True
    if not ENABLE_GROUP_VERIFY:
        return True
        
    try:
        # 当 WHITELIST_GROUP_ID 为具体群组 ID 且开启进群验证时，检查用户是否在群组中
        member = await context.bot.get_chat_member(WHITELIST_GROUP_ID, user_id)
        return member.status in ["member", "administrator", "creator"]
    except Exception as e:
        print(f"Error checking if user {user_id} is in group: {e}")
        return False

# 添加切换进群验证的命令处理函数
async def toggle_group_verify(update, context):
    user_id = update.effective_user.id
    if user_id != ROOT_ID:
        await update.message.reply_text("只有管理员可以操作进群验证开关。")
        return

    if len(context.args) < 1 or context.args[0].lower() not in ["on", "off"]:
        await update.message.reply_text("请提供有效参数：/group_verify on 或 /group_verify off")
        return

    global ENABLE_GROUP_VERIFY
    ENABLE_GROUP_VERIFY = context.args[0].lower() == "on"
    status_text = "开启" if ENABLE_GROUP_VERIFY else "关闭"
    await update.message.reply_text(f"进群验证已{status_text}。")

# 白名单模式状态文件加载与保存
def load_whitelist_status():
    # 检查文件是否存在
    if os.path.exists(WHITELIST_STATUS_FILE):
        with open(WHITELIST_STATUS_FILE, "r") as f:
            try:
                # 尝试解析 JSON 内容并返回白名单启用状态，默认为 False
                return json.load(f).get("whitelist_enabled", False)
            except json.JSONDecodeError:
                # 如果文件内容有误，默认为 False（禁用）
                return False
    # 如果文件不存在，默认返回 False（禁用）
    return False

def save_whitelist_status(status):
    # 将状态保存到文件
    with open(WHITELIST_STATUS_FILE, "w") as f:
        json.dump({"whitelist_enabled": status}, f)

def is_whitelist_enabled():
    # 返回白名单启用状态
    return load_whitelist_status()


# 加载用户数据
def load_user_data():
    if os.path.exists(USER_DATA_FILE):
        with open(USER_DATA_FILE, "r") as f:
            return json.load(f)
    return {}


def save_user_data(user_data):
    with open(USER_DATA_FILE, "w") as f:
        json.dump(user_data, f, indent=4)


# 用户注册
async def start(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    chat_id = str(update.effective_chat.id)
    user_data = load_user_data()
    if chat_id not in user_data:
        user_data[chat_id] = {"rss_sources": []}
        save_user_data(user_data)
        await update.message.reply_text("欢迎！您已成功注册，点击按钮管理订阅。", reply_markup=home_keyboard(update, context))
    else:
        await update.message.reply_text("点击按钮管理 RSS 订阅和关键词。", reply_markup=home_keyboard(update, context))


# 添加 RSS 订阅源
async def add_rss(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    chat_id = str(update.effective_chat.id)
    user_data = load_user_data()
    if chat_id not in user_data:
        await update.message.reply_text("请先使用 /start 注册。")
        return
    if len(context.args) < 1:
        await update.message.reply_text("请提供一个 RSS URL，例如：/add_rss https://rss.nodeseek.com")
        return

    rss_url = context.args[0].lower()
    for index, rss in enumerate(user_data[chat_id].get("rss_sources", [])):
        if rss["url"] == rss_url:
            existing_sources = "\n".join(
                f"{i + 1}、{r['url']}" for i, r in enumerate(user_data[chat_id]["rss_sources"])
            )
            await update.message.reply_text(
                f"RSS 源 '{rss_url}' 已经存在，当前已添加的源为：\n{existing_sources}"
            )
            return

    rss_data = {"url": rss_url, "keywords": [], "regex_patterns": []}
    user_data[chat_id]["rss_sources"].append(rss_data)
    save_user_data(user_data)

    existing_sources = "\n".join(
        f"{i + 1}、{r['url']}" for i, r in enumerate(user_data[chat_id]["rss_sources"])
    )
    await update.message.reply_text(
        f"RSS 订阅源 '{rss_url}' 已成功添加。\n\n当前已添加的 RSS 源：\n{existing_sources}"
    )


# 查看所有 RSS 源
async def list_rss(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis ")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    chat_id = str(update.effective_chat.id)
    user_data = load_user_data()

    if chat_id not in user_data or not user_data[chat_id]["rss_sources"]:
        await update.message.reply_text("您还没有添加任何 RSS 源。")
        return

    response = "已添加的 RSS 源：\n" + "\n".join(
        f"{i + 1}、{rss['url']}" for i, rss in enumerate(user_data[chat_id]["rss_sources"])
    )
    await update.message.reply_text(response)


# 查看特定 RSS 源的关键词
async def list_source(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    chat_id = str(update.effective_chat.id)
    user_data = load_user_data()
    if len(context.args) < 1 or not context.args[0].isdigit():
        await update.message.reply_text("请提供一个源编号，例如：/list 1")
        return

    rss_index = int(context.args[0]) - 1
    if chat_id not in user_data or rss_index >= len(user_data[chat_id]["rss_sources"]):
        await update.message.reply_text("无效的源编号，请检查已添加的 RSS 源。")
        return

    rss = user_data[chat_id]["rss_sources"][rss_index]
    # 创建一个编号的关键词列表
    keywords = rss.get("keywords", [])
    if not keywords:
        formatted_keywords = "无"
    else:
        formatted_keywords = "\n".join(f"{i + 1}. {kw}" for i, kw in enumerate(keywords))

    response = f"源 {rss_index + 1} ({rss['url']}) 的规则：\n\n关键词列表：\n{formatted_keywords}"
    await update.message.reply_text(response)


# 创建正则表达式模式 - 改进的版本，更好地处理中文和混合字符
def create_regex_pattern(pattern_str):
    # 处理简单关键词
    if not any(c in pattern_str for c in "+-"):
        # 简单关键词不需要复杂处理，直接创建包含模式
        return f".*{re.escape(pattern_str)}.*"

    # 处理复杂模式
    parts = pattern_str.split("+")
    positive_patterns = []
    negative_patterns = []

    for part in parts:
        if not part:
            continue
        if "-" in part:
            neg_parts = part.split("-")
            if neg_parts[0]:  # 如果有正向匹配部分
                # 确保中文字符也能被正确匹配
                positive_patterns.append(f"(?=.*{re.escape(neg_parts[0])})")
            for neg_part in neg_parts[1:]:
                if neg_part:
                    # 确保中文字符也能被正确匹配
                    negative_patterns.append(f"(?!.*{re.escape(neg_part)})")
        else:
            # 确保中文字符也能被正确匹配
            positive_patterns.append(f"(?=.*{re.escape(part)})")

    # 组合模式
    combined_pattern = "^" + "".join(negative_patterns + positive_patterns) + ".*$"
    # 打印调试信息
    print(f"Pattern '{pattern_str}' converted to regex: {combined_pattern}")
    return combined_pattern


# 添加关键词到特定 RSS 源 - 改进版本
async def add(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    chat_id = str(update.effective_chat.id)
    user_data = load_user_data()
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text(
            "请提供一个源编号和关键词，例如：\n"
            "/add 1 dmit 添加单个关键词\n"
            "/add 1 dmit vps hosting 添加多个关键词\n"
            "/add 1 +A+B-C +X-Y 添加多个复杂规则\n\n"
            "格式说明：\n"
            "+A+B 表示必须同时包含A和B\n"
            "+A-B 表示必须包含A但不能包含B\n"
            "多个关键词用空格分隔")
        return

    rss_index = int(context.args[0]) - 1
    if chat_id not in user_data or rss_index >= len(user_data[chat_id]["rss_sources"]):
        await update.message.reply_text("无效的源编号，请检查已添加的 RSS 源。")
        return

    # 确保必要的字段存在
    if "keywords" not in user_data[chat_id]["rss_sources"][rss_index]:
        user_data[chat_id]["rss_sources"][rss_index]["keywords"] = []
    if "regex_patterns" not in user_data[chat_id]["rss_sources"][rss_index]:
        user_data[chat_id]["rss_sources"][rss_index]["regex_patterns"] = []

    # 获取所有关键词（除了第一个参数，即源编号）
    patterns = context.args[1:]
    added_keywords = []

    for pattern in patterns:
        pattern = pattern.strip()  # 不再转换为小写，保留原始大小写
        if pattern:  # 确保不是空字符串
            user_data[chat_id]["rss_sources"][rss_index]["keywords"].append(pattern)
            regex_pattern = create_regex_pattern(pattern)
            user_data[chat_id]["rss_sources"][rss_index]["regex_patterns"].append(regex_pattern)
            added_keywords.append(pattern)

    save_user_data(user_data)

    # 显示添加后的完整关键词列表
    keywords = user_data[chat_id]["rss_sources"][rss_index]["keywords"]
    keyword_list = "\n".join(f"{i + 1}. {kw}" for i, kw in enumerate(keywords))

    added_summary = "\n".join(f"• {kw}" for kw in added_keywords)
    await update.message.reply_text(
        f"已添加以下关键词到源 {rss_index + 1}：\n{added_summary}\n\n"
        f"当前的完整关键词列表：\n{keyword_list}"
    )


# 删除特定 RSS 源的关键词
async def rm(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    chat_id = str(update.effective_chat.id)
    user_data = load_user_data()

    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text(
            "请提供源编号和要删除的关键词序号，例如：\n"
            "/rm 1 2 删除单个关键词\n"
            "/rm 1 1 2 3 删除多个关键词")
        return

    rss_index = int(context.args[0]) - 1
    if chat_id not in user_data or rss_index >= len(user_data[chat_id]["rss_sources"]):
        await update.message.reply_text("无效的源编号，请检查已添加的 RSS 源。")
        return

    # 获取要删除的索引列表并排序（从大到小）
    try:
        indices = sorted([int(idx) - 1 for idx in context.args[1:]], reverse=True)
    except ValueError:
        await update.message.reply_text("请提供有效的关键词序号")
        return

    rss_source = user_data[chat_id]["rss_sources"][rss_index]

    # 首先同步 regex_patterns 和 keywords 的长度
    current_keywords = rss_source.get("keywords", [])
    current_patterns = rss_source.get("regex_patterns", [])

    # 确保 regex_patterns 和 keywords 长度一致
    while len(current_patterns) < len(current_keywords):
        kw = current_keywords[len(current_patterns)]
        if not any(c in kw for c in "+-"):
            current_patterns.append(f".*{kw}.*")
        else:
            current_patterns.append(create_regex_pattern(kw))

    current_patterns = current_patterns[:len(current_keywords)]

    if not current_keywords:
        await update.message.reply_text("当前没有可删除的关键词")
        return

    # 验证所有索引是否有效
    if any(idx < 0 or idx >= len(current_keywords) for idx in indices):
        current_list = "\n".join(f"{i + 1}. {kw}" for i, kw in enumerate(current_keywords))
        await update.message.reply_text(
            f"存在无效的关键词序号。当前的关键词列表：\n{current_list}")
        return

    # 记录要删除的关键词
    removed_keywords = []

    # 创建新的列表，排除要删除的索引
    new_keywords = []
    new_patterns = []

    for i in range(len(current_keywords)):
        if i in indices:
            removed_keywords.append(current_keywords[i])
        else:
            new_keywords.append(current_keywords[i])
            new_patterns.append(current_patterns[i])

    # 更新源数据
    rss_source["keywords"] = new_keywords
    rss_source["regex_patterns"] = new_patterns

    # 保存更新后的数据
    save_user_data(user_data)

    # 显示删除后的关键词列表
    if not new_keywords:
        updated_list = "当前没有关键词"
    else:
        updated_list = "\n".join(f"{i + 1}. {kw}" for i, kw in enumerate(new_keywords))

    removed_summary = "\n".join(f"• {kw}" for kw in removed_keywords)
    await update.message.reply_text(
        f"已删除以下关键词：\n{removed_summary}\n\n"
        f"当前的关键词列表：\n{updated_list}"
    )


# 删除指定 RSS 订阅源
async def rm_rss(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    chat_id = str(update.effective_chat.id)
    user_data = load_user_data()

    if len(context.args) < 1 or not context.args[0].isdigit():
        await update.message.reply_text("请提供一个源编号，例如：/rm_rss 1")
        return

    rss_index = int(context.args[0]) - 1

    if chat_id not in user_data or rss_index >= len(user_data[chat_id]["rss_sources"]):
        await update.message.reply_text("无效的源编号，请检查已添加的 RSS 源。")
        return

    removed_rss = user_data[chat_id]["rss_sources"].pop(rss_index)
    save_user_data(user_data)

    await update.message.reply_text(f"RSS 源已删除：{removed_rss['url']}")

class NodeSeekAuthorParser(HTMLParser):
    """只接受页面中与 RSS 作者同名的作者主页链接。"""
    def __init__(self, author):
        super().__init__()
        self.author = author
        self.candidate = None
        self.name = []
        self.profile_url = None

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        attrs = dict(attrs)
        self.candidate = None
        self.name = []
        if "author-name" not in (attrs.get("class") or "").split():
            return
        match = re.fullmatch(r"(?:https://(?:www\.)?nodeseek\.com)?(/space/[0-9]+/?)(?:[?#][^\s]*)?",
                             attrs.get("href") or "")
        if match:
            self.candidate = "https://www.nodeseek.com" + match[1].rstrip("/") + "#/discussions"

    def handle_data(self, data):
        if self.candidate:
            self.name.append(data)

    def handle_endtag(self, tag):
        if tag == "a":
            if self.candidate and " ".join("".join(self.name).split()) == self.author:
                self.profile_url = self.profile_url or self.candidate
            self.candidate = None


def nodeseek_author_profile(entry):
    author = " ".join(entry.get("author", "").split())
    url = urlparse(entry.link)
    if (not author or url.scheme != "https"
            or url.hostname not in {"nodeseek.com", "www.nodeseek.com"}
            or not re.fullmatch(r"/post-[0-9]+-[0-9]+/?", url.path)):
        return None
    now = time.time()
    try:
        try:
            with open(AUTHOR_CACHE_FILE, encoding="utf-8") as f:
                state = json.load(f)
        except FileNotFoundError:
            state = {"next_lookup_at": 0, "profiles": {}}
        profiles = state["profiles"]
        cached = profiles.get(author)
        if cached is not None and cached["expires_at"] > now:
            profile = cached["url"]
            if profile is None or re.fullmatch(r"https://www\.nodeseek\.com/space/[0-9]+#/discussions", profile):
                return profile
        if now < state["next_lookup_at"]:
            return None

        state["profiles"] = {name: record for name, record in profiles.items()
                             if record["expires_at"] > now}
        # 先保存下次查询时间，重启也不会立刻再请求一次。
        state["next_lookup_at"] = now + AUTHOR_LOOKUP_INTERVAL
        save_author_cache(state)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"NodeSeek author cache: {type(error).__name__}")
        return None

    profile, cooldown = fetch_nodeseek_author_profile(author, url.path)
    now = time.time()
    ttl = AUTHOR_PROFILE_TTL if profile else AUTHOR_MISS_TTL
    state["profiles"][author] = {"url": profile, "expires_at": now + ttl}
    state["next_lookup_at"] = now + cooldown
    try:
        save_author_cache(state)
    except OSError as error:
        print(f"NodeSeek author cache: {type(error).__name__}")
    return profile


def save_author_cache(state):
    atomic_write(AUTHOR_CACHE_FILE, json.dumps(state, ensure_ascii=False) + "\n")


def fetch_nodeseek_author_profile(author, path):
    try:
        response = requests.get("https://www.nodeseek.com" + path,
                                headers={
                                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                                                  "Chrome/131.0.0.0 Safari/537.36",
                                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                                    "Accept-Language": "zh-CN,zh;q=0.9",
                                    "Referer": "https://www.nodeseek.com/",
                                },
                                timeout=3, allow_redirects=False)
    except requests.RequestException as error:
        # 主页信息是可选补充；403、超时等情况不能阻止正常推送。
        print(f"NodeSeek author lookup: {type(error).__name__} for {path}")
        return None, AUTHOR_LOOKUP_INTERVAL
    if response.status_code in (403, 429) or response.headers.get("cf-mitigated") == "challenge":
        delay = AUTHOR_BLOCK_COOLDOWN
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                seconds = (int(retry_after) if retry_after.isascii() and retry_after.isdecimal()
                           else parsedate_to_datetime(retry_after).timestamp() - time.time())
                delay = max(delay, seconds)
            except (ValueError, OverflowError, OSError):
                pass
        print(f"NodeSeek author lookup: HTTP {response.status_code} for {path}, paused for {delay}s")
        return None, delay
    if response.status_code != 200:
        print(f"NodeSeek author lookup: HTTP {response.status_code} for {path}")
        return None, AUTHOR_LOOKUP_INTERVAL
    parser = NodeSeekAuthorParser(author)
    parser.feed(response.content.decode("utf-8", errors="replace"))
    if not parser.profile_url:
        print(f"NodeSeek author lookup: matching profile link not found for {path}")
    return parser.profile_url, AUTHOR_LOOKUP_INTERVAL


def blocked_authors():
    return load_user_data().get(str(ROOT_ID), {}).get("nodeseek_blocklist", [])


def save_blocked_authors(rules):
    data = load_user_data()
    data.setdefault(str(ROOT_ID), {"rss_sources": []})["nodeseek_blocklist"] = rules
    atomic_write(USER_DATA_FILE, json.dumps(data, ensure_ascii=False, indent=4) + "\n")


def author_blocked(author, profile=None):
    rules = blocked_authors()
    match = re.fullmatch(r"https://www\.nodeseek\.com/space/([0-9]+)#/discussions", profile or "")
    return (any(rule.casefold() == ("name:" + author).casefold() for rule in rules)
            or bool(match and "uid:" + match[1] in rules))


def blocked_delivery(delivery):
    if "ns_author" in delivery:
        return author_blocked(delivery["ns_author"], delivery.get("ns_profile"))
    # 升级前的待重试消息只有 MarkdownV2 正文。
    footer = delivery["text"].splitlines()[-1:]
    if not footer or not footer[0].startswith("👤 "):
        return False
    label = footer[0][2:]
    link = re.fullmatch(r"\[(.*)\]\((https://www\.nodeseek\.com/space/[0-9]+#/discussions)\)", label)
    name = re.sub(r"\\(.)", r"\1", link[1] if link else label)
    return author_blocked(name, link[2] if link else None)


def notification_footer(entry, source, profile_url=None):
    if urlparse(entry.link).hostname not in {"nodeseek.com", "www.nodeseek.com"}:
        return f"📱 {escape_markdown(source, version=2)}"
    author = " ".join(entry.get("author", "").split())
    if author:
        label = escape_markdown(author, version=2)
        if profile_url:
            label = f"[{label}]({escape_markdown(profile_url, version=2, entity_type='text_link')})"
        return f"👤 {label}"
    return ""


# 检查 RSS 并推送新内容 - 改进版本
async def check_new_posts(context):
    print("Fetching RSS data...")
    cached_guids = load_cache()
    user_data = load_user_data()
    deliveries = load_deliveries()
    await retry_deliveries(context, deliveries, cached_guids, user_data)
    author_profiles = {}

    # 定义请求头
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
        "Accept": "application/rss+xml, application/xml, text/xml",
        "Referer": "https://www.google.com",
        "Accept-Language": "en-US,en;q=0.9",
    }

    for chat_id, data in user_data.items():
        # 保留历史数据，但不再向其他用户或群聊推送。
        if str(chat_id) != str(ROOT_ID):
            continue
        rss_sources = data.get("rss_sources", [])
        for rss in rss_sources:
            rss_url = rss["url"]

            try:
                # 使用 requests 获取 RSS 数据
                print(f"Fetching RSS: {rss_url}")
                response = requests.get(rss_url, headers=headers, timeout=10)
                response.raise_for_status()  # 如果请求出错则抛出异常
                feed = feedparser.parse(response.content)  # 使用 feedparser 解析响应内容
            except requests.RequestException as e:
                print(f"Failed to fetch RSS: {rss_url}. Error: {e}")
                continue

            if not feed.entries:
                print(f"No entries found in RSS feed: {rss_url}")
                continue

            for entry in feed.entries:
                guid = entry.id if "id" in entry else entry.link

                if guid in cached_guids or guid in deliveries:
                    continue
                    
                # 获取标题和预览文本 - 现在不转换为小写
                raw_title = entry.title
                escaped_title = escape_markdown(entry.title, version=2)
                link = escape_markdown(entry.link, version=2)
                
                # 获取预览内容
                raw_preview = ""
                if hasattr(entry, 'summary'):
                    raw_preview = entry.summary
                elif hasattr(entry, 'description'):
                    raw_preview = entry.description
                
                # 清理HTML标签
                raw_preview = re.sub(r'<[^>]+>', '', raw_preview)
                
                # 处理后的预览文本用于显示
                preview = raw_preview[:300] + "..." if len(raw_preview) > 300 else raw_preview
                preview = escape_markdown(preview, version=2)
                
                # 获取来源域名并提取中间部分
                full_domain = urlparse(entry.link).netloc
                domain_parts = full_domain.split('.')
                source = domain_parts[1] if len(domain_parts) >= 3 else domain_parts[0]  # 提取中间部分或第一部分
                
                # 合并标题和预览文本进行匹配 - 不再转换为小写
                combined_text = f"{raw_title}\n{raw_preview}"
                
                # 调试信息
                print(f"Checking entry: {raw_title}")
                
                regex_patterns = rss.get("regex_patterns", [])
                for pattern in regex_patterns:
                    try:
                        # 使用不区分大小写的标志，但保留原始文本
                        if re.search(pattern, combined_text, re.IGNORECASE | re.DOTALL):
                            print(f"Match found for pattern: {pattern}")
                            author = " ".join(entry.get("author", "").split())
                            is_ns = urlparse(entry.link).hostname in {"nodeseek.com", "www.nodeseek.com"}
                            if is_ns and author and author_blocked(author):
                                cached_guids.add(guid)
                                save_cache(cached_guids)
                                break
                            if is_ns and author and author not in author_profiles:
                                author_profiles[author] = await asyncio.to_thread(nodeseek_author_profile, entry)
                            message = (
                                f"🔔 *{escaped_title}* 🔔\n\n"
                                f"📌 {preview}\n\n"
                                f"🔗 {link}\n"
                                f"{notification_footer(entry, source, author_profiles.get(author))}"
                            )
                            
                            delivery = {"chat_id": chat_id, "rss_url": rss_url,
                                        "title": raw_title, "text": message,
                                        "attempts": 0, "status": "waiting", "next_attempt_at": 0}
                            if is_ns:
                                delivery.update(ns_author=author, ns_profile=author_profiles.get(author))
                            deliveries[guid] = delivery
                            await deliver_post(context, guid, delivery, deliveries, cached_guids)
                            break
                        else:
                            print(f"No match for pattern: {pattern}")
                    except re.error as e:
                        print(f"Regex error: {e} for pattern: {pattern}")

def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r") as f:
            return set(line.strip() for line in f)
    return set()

def atomic_write(path, content):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_cache(cache):
    atomic_write(CACHE_FILE, "".join(f"{guid}\n" for guid in cache))


def load_deliveries():
    if not os.path.exists(DELIVERY_FILE):
        return {}
    # 损坏时让检查失败，不能清空队列后把同一帖子当成新消息再发送。
    with open(DELIVERY_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_deliveries(deliveries):
    atomic_write(DELIVERY_FILE, json.dumps(deliveries, ensure_ascii=False, indent=2) + "\n")


async def deliver_post(context, guid, delivery, deliveries, cached_guids):
    if blocked_delivery(delivery):
        cached_guids.add(guid)
        save_cache(cached_guids)
        deliveries.pop(guid, None)
        save_deliveries(deliveries)
        return
    delivery["attempts"] += 1
    attempt = delivery["attempts"]
    delay = RETRY_DELAYS[attempt - 1] if attempt <= len(RETRY_DELAYS) else None
    # 先落盘次数和下次时间，进程中断或重启也不能重置重试预算。
    delivery.update(status="waiting" if delay is not None else "failed",
                    next_attempt_at=time.time() + 30 + delay if delay is not None else None)
    save_deliveries(deliveries)
    try:
        result = await context.bot.send_message(
            chat_id=delivery["chat_id"], text=delivery["text"], parse_mode="MarkdownV2",
            disable_web_page_preview=True, read_timeout=30, write_timeout=20)
    except TelegramError as error:
        # BadRequest 也是 NetworkError 的子类，但消息格式错误不应重复尝试。
        retryable = isinstance(error, (NetworkError, RetryAfter)) and not isinstance(error, BadRequest)
        if not retryable or delay is None:
            delivery.update(status="failed", next_attempt_at=None)
        else:
            if isinstance(error, RetryAfter):
                minimum = error.retry_after
                minimum = minimum.total_seconds() if hasattr(minimum, "total_seconds") else minimum
                delay = max(delay, minimum)
            delivery["next_attempt_at"] = time.time() + delay
        delivery["last_error"] = type(error).__name__
        save_deliveries(deliveries)
        print(f"Delivery {guid}: attempt={attempt}, status={delivery['status']}, "
              f"error={type(error).__name__}, next={delivery['next_attempt_at']}")
        return

    # 先保存成功状态；即使随后缓存写入失败，下一轮也只补写缓存而不重发。
    delivery.update(status="sent", next_attempt_at=None, message_id=result.message_id)
    save_deliveries(deliveries)
    cached_guids.add(guid)
    save_cache(cached_guids)
    del deliveries[guid]
    save_deliveries(deliveries)
    print(f"Message sent to {delivery['chat_id']}: {delivery['title']}")
    print(f"Delivery {guid}: sent, attempt={attempt}, message_id={result.message_id}")


async def retry_deliveries(context, deliveries, cached_guids, user_data):
    sources = {rss["url"] for rss in user_data.get(str(ROOT_ID), {}).get("rss_sources", [])}
    for guid, delivery in list(deliveries.items()):
        if delivery["status"] == "sent":
            cached_guids.add(guid)
            save_cache(cached_guids)
        if guid in cached_guids:
            del deliveries[guid]
            save_deliveries(deliveries)
            continue
        if str(delivery["chat_id"]) != str(ROOT_ID) or delivery["rss_url"] not in sources:
            if delivery["status"] == "waiting":
                delivery.update(status="cancelled", next_attempt_at=None)
                save_deliveries(deliveries)
            continue
        if delivery["status"] == "waiting" and delivery["next_attempt_at"] <= time.time():
            await deliver_post(context, guid, delivery, deliveries, cached_guids)

# 添加用户到白名单
async def add_user(update, context):
    user_id = update.effective_user.id
    if user_id != ROOT_ID:
        await update.message.reply_text("只有管理员可以操作白名单。")
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("请提供要添加的用户 ID，例如：/add_user 123456789")
        return

    new_user_id = int(context.args[0])
    allowed_users = load_allowed_users()

    if new_user_id in allowed_users:
        await update.message.reply_text(f"用户 ID {new_user_id} 已在白名单中。")
        return

    allowed_users.add(new_user_id)
    save_allowed_users(allowed_users)
    await update.message.reply_text(f"用户 ID {new_user_id} 已成功添加到白名单。")

# 白名单开关
async def toggle_whitelist(update, context):
    user_id = update.effective_user.id
    if user_id != ROOT_ID:
        await update.message.reply_text("只有管理员可以操作白名单模式。")
        return

    if len(context.args) < 1 or context.args[0].lower() not in ["on", "off"]:
        await update.message.reply_text("请提供有效参数：/whitelist on 或 /whitelist off")
        return

    status = context.args[0].lower() == "on"
    save_whitelist_status(status)
    status_text = "开启" if status else "关闭"
    await update.message.reply_text(f"白名单模式已{status_text}。")

# 处理 /help 命令
async def help_command(update, context):
    user_id = update.effective_user.id
    if not await is_user_in_group(user_id, context):
        await update.message.reply_text("官方群组：https://t.me/youdaolis")
        return

    if not is_allowed_user(user_id):
        await update.message.reply_text("抱歉，您没有权限使用此 Bot。")
        return

    help_text = (
        "欢迎使用我们的 Telegram Bot！以下是可用命令的列表：\n"
        "仅管理员私聊可用。发送 /menu 打开按钮菜单，/cancel 取消输入。\n"
        "/start - 注册与启动服务\n"
        "/help - 查看帮助信息\n"
        "/add_rss - 添加一个新的 RSS 源\n"
        "/list_rss - 列出所有已添加的 RSS 源\n"
        "/list - 查看特定 RSS 源的详细信息\n"
        "/add - 添加关键词到指定的 RSS 源\n"
        "  示例：\n"
        "  /add 1 C - 添加包含'C'的关键词\n"
        "  /add 1 +A+B - 添加同时包含'A'和'B'的关键词\n"
        "  /add 1 +A-B - 添加包含'A'但不包含'B'的关键词\n"
        "/rm - 从指定的 RSS 源移除关键词\n"
        "/rm_rss - 删除指定的 RSS 源\n"
        " \n"
        "管理员命令\n"
        "白名单命令保留旧版数据兼容，不会向其他账号开放权限。\n"
        "/add_user <用户ID> - 将用户添加到白名单(仅管理员可用)\n"
        "/group_verify <on/off> - 开启或关闭进群验证 (仅管理员可用)\n"
        "/whitelist <on/off> - 开启或关闭白名单模式(仅管理员可用)\n"

        "请依照指令格式进行操作，享受我们的服务！"
    )

    await update.message.reply_text(help_text, reply_markup=home_keyboard(update, context))


# 按钮会话绑定操作者和聊天；打开新菜单后旧按钮失效。
async def enforce_admin(update, context):
    if (update.effective_user and is_allowed_user(update.effective_user.id)
            and update.effective_chat and update.effective_chat.id == ROOT_ID):
        return
    if update.callback_query:
        await update.callback_query.answer("仅管理员可以私聊使用此 Bot。", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("仅管理员可以私聊使用此 Bot。")
    raise ApplicationHandlerStop


def menu_keyboard(update, context, rows, **state):
    state.update(chat_id=update.effective_chat.id, token=secrets.token_hex(4))
    context.user_data["rss_menu"] = state
    prefix = f"ui:{update.effective_user.id}:{state['token']}:"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=prefix + action) for label, action in row]
        for row in rows
    ])


def home_keyboard(update, context):
    return menu_keyboard(update, context, [
        [("📚 我的订阅源", "sources:0")],
        [("➕ 添加订阅", "add_source")],
        [("🚫 NodeSeek 作者黑名单", "blocked:0")],
        [("⚙️ 管理设置", "settings")],
        [("🔄 刷新总览", "home")],
    ], view="home")


async def menu_access(update, context, verify_group=True):
    user_id = update.effective_user.id
    return (is_allowed_user(user_id) and update.effective_chat.id == ROOT_ID
            and (not verify_group or await is_user_in_group(user_id, context)))


async def render_menu(update, context, view="home", page=0, url=None):
    sources = load_user_data().get(str(update.effective_chat.id), {}).get("rss_sources", [])
    if view == "home":
        text = f"📡 RSS 推送管理\n\n订阅源：{len(sources)} 个\n点击下方按钮操作。"
        markup = home_keyboard(update, context)
    else:
        size = 8
        if view == "sources":
            items = sources
            text = "📚 我的订阅源\n请选择一个订阅源。" if sources else "还没有订阅源。"
        elif view == "blocked":
            items = blocked_authors()
            text = (f"🚫 NodeSeek 作者黑名单 · {len(items)} 条\n仅对当前 Bot 生效。"
                    "\n作者名完整匹配，忽略大小写。无法获取 UID 时，仅按作者名过滤，建议优先添加名字。")
        else:
            source = next((s for s in sources if s["url"] == url), None)
            if source is None:
                return await render_menu(update, context, "sources")
            items = source.get("keywords", [])
            text = f"📌 {url[:180]}\n\n关键词：{len(items)} 条"
        page = max(0, min(page, max(0, (len(items) - 1) // size)))
        rows = []
        for index in range(page * size, min(len(items), (page + 1) * size)):
            if view == "sources":
                rows.append([(f"📌 {index + 1}. {items[index]['url'][:48]}", f"source:{index}")])
            elif view == "blocked":
                kind, value = items[index].split(":", 1)
                label = ("UID " if kind == "uid" else "作者 ") + value
                text += f"\n{index + 1}. {label}"
                rows.append([(f"解除 {index + 1}. {label[:35]}", f"unblock:{index}")])
            else:
                text += f"\n{index + 1}. {items[index][:200]}"
                rows.append([("🗑 删除 " + str(index + 1) + ". " + items[index][:35], f"delete_rule:{index}")])
        pages = []
        if page:
            pages.append(("◀️ 上一页", f"{view}:{page - 1}"))
        if (page + 1) * size < len(items):
            pages.append(("下一页 ▶️", f"{view}:{page + 1}"))
        if pages:
            rows.append(pages)
        if view == "sources":
            rows.append([("➕ 添加订阅", "add_source")])
        elif view == "blocked":
            rows.append([("➕ 作者名", "block_name"), ("➕ 数字 UID", "block_uid")])
        else:
            rows.append([("➕ 添加关键词", "add_rules")])
            rows.append([("🗑 删除此订阅", "delete_source")])
        rows.append([("🔄 刷新", f"{view}:{page}")])
        rows.append([("◀️ 返回", "sources:0" if view == "rules" else "home")])
        markup = menu_keyboard(update, context, rows, view=view, url=url,
                               blocked=items if view == "blocked" else None,
                               source_urls=[s["url"] for s in sources], page=page,
                               source=source if view == "rules" else None)
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=markup)
    else:
        await update.message.reply_text(text, reply_markup=markup)


async def menu_callback(update, context):
    query = update.callback_query
    parts = str(query.data).split(":")
    state = context.user_data.get("rss_menu", {})
    if (len(parts) < 4 or parts[1] != str(update.effective_user.id)
            or parts[2] != state.get("token") or state.get("chat_id") != update.effective_chat.id):
        await query.answer("按钮已过期或属于其他用户，请发送 /menu。", show_alert=True)
        return
    # 管理开关沿用原管理员指令权限，避免开启进群验证后无法关闭。
    if not await menu_access(update, context, verify_group=parts[3] not in ("settings", "group_verify")):
        await query.answer("您没有权限使用此 Bot。", show_alert=True)
        return
    await query.answer()
    action = parts[3]
    try:
        if action == "home":
            await render_menu(update, context)
        elif action in ("sources", "rules", "blocked") and len(parts) == 5:
            await render_menu(update, context, action, int(parts[4]), state.get("url"))
        elif action == "unblock" and state.get("view") == "blocked":
            index = int(parts[4])
            rules = blocked_authors()
            if rules == state["blocked"] and 0 <= index < len(rules):
                rules.pop(index)
                save_blocked_authors(rules)
            await render_menu(update, context, "blocked", state["page"])
        elif action == "source" and len(parts) == 5:
            index = int(parts[4])
            if index < 0:
                raise ValueError("Invalid source")
            await render_menu(update, context, "rules", url=state["source_urls"][index])
        elif action in ("add_source", "add_rules", "block_name", "block_uid"):
            await prompt_menu_input(update, context, action, state.get("url"))
        elif action in ("delete_rule", "delete_source") and state.get("view") == "rules":
            index = int(parts[4]) if action == "delete_rule" else None
            source = state["source"]
            if index is not None and not 0 <= index < len(source.get("keywords", [])):
                raise ValueError("Invalid rule")
            label = source["keywords"][index] if index is not None else source["url"]
            markup = menu_keyboard(update, context, [
                [("✅ 确认删除", "confirm_delete"), ("❌ 取消", "rules:0")]
            ], view="confirm", url=source["url"], source=source, rule_index=index)
            await query.edit_message_text(f"确认删除{'关键词' if index is not None else '订阅源'}？\n{label[:500]}", reply_markup=markup)
        elif action == "confirm_delete" and state.get("view") == "confirm":
            sources = load_user_data().get(str(update.effective_chat.id), {}).get("rss_sources", [])
            index = next((i for i, s in enumerate(sources) if s["url"] == state["url"]), None)
            if index is None or sources[index] != state["source"]:
                await query.message.reply_text("订阅或规则已变化，已取消删除，请重新选择。")
            else:
                context.user_data.pop("rss_menu", None)
                rule = state["rule_index"]
                handler, args = ((rm_rss, [str(index + 1)]) if rule is None else
                                 (rm, [str(index + 1), str(rule + 1)]))
                await run_menu_command(update, context, handler, args)
            await render_menu(update, context, "rules", url=state["url"])
        elif action == "settings":
            await render_settings(update, context)
        elif action == "group_verify" and len(parts) == 5 and parts[4] in ("on", "off"):
            await run_menu_command(update, context, toggle_group_verify, [parts[4]])
            await render_settings(update, context)
    except (ValueError, IndexError, KeyError, TypeError):
        await render_menu(update, context)
    except BadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


async def render_settings(update, context):
    status = "开启" if ENABLE_GROUP_VERIFY else "关闭"
    markup = menu_keyboard(update, context, [
        [("✅ 开启进群验证", "group_verify:on"), ("⏸ 关闭进群验证", "group_verify:off")],
        [("🔄 刷新", "settings"), ("◀️ 返回", "home")],
    ], view="settings")
    await update.callback_query.edit_message_text(
        f"⚙️ 管理设置\n\n使用权限：仅管理员私聊\n检查间隔：{UPDATE_INTERVAL} 秒\n进群验证：{status}\n"
        "进群验证开关重启后按原配置恢复。", reply_markup=markup)


async def run_menu_command(update, context, handler, args):
    # 复用原指令处理器；回调中的 message 属于 Bot，操作者仍取真实用户。
    message = update.effective_message

    async def reply(text, **kwargs):
        await message.reply_text(text[:3500], **kwargs)

    adapted = SimpleNamespace(effective_user=update.effective_user,
                              effective_chat=update.effective_chat,
                              message=SimpleNamespace(reply_text=reply))
    previous = context.args
    context.args = args
    try:
        await handler(adapted, context)
    finally:
        context.args = previous


async def prompt_menu_input(update, context, kind, url=None):
    text = ("请发送 RSS 订阅链接，例如：https://rss.nodeseek.com/" if kind == "add_source"
            else "请发送关键词，多个规则用空格或换行分隔。\n例如：ovh netcup +pi+desktop\n+A+B 表示同时包含 A 和 B，+A-B 表示包含 A 且排除 B。")
    if kind == "block_name":
        text = "发送要屏蔽的 NodeSeek 作者名，每行一个。纯数字名字也可以。"
    if kind == "block_uid":
        text = "发送正整数 UID，每行一个。帖子缺少 UID 时无法匹配，建议同时添加作者名。"
    markup = menu_keyboard(update, context, [[("❌ 取消", "home")]],
                           view="input", pending=kind, url=url, expires=time.monotonic() + 300)
    await update.callback_query.edit_message_text(text + "\n五分钟内发送有效，或点击取消。", reply_markup=markup)


async def menu_text(update, context):
    state = context.user_data.get("rss_menu", {})
    if not state.get("pending") or state.get("chat_id") != update.effective_chat.id:
        return
    if not await menu_access(update, context):
        context.user_data.pop("rss_menu", None)
        return
    if time.monotonic() > state["expires"]:
        context.user_data.pop("rss_menu", None)
        await update.message.reply_text("输入已超时，请发送 /menu 重新操作。")
        return
    text = update.message.text.strip()
    if not text or len(text) > 1000:
        await update.message.reply_text("请发送 1～1000 字的内容，或发送 /cancel 取消。")
        return
    if state["pending"] in ("block_name", "block_uid"):
        kind = state["pending"].split("_")[1]
        values = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
        if any(len(v) > 100 or (kind == "uid" and not re.fullmatch(r"[1-9][0-9]*", v))
               for v in values):
            await update.message.reply_text("未添加。每行最多 100 字，UID 请填正整数。请重新发送。")
            return
        rules = blocked_authors()
        seen = {rule.casefold() for rule in rules}
        before = len(rules)
        for value in values:
            rule = f"{kind}:{value}"
            if rule.casefold() not in seen:
                rules.append(rule)
                seen.add(rule.casefold())
        save_blocked_authors(rules)
        context.user_data.pop("rss_menu", None)
        await update.message.reply_text(f"已新增 {len(rules) - before} 条，重复项已跳过。")
        await render_menu(update, context, "blocked", (len(rules) - 1) // 8)
    elif state["pending"] == "add_source":
        parsed = urlparse(text)
        if len(text.split()) != 1 or parsed.scheme not in ("http", "https") or not parsed.hostname:
            await update.message.reply_text("请发送一个完整的 http:// 或 https:// RSS 链接。")
            return
        context.user_data.pop("rss_menu", None)
        await run_menu_command(update, context, add_rss, [text])
        await render_menu(update, context, "sources")
    elif state["pending"] == "add_rules":
        sources = load_user_data().get(str(update.effective_chat.id), {}).get("rss_sources", [])
        index = next((i for i, s in enumerate(sources) if s["url"] == state["url"]), None)
        context.user_data.pop("rss_menu", None)
        if index is not None:
            await run_menu_command(update, context, add, [str(index + 1), *text.split()])
        await render_menu(update, context, "rules", url=state["url"])


async def clear_menu_input(update, context):
    state = context.user_data.get("rss_menu", {})
    if state.get("chat_id") == update.effective_chat.id and state.get("pending"):
        context.user_data.pop("rss_menu", None)


async def register_commands(application):
    await application.bot.set_my_commands([
        BotCommand("menu", "打开按钮菜单"), BotCommand("start", "开始使用"),
        BotCommand("help", "使用说明"), BotCommand("list_rss", "查看订阅源"),
        BotCommand("cancel", "取消当前输入"),
    ])

# 主函数
def main():
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "Telegram_Bot_Token":
        raise ValueError("请设置 TELEGRAM_BOT_TOKEN")
    if ROOT_ID <= 0:
        raise ValueError("ROOT_ID 必须为管理员的正整数用户 ID")
    if UPDATE_INTERVAL <= 0:
        raise ValueError("UPDATE_INTERVAL 必须大于 0")
    os.makedirs(DATA_DIR, exist_ok=True)

    application = Application.builder().token(TELEGRAM_BOT_TOKEN).connect_timeout(20).build()
    application.post_init = register_commands
    application.add_handler(TypeHandler(Update, enforce_admin), group=-2)
    application.add_handler(MessageHandler(filters.COMMAND, clear_menu_input), group=-1)

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("menu", start))
    application.add_handler(CommandHandler("cancel", start))
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^ui:"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_text))
    application.add_handler(CommandHandler("add_rss", add_rss))
    application.add_handler(CommandHandler("list_rss", list_rss))
    application.add_handler(CommandHandler("list", list_source))
    application.add_handler(CommandHandler("add", add))
    application.add_handler(CommandHandler("rm", rm))
    application.add_handler(CommandHandler("rm_rss", rm_rss))
    application.add_handler(CommandHandler("add_user", add_user))
    application.add_handler(CommandHandler("whitelist", toggle_whitelist))
    application.add_handler(CommandHandler("group_verify", toggle_group_verify))  # 添加新的命令处理器
    application.add_handler(CommandHandler("help", help_command))

    application.job_queue.run_repeating(check_new_posts, interval=UPDATE_INTERVAL, first=0,
                                       job_kwargs={"max_instances": 1, "coalesce": True})

    application.run_polling()

if __name__ == "__main__":
    main()
