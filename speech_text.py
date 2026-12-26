"""朗读前的轻量 Markdown 处理，不改写原消息。"""

import re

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
_FORMAT = re.compile(
    r"(?<!\w)(\*\*?|__?|~~)(?=\S)([^\n]+?)(?<!\s)\1(?!\w)"
    r"|(?<![\d*])(\*\*?|~~)(?=\S)([^\n]+?)(?<!\s)\3(?![\d*])"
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
