import pytest
from sinnix_runtime import quota


def limits(claude: float | None, codex: float | None = None) -> dict[str, object]:
    value: dict[str, object] = {}
    if claude is not None:
        value["claude"] = {
            "seven_day_percent": claude,
            "seven_day_resets_at": "2026-03-05T06:00:00+00:00",
            "five_hour_percent": 99.0,
        }
    else:
        value["claude"] = {"error": "RuntimeError: token expired"}
    if codex is not None:
        value["codex"] = {
            "windows": [
                {"window_minutes": 300, "used_percent": 99.0, "resets_at": "x"},
                {
                    "window_minutes": 10080,
                    "used_percent": codex,
                    "resets_at": "2026-03-04T06:00:00+00:00",
                },
            ]
        }
    return value


def test_discretionary_work_waits_at_the_weekly_threshold_only() -> None:
    """Breaks if the five-hour window, or another provider's usage, makes
    work wait when the weekly window of the gating provider is below."""
    below = quota.verdict(limits(84.0, 99.0))
    at = quota.verdict(limits(85.0, 10.0))

    assert below["ok"] is True and "below the 85% threshold" in below["reason"]
    assert at["ok"] is False
    assert at["resets_at"] == "2026-03-05T06:00:00+00:00"
    assert "Claude weekly usage 85%" in at["reason"]


def test_any_provider_waits_for_the_last_reset_and_unknown_is_not_a_wait() -> None:
    both = quota.verdict(limits(90.0, 95.0), provider="any")
    unknown = quota.verdict(limits(None))

    assert both["ok"] is False and both["resets_at"] == "2026-03-05T06:00:00+00:00"
    assert unknown["ok"] is None and "token expired" in unknown["reason"]
    assert quota.verdict(limits(None, 20.0), provider="any")["ok"] is True


def test_quota_command_exit_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(quota, "read_limits", lambda: limits(91.0))
    assert quota.main(["ok", "--for", "discretionary"]) == quota.EXIT_WAIT
    assert capsys.readouterr().out.startswith("wait: Claude weekly usage 91%")
    assert quota.main(["ok", "--for", "discretionary", "--threshold", "95"]) == 0
    monkeypatch.setattr(quota, "read_limits", lambda: limits(None))
    assert quota.main(["ok", "--for", "discretionary"]) == quota.EXIT_UNKNOWN
