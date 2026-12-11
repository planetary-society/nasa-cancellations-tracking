from datetime import date

from nasatrack.mirror import _pop_reduction


def test_pre_window_cut_and_later_activity_do_not_qualify():
    # 80NSSC22K1206's 2022 reduction survived its later modifications.
    history = [
        ("2022-07-18", "0", "0", "2026-08-28"),
        ("2022-08-30", "1", "1", "2025-08-28"),
        ("2025-07-10", "2", "2", "2025-08-28"),
    ]
    assert _pop_reduction(history) is None
    # A small additional reduction cannot bring the old cut into the window.
    assert _pop_reduction([*history, ("2025-07-12", "3", "3", "2025-08-25")]) is None


def test_in_window_cuts_accumulate_and_the_last_shortening_is_dated():
    # After the pre-window cut, two in-window cuts of less than 90 days each
    # stand even after a partial extension. A late admin mod repeats the date.
    history = [
        ("2023-01-01", "0", "a", "2030-12-31"),
        ("2024-12-10", "1", "b", "2026-12-31"),
        ("2025-01-20", "9", "grant_9", "2026-10-31"),
        ("2025-01-20", "10", "grant_10", "2026-08-31"),
        ("2025-02-03", "11", "c", "2026-09-01"),
        ("2025-12-11", "12", "d", "2026-09-01"),
    ]
    assert _pop_reduction(history[::-1]) == (
        date(2030, 12, 31),
        date(2026, 12, 31),
        date(2026, 9, 1),
        121,
        date(2025, 1, 20),
    )


def test_same_day_mod_order_controls_the_standing_end():
    history = [
        ("2025-02-01", "1", "grant_1", "2026-01-01"),
        ("2025-02-10", "10", "grant_10", "2026-12-31"),
        ("2025-02-10", "9", "grant_9", "2026-01-01"),
    ]
    assert _pop_reduction(history) is None
