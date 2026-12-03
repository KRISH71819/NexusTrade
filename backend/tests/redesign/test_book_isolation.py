def test_paper_and_weekly_are_isolated(rig):
    store, worker, tick, now = rig
    tick()
    tick(1)
    worker.control("paper", "stopped", now)
    shadow = tick(2, name="weekly")
    assert shadow["cash"] == shadow["initial"] and shadow["orders"]
    assert store.read("paper")[1]["control"] == "stopped"
    assert store.read("weekly")[1]["control"] == "normal"
    assert store.read("live") == (0, None)
