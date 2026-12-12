import pytest

from divanarr.web.text import fmt_duration, fmt_rating, fold


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("Amélie", "amelie"), ("  MÁTRIX ", "  matrix "), ("Straße", "strasse"), ("Ça va", "ca va")],
)
def test_fold_strips_accents_and_case(raw: str, expected: str) -> None:
    assert fold(raw) == expected


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [(None, ""), (0, ""), (52, "52\u00a0m"), (112, "1\u00a0h\u00a052\u00a0m"), (120, "2\u00a0h"), (370, "6\u00a0h\u00a010\u00a0m")],
)
def test_fmt_duration(minutes: int | None, expected: str) -> None:
    assert fmt_duration(minutes) == expected


def test_fmt_rating_one_decimal() -> None:
    assert fmt_rating(7.46) == "7.5"
    assert fmt_rating(8) == "8.0"
    assert fmt_rating(None) == ""
