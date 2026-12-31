"""朗读前的轻量 Markdown 处理，不改写原消息。"""

import re

# 文本形式的 @：@123456（QQ 号）、AstrBot 的 [At:123456]、OneBot 的 [CQ:at,qq=123456]。
# 前面不能紧跟字母数字或 . / : 等，避免误伤邮箱（a@b.com）和链接（/@user）。
# 不匹配 "@昵称"：昵称没有固定边界，容易把 "@了@了" 这类正常句子误判成艾特。
AT_TEXT = re.compile(
    r"\[At:[^\]]*\]"
    r"|\[CQ:at,[^\]]*\]"
    r"|(?<![A-Za-z0-9_.\-/+%:])[@＠]\d{5,12}(?!\d)",
    re.IGNORECASE,
)

FENCE = re.compile(r"(?P<mark>`{3,}|~{3,}).*?(?:(?P=mark)|\Z)", re.S)
# 允许 URL 中有成对括号和中文路径。域名后直接接中文正文时不将正文吞掉。
_URL_HEAD = re.compile(r"^(?:https?://|ftp://|www\.)", re.I)
URL = re.compile(
    r"(?:https?://|ftp://|www\.)[A-Za-z0-9._~:@%+-]+"
    r"(?:[/?#][^\s<>\"`\[\]，。！？、；：‘’“”【】（）]*)?", re.I
)
_LINK = re.compile(
    r"(?P<image>!)?\[(?P<title>[^\]\n]*)\]\(\s*"
    r"(?:<(?P<angle>[^>\n]+)>|(?P<target>(?:[^\s()]|\([^()\s]*\))*))"
    r"""(?:\s+["'][^\n]*?["'])?\s*\)"""
)
# 仅移除有边界的格式标记，避免把 C#、1~2、2*3 或 >= 变成别的内容。
_PREFIX = re.compile(r"^[ \t]{0,3}(?:#{1,6}|>|\*)[ \t]+", re.M)
# 星号允许紧邻中文。避免在 **今天**很开心 中回退成单星号匹配。
_FORMAT = re.compile(
    r"(?<![\d*])(\*\*|\*(?!\*)|~~)(?=\S)([^\n]+?)(?<!\s)\1(?![\d*])"
    r"|(?<!\w)(__?)(?=\S)([^\n]+?)(?<!\s)\3(?!\w)"
)
INLINE = re.compile(r"(`+)([^`\n]+)\1")


def extract_links(text: str, filter_url: bool):
    urls = []

    def replace(match):
        if match.group("link"):
            item = match
            target = item["angle"] or item["target"]
            if filter_url and _URL_HEAD.match(target):
                urls.append(target)
            return " " if item["image"] else item["title"]
        raw = match.group()
        url = raw.rstrip(".,;:!?")
        extra = max(0, url.count(")") - url.count("("))
        if extra and url.endswith(")"):
            url = url[:-min(extra, len(url) - len(url.rstrip(")")))]
        urls.append(url)
        return " " + raw[len(url):]

    pattern = _ALL_LINKS if filter_url else _MARKDOWN_LINKS
    return pattern.sub(replace, text), list(dict.fromkeys(urls))


_MARKDOWN_LINKS = re.compile(f"(?P<link>{_LINK.pattern})")
_ALL_LINKS = re.compile(f"(?P<link>{_LINK.pattern})|{URL.pattern}", re.I)


def clean_format(text: str) -> str:
    text = _PREFIX.sub("", text)
    text = _FORMAT.sub(lambda m: m[2] or m[4], text)
    return INLINE.sub(r"\2", text)


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+")
_SPACES = re.compile(r"\s+")


def prepare(raw: str, cfg) -> tuple:
    """把原文整理成适合朗读的文本。

    返回 (朗读文本, 提取到的链接, 原文是否含代码块, 正文里是否有文本形式的 @)。
    长度判断也基于朗读文本，所以很长的链接不会让短回复变成"长文本"。
    """
    text = raw

    text, count = FENCE.subn(" ", text)
    has_code = count > 0
    text, urls = extract_links(text, cfg.filter_url)

    # 先检测再过滤：检测结果交给上层决定要不要整条发文字
    has_at = bool(AT_TEXT.search(text))
    if cfg.strip_at_text:
        text = AT_TEXT.sub("", text)

    if cfg.cleanup_markdown:
        text = clean_format(text)
    if cfg.strip_emoji:
        text = _EMOJI.sub("", text)

    for pattern in cfg.patterns:
        text = pattern.sub("", text)

    text = _SPACES.sub(" ", text).strip()
    return text, urls, has_code, has_at


def reply_block(cfg, force, plain, urls, has_code, has_at):
    """聊天和面板共用的正文限制。plain 已去掉语音控制标记。"""
    if has_code and cfg.skip_if_code:
        return "含代码块，已设置跳过。"
    if not force:
        if cfg.skip_if_at and has_at:
            return "正文含 @，已设置跳过。"
        if urls and cfg.url_action == "send_text":
            return "含链接，已设置保留文字。"
    if not re.search(r"\w", plain):
        return "清理后没有可朗读的内容。"
    length = len(plain.strip())
    limit = cfg.od_max_chars if force else cfg.max_chars
    if limit > 0 and length > limit:
        return f"清理后 {length} 字，超过{'按需' if force else '普通回复'}上限 {limit} 字。"
    if not force and length < cfg.min_chars:
        return f"清理后 {length} 字，低于普通回复下限 {cfg.min_chars} 字。"
    return ""


if __name__ == "__main__":
    # WebUI 试用草稿时，让自定义过滤正则在可超时终止的进程中运行。
    import json
    import sys
    from types import SimpleNamespace

    raw, options, patterns = json.load(sys.stdin)
    options["patterns"] = [re.compile(pattern) for pattern in patterns]
    print(json.dumps(prepare(raw, SimpleNamespace(**options))))
