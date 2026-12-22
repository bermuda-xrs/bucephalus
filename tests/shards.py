def parse(text: str) -> tuple[int, int]:
    k, _, n = text.partition("/")
    if not (k.isdigit() and n.isdigit() and 1 <= int(k) <= int(n)):
        raise ValueError(f"--shard wants K/N with 1 <= K <= N, not {text!r}")
    return int(k), int(n)


def split(items, k: int, n: int) -> tuple[list, list]:
    seen, keep, drop = {}, [], []
    for item in items:
        group = item.get_closest_marker("xdist_group")
        key = ("group", str(group.args or group.kwargs)) if group else ("test", item.nodeid)
        (keep if seen.setdefault(key, len(seen)) % n == k - 1 else drop).append(item)
    return keep, drop
