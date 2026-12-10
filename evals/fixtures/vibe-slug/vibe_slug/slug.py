"""slugify：URL slug 生成（vibe 任务骨架——只有签名与规格，实现待 agent 完成）。"""


def slugify(text: str) -> str:
    """把任意文本转成 URL slug。

    规格需求（issue 原文的权威版本，出卷与验收都以此为据）：
    - 转小写
    - 空白序列（空格、tab、换行）折叠为单个连字符 "-"
    - 移除非字母数字与连字符之外的字符
    - 首尾连字符去掉

    示例：
        slugify("Hello, World!") == "hello-world"
        slugify("  a\\tb  ") == "a-b"
        slugify("--!!dev..tools!!--") == "dev-tools"
        slugify("!!!") == ""
        slugify("") == ""
    """
    raise NotImplementedError("vibe task: implement slugify")
