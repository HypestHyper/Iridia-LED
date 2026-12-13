from iridia.calibration import normalize, valid_name


def test_normalize_wraps_hues():
    prof, err = normalize({"anchors": [[120, "00FF00"], [240, "#0000ff"]]})
    assert err is None
    assert prof["anchors"][0] == [0, "0000ff"]
    assert prof["anchors"][-1] == [360, "0000ff"]


def test_normalize_rejects_bad_input():
    assert normalize([])[0] is None
    assert normalize({"anchors": [[0, "ff0000"]]})[0] is None
    assert normalize({"anchors": [[0, "ff0000"], [0, "00ff00"]]})[0] is None
    assert normalize({"anchors": [[0, "ff0000"], [400, "00ff00"]]})[0] is None
    assert normalize({"anchors": [[0, "ff0000"], [120, "00ff00"]], "grey": "nope"})[0] is None


def test_normalize_clamps_numbers():
    prof, _ = normalize({"anchors": [[0, "ff0000"], [120, "00ff00"]], "sat_exponent": 99})
    assert prof["sat_exponent"] == 3.0


def test_valid_name():
    assert valid_name("My strip (v2)")
    assert not valid_name("")
    assert not valid_name("../escape")


def test_balance_off_by_default_and_changes_nothing():
    from iridia.calibration import DEFAULT_PROFILE, NEUTRAL_PROFILE, Profile
    ws = Profile(DEFAULT_PROFILE)
    assert [ws.picker_to_led(h, s, v) for h, s, v in ((0, 1, 1), (30, .5, 1), (120, .25, .8), (240, .3, 1), (300, .75, .5), (200, 0, 1))] \
        == ["ff0000", "fe734a", "65bc5d", "6077c6", "7f1569", "793913"]
    nt = Profile(NEUTRAL_PROFILE)
    assert [nt.picker_to_led(h, s, v) for h, s, v in ((0, 1, 1), (30, .5, 1), (120, .25, .8), (240, .3, 1), (300, .75, .5), (200, 0, 1))] \
        == ["ff0000", "ffbf80", "9ecc9e", "b7b7ff", "802080", "ffffff"]
    assert "balance_gamma" not in normalize(dict(DEFAULT_PROFILE))[0]


def test_balance_gamma_validation():
    from iridia.calibration import NEUTRAL_PROFILE
    assert normalize(dict(NEUTRAL_PROFILE, balance_gamma=2.2))[0]["balance_gamma"] == 2.2
    assert normalize(dict(NEUTRAL_PROFILE, balance_gamma=99))[0]["balance_gamma"] == 4.0
    for bad in (-1, 0, "2.2", True, None):
        assert "balance_gamma" not in normalize(dict(NEUTRAL_PROFILE, balance_gamma=bad))[0]


def test_balance_model_follows_the_calibrated_grey():
    from iridia.calibration import NEUTRAL_PROFILE, Profile
    p = Profile(dict(NEUTRAL_PROFILE, grey="ffec72", balance_gamma=2.2))
    assert p.picker_to_led(0, 1, 1) == "ff0000" and p.picker_to_led(120, 1, 1) == "00ff00"
    assert p.picker_to_led(240, 1, 1) == "0000ff" and p.picker_to_led(77, 0, 1) == "ffec72"
    assert p.picker_to_led(0, 1, 0) == "000000" and p.picker_to_led(0, 1, 0.5) == "800000"
    pale = p.picker_to_led(240, .25, 1)                     # a pale blue: the warm white, a little bluer
    assert pale[:2] == "ff" and 0x72 < int(pale[4:], 16) < 0xff
