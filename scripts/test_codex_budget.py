import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

import pytest

import codex_budget
import claude_product_owner
import thread_tick


class CodexWeeklyBudgetTests(unittest.TestCase):
    def event(self, primary: dict, secondary: dict | None = None) -> str:
        return json.dumps({
            "timestamp": "2026-08-14T22:21:25.451Z",
            "payload": {"info": {}, "rate_limits": {
                "primary": primary,
                "secondary": secondary,
                "individual_limit": None,
            }},
        })

    def test_reads_only_the_explicit_seven_day_window(self):
        line = self.event(
            {"used_percent": 12, "window_minutes": 300, "resets_at": 1_787_196_742},
            {"used_percent": 19, "window_minutes": 10_080,
             "resets_at": 1_787_196_742},
        )
        state = codex_budget.weekly_snapshot(line, "/tmp/rollout.jsonl")
        self.assertEqual(state["remaining_percent"], 81.0)
        self.assertEqual(state["window_minutes"], 10_080)
        self.assertEqual(state["observed_at"], "2026-08-14T22:21:25.451Z")

    def test_a_five_hour_window_is_not_a_weekly_observation(self):
        line = self.event({
            "used_percent": 12, "window_minutes": 300, "resets_at": 1_787_196_742,
        })
        self.assertIsNone(codex_budget.weekly_snapshot(line, "/tmp/rollout.jsonl"))

    def test_real_rollout_shape_reaches_the_router_as_a_current_weekly_value(self):
        now = datetime.now(timezone.utc)
        line = json.dumps({
            "timestamp": now.isoformat().replace("+00:00", "Z"),
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"input_tokens": 599_068}},
                "rate_limits": {
                    "limit_id": "codex",
                    "primary": {"used_percent": 19.0, "window_minutes": 10_080,
                                "resets_at": int(now.timestamp()) + 5 * 86_400},
                    "secondary": None,
                    "individual_limit": None,
                },
            },
        })
        snapshot = codex_budget.weekly_snapshot(
            line, "/tmp/rollout-2026-08-15.jsonl")
        self.assertEqual(claude_product_owner.codex_weekly_remaining(snapshot), 81.0)

    def test_expired_snapshot_is_unknown_and_does_not_block_heavy_work(self):
        line = self.event({
            "used_percent": 98, "window_minutes": 10_080, "resets_at": 1,
        })
        output = io.StringIO()
        with (mock.patch("codex_budget.glob.glob", return_value=["/tmp/rollout.jsonl"]),
              mock.patch("builtins.open", mock.mock_open(read_data=line)),
              mock.patch.object(sys, "argv", ["codex_budget.py"]),
              redirect_stdout(output)):
            result = codex_budget.main()

        self.assertEqual(result, 0)
        self.assertEqual(
            output.getvalue(),
            "бюджет Codex неизвестен: снимков rate_limits в сессиях нет "
            "или последнее наблюдение устарело\n",
        )

    def test_fresh_snapshot_keeps_text_threshold_and_one_percent_stop(self):
        reset = int(datetime.now(timezone.utc).timestamp()) + 5 * 86_400
        line = self.event({
            "used_percent": 99, "window_minutes": 10_080, "resets_at": reset,
        })
        output = io.StringIO()
        with (mock.patch("codex_budget.glob.glob", return_value=["/tmp/rollout.jsonl"]),
              mock.patch("builtins.open", mock.mock_open(read_data=line)),
              mock.patch.object(
                  sys, "argv", ["codex_budget.py", "--heavy-threshold", "99"]),
              redirect_stdout(output)):
            result = codex_budget.main()

        self.assertEqual(result, 1)
        self.assertEqual(
            output.getvalue(),
            "Codex: израсходовано 99.0% недельного окна, осталось 1.0%, "
            f"сброс {datetime.fromtimestamp(reset, timezone.utc).isoformat(timespec='minutes')} "
            "(через 5.0 дн) — НЕ запускать тяжёлое на Codex\n",
        )


