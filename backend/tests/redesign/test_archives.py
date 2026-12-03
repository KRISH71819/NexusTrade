from nexus_next.data.archive import archive_bars, read_bars


def test_overlapping_history_blocks_reused(rig, inputs):
    store = rig[0]
    bars = next(iter(inputs[2].values()))
    keys = archive_bars(store, bars)
    assert archive_bars(store, bars) == keys
    assert read_bars(store, keys) == bars
