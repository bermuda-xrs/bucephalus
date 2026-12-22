from types import SimpleNamespace

import pytest

from shards import parse, split


def _item(i):
    group = SimpleNamespace(args=("build",), kwargs={}) if i in (3, 17, 40) else None
    return SimpleNamespace(nodeid=f"t{i}", get_closest_marker=lambda name: group)


@pytest.mark.parametrize("n", [1, 2, 4, 7])
def test_every_test_runs_in_exactly_one_shard(n):
    items = [_item(i) for i in range(101)]
    ran = [x.nodeid for k in range(1, n + 1) for x in split(items, k, n)[0]]
    assert sorted(ran) == sorted(i.nodeid for i in items)


def test_a_group_stays_in_one_shard():
    items = [_item(i) for i in range(101)]
    homes = {k for k in range(1, 5) for x in split(items, k, 4)[0] if x.nodeid in ("t3", "t17", "t40")}
    assert len(homes) == 1


@pytest.mark.parametrize("bad", ["", "0/4", "5/4", "1", "a/b", "1/0"])
def test_a_wrong_shard_is_refused(bad):
    with pytest.raises(ValueError):
        parse(bad)
