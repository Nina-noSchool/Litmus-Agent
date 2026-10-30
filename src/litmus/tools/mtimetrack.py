"""mtime 防护（T1.4，自 ccfs ch7 移植）——写路径的编辑竞态保护。

场景：agent 读过 fib.py，转头用户（或另一个进程）在盘上改了它；
agent 还拿着旧内容发起 edit——old_string 可能已经不在，或者更糟：
恰好还在，但改到了别人已改过的上下文上（丢失更新）。

防线：read 时登记 (路径 → mtime_ns) 基线；edit/write 动手前核对——
盘上 mtime 与基线不符 = 文件在读之后被人动过 → 拒绝这次编辑，
让模型重读再改。拒绝是文本不是异常，循环不死（全引擎铁则）。
与 T4.5 stale 互补：那个管读路径失效，这个管写路径竞态。

边界（声明式，不装管）：
- 没读过就写 → 无基线，放行（上游语义保留；防线只护"能证明的竞态"）；
- bash 对文件的改动不经过这里（与 checkpoints 同一条声明边界）；
- mtime 是廉价信号：touch 未改内容也会触发拒绝——误报的代价是
  一次重读，漏报的代价是丢失更新，两边不对称，取防漏报。

并发说明：登记簿是模块级 dict——并行读线程各自写入不同键，dict
单键操作在 GIL 下原子；写路径全部在 FILE_MUTATION_LOCK 内，无竞争。
登记簿随进程存活（会话级），与 _changed_files 同款生命周期。
"""

import os

# 基线登记簿：resolve 后的路径字符串 → 读到该内容时的 st_mtime_ns
_seen: dict[str, int] = {}


# _key: 统一路径键（调用方已 resolve，这里只做字符串化）
def _key(path) -> str:
    return str(path)


# record: 读成功后登记基线（stat 在读内容之后取，尽量贴近所返回的内容）
def record(path) -> None:
    _seen[_key(path)] = os.stat(path).st_mtime_ns


# check: 写前核对。None = 放行；字符串 = 拒绝理由（模型可见，英文）
def check(path) -> str | None:
    key = _key(path)
    if key not in _seen:
        return None  # 无基线不设防：没读过就写是上游既有语义
    if os.stat(path).st_mtime_ns != _seen[key]:
        return (
            f"Error: {key} has been modified on disk since it was last read "
            f"(mtime mismatch). Re-read the file and re-apply the edit on "
            f"the current contents."
        )
    return None


# refresh: 写成功后更新基线——agent 自己的写不算"别人动过"
def refresh(path) -> None:
    record(path)


# reset: 清空登记簿（测试隔离用；生产会话不调用）
def reset() -> None:
    _seen.clear()