@pytest.mark.parametrize(
    "used, seconds_left, window_minutes, override, allowed",
    [
        (82, 3 * 86400, 10_080, None, True),
        (94.99, 21_600, 10_080, None, True),
        (95, 21_601, 10_080, None, True),
        (95, 21_600, 10_080, None, True),
        (95, 21_599, 10_080, None, True),
        (99, 21_601, 10_080, None, True),
        (99, 21_599, 10_080, None, True),
        (100, 21_601, 10_080, None, True),
        (100, 21_599, 10_080, None, True),
        (100, 1, 10_080, None, True),
        (100, 0, 10_080, None, None),
        (100, -1, 10_080, None, None),
        (100, 21_599, 300, None, None),
        (None, 21_599, 10_080, None, None),
        (98, 21_599, 10_080, 98, False),
        (95, 21_600, 10_080, 96, True),
        (100, 0, 10_080, 80, None),
    ],
)
def test_cli_and_idle_reason_agree_on_the_same_window(
    tmp_path, monkeypatch, capsys, used, seconds_left, window_minutes, override, allowed
):
    now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(codex_budget, "datetime", mock.Mock(wraps=datetime, now=lambda tz: now))
    monkeypatch.setattr(codex_budget, "SESSIONS", str(tmp_path))
    monkeypatch.setattr(thread_tick, "CODEX_HEAVY_PERCENT", override)
    if used is not None:
        day = tmp_path / "2026" / "12" / "17"
        day.mkdir(parents=True)
        event = {
            # Observation time and decision time are separate.
            "timestamp": "2026-12-17T12:00:00Z",
            "payload": {"rate_limits": {
                "primary": {"used_percent": used, "window_minutes": window_minutes,
                            "resets_at": int(now.timestamp()) + seconds_left},
                "secondary": {"used_percent": 100, "window_minutes": 300,
                              "resets_at": int(now.timestamp()) + 600},
            }},
        }
        (day / "rollout.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")

    args = ["codex_budget.py"]
    if override is not None:
        args += ["--heavy-threshold", str(override)]
    reset_epoch = now.timestamp() + seconds_left
    reset_at = datetime.fromtimestamp(reset_epoch, timezone.utc).isoformat(timespec="minutes")
    for output_format in ("text", "json"):
        monkeypatch.setattr(sys, "argv", args + ["--format", output_format])
        assert codex_budget.main() == int(allowed is False)
        output = capsys.readouterr().out
        if allowed is None:
            assert output.startswith("бюджет Codex неизвестен:")
        elif output_format == "json":
            result = json.loads(output)
            assert result["heavy_work_allowed"] is allowed
            assert result["used_percent"] == used
            assert result["remaining_percent"] == round(100 - used, 1)
            assert result["window_minutes"] == 10_080
            assert result["resets_at_epoch"] == reset_epoch
            assert result["resets_at"] == reset_at
        else:
            remaining = round(100 - float(used), 1)
            assert f"израсходовано {float(used)}% недельного окна, осталось {remaining}%" in output
            assert f"сброс {reset_at}" in output
            assert output.endswith(" — можно\n" if allowed else " — НЕ запускать тяжёлое на Codex\n")

    report = {
        "live_runs": [], "waiting_user": [], "can_pick_up": [{"id": 1}],
        "ready_to_start": [], "decided_not_done": [],
    }
    reasons = thread_tick.idle_reasons(report, {})
    assert [reason["code"] for reason in reasons] == [
        "codex_budget" if allowed is False else "none_observed"
    ]
    if allowed is False:
        assert reasons[0]["text"].startswith("тяжёлая работа на Codex приостановлена:")
        assert f"{float(used)}%" in reasons[0]["text"]
        assert "проверяющ" not in reasons[0]["text"]
        assert "rate_limits" in reasons[0]["src"]


if __name__ == "__main__":
    unittest.main()
