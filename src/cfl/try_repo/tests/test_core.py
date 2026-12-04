import pytest
from splitbill import split_bill, with_tip


def test_an_even_split():
    assert split_bill(9000, 3) == [3000, 3000, 3000]


def test_tip_is_added_and_rounded():
    assert with_tip(10000, 15) == 11500
    assert with_tip(999, 12.5) == 1124


def test_nobody_pays_is_an_error():
    with pytest.raises(ValueError):
        split_bill(1000, 0)
