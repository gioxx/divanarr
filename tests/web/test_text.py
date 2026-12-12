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
    [(None, ""), (0, ""), (52, "52 m"), (112, "1 h 52 m"), (120, "2 h"), (370, "6 h 10 m")],
)
def test_fmt_duration(minutes: int | None, expected: str) -> None:
    assert fmt_duration(minutes) == expected


def test_fmt_rating_one_decimal() -> None:
    assert fmt_rating(7.46) == "7.5"
    assert fmt_rating(8) == "8.0"
    assert fmt_rating(None) == ""
