"""Light normalisation: values that mean the same compare equal, and values that don't stay apart."""
from verilays.lookback.normalize import same


def test_a_leading_zero_that_matters_keeps_two_phone_numbers_apart():
    assert same("0501234567", "501234567")[0] is False
    assert same("007", 7)[0] is False


def test_a_leading_zero_is_still_kept_when_both_sides_have_it():
    assert same(" 0501234567", "0501234567")[0] is True


def test_zero_and_decimals_below_one_are_still_numbers():
    assert same("0", 0)[0] is True
    assert same("0.5", 0.5)[0] is True
    assert same("4", 4.0)[0] is True
