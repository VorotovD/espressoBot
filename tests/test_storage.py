import storage


def test_profile_update_merges_and_keeps_other_fields():
    storage.update_profile(1, {"roast": "light", "dose": 18, "preinfusion_on": True, "water": 7, "pause": 7})
    storage.update_profile(1, {"basket": 18, "grind": "12"})
    storage.update_profile(1, {"dose": 20})

    profile = storage.get_profile(1)
    assert profile["roast"] == "light"
    assert profile["dose"] == 20
    assert profile["basket"] == 18
    assert profile["grind"] == "12"
    assert profile["preinfusion_on"] is True
    assert profile["water"] == 7.0


def test_profile_ignores_none_and_can_be_cleared():
    storage.update_profile(1, {"roast": "dark", "preinfusion_on": False})
    storage.update_profile(1, {"roast": None, "dose": 18})
    profile = storage.get_profile(1)
    assert profile["roast"] == "dark"
    assert profile["preinfusion_on"] is False
    assert profile["dose"] == 18

    storage.clear_profile(1)
    assert storage.get_profile(1) is None


def test_shots_are_ordered_and_isolated_per_user():
    storage.add_shot(1, {"dose": 18, "yield": 36, "taste": "sour", "preinfusion_on": False}, "advice-1")
    storage.add_shot(1, {"dose": 18, "yield": 38, "taste": "balanced"}, "advice-2")
    storage.add_shot(2, {"dose": 20, "yield": 40, "taste": "bitter"}, "advice-other")

    last = storage.get_last_shot(1)
    assert last["yield"] == 38.0
    assert last["taste"] == "balanced"
    assert last["advice"] == "advice-2"
    assert last["preinfusion_on"] is None

    first = storage.get_shots(1)[-1]
    assert first["yield"] == 36.0
    assert first["preinfusion_on"] is False

    assert storage.get_last_shot(2)["dose"] == 20.0
    assert storage.get_last_shot(999) is None
