import json
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import claude_product_owner as router
import plain_russian
import thread_tick
from claude_product_owner import (
    CODEX_MODEL,
    STARTUP_PROMPT,
    Route,
    claude_command,
    codex_command,
    claude_weekly_remaining,
    codex_weekly_remaining,
    inspect_live,
    inspect_observation,
    model_limits,
    model_used_percentages,
    opus_used_percentages,
    select_model,
    select_route,
    shared_limits,
)


def observed_codex(remaining: float) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "used_percent": 100 - remaining,
        "remaining_percent": remaining,
        "window_minutes": 10_080,
        "window_days": 7.0,
        "observed_at": now.isoformat(),
        "resets_at_epoch": now.timestamp() + 3 * 86_400,
    }


class ProductOwnerModelRouterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        lock = mock.patch.object(router, "AUTH_REFRESH_LOCK",
                                 Path(temporary.name) / "claude-quota-refresh.lock")
        lock.start()
        self.addCleanup(lock.stop)
        patcher = mock.patch("claude_product_owner.codex_budget.latest",
                             return_value=observed_codex(81))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_interactive_owner_receives_no_code_first_order(self):
        self.assertIn("ничего не делать", STARTUP_PROMPT)
        self.assertIn("убрать или отключить", STARTUP_PROMPT)
        self.assertIn("настроить или переиспользовать", STARTUP_PROMPT)
        self.assertIn("минимально необходимый код", STARTUP_PROMPT)
        self.assertIn("Не превращай сводку в технический лог", STARTUP_PROMPT)

    def test_every_text_for_the_user_carries_the_same_language_rules(self):
        # 2026-08-23: «мне реально сложно читать, что ты пишешь… я трачу больше
        # времени и быстрее устаю, читая твои отчёты и ответы». Пользователь
        # назвал отчёты и ответы, а правила языка до этого стояли только в
        # контракте письма. Тест проверяет совпадение одного текста везде, а не
        # похожие слова в разных местах.
        import daily_standup
        import thread_tick

        rules = " ".join(plain_russian.RULES.split())
        packet = {"plan": "", "snapshots": {}, "threads": {}, "recent_letters": []}
        for name, text in (
            # Консоль открывается пустой и читает правила в загруженном AGENTS.
            ("консольный ответ", (router.HOME / "AGENTS.md").read_text(encoding="utf-8")),
            ("прежний старт с обзором", STARTUP_PROMPT),
            ("письмо", plain_russian.as_paragraph() + "\n\n" + thread_tick.verdict_block()),
            ("утренняя оперативка", plain_russian.as_paragraph() + "\n\n" + daily_standup.prompt(packet, "2026-08-24")),
        ):
            with self.subTest(path=name):
                self.assertIn(rules, " ".join(text.split()))

    def test_the_shared_rules_own_the_term_and_the_cause(self):
        """Правило о термине и о причине живёт здесь, а не в контракте письма.

        24 августа 2026 проверка прочла настоящий ответ продакта на письмо
        пользователя и нашла в нём `lifecycle`, `drop` и `idle` без перевода.
        Правило «ни одного внутреннего термина без расшифровки» тогда стояло
        только в `thread_tick.verdict_block()`, а ответ на письмо собирает
        почтовая дверь соседнего репозитория и до этого блока не доходит.
        Тест держит владельца: вернуть эти два правила в один промпт — значит
        снова оставить без них все остальные пути к человеку.
        """
        rules = " ".join(plain_russian.RULES.split())
        self.assertIn("Внутренние термины без расшифровки", rules)
        self.assertIn("Сначала вывод", rules)
        self.assertNotIn("Подлежащее", rules)

    def test_the_background_entry_carries_the_rules_for_prompts_built_elsewhere(self):
        """Ответ на письмо и ответ на просьбу из разговора промпта здесь не имеют.

        Их собирает почтовая дверь соседнего репозитория (`agent_prompt` и
        `wake_prompt` в `mail_product_owner.py`), а запускает она
        `claude_product_owner.py --entry print`. Перечислять такие пути по именам
        значит через круг пропустить следующий, поэтому правила висят на самом
        входе, а не на списке промптов.
        """
        rules = " ".join(plain_russian.RULES.split())
        command = claude_command("opus", "print", [])
        self.assertIn("--append-system-prompt", command)
        appended = command[command.index("--append-system-prompt") + 1]
        self.assertIn(rules, " ".join(appended.split()))
        # Интерактивная консоль системного приказа не получает: её правила стоят
        # в AGENTS.md, и они не должны уехать вторым экземпляром.
        self.assertNotIn("--append-system-prompt", claude_command("opus", "interactive", []))

    def test_the_codex_route_gets_the_same_rules_before_the_prompt(self):
        # У `codex exec` нет `--append-system-prompt`, промпт он читает со stdin.
        # Правила встают перед ним: контракт письма требует `ПОВОД` первой
        # строкой, и приказ, поставленный последним, вписал бы перед ним абзац.
        rules = " ".join(plain_russian.RULES.split())
        completed = mock.Mock(returncode=0, stdout="ПОВОД: польза\n", stderr="")
        with mock.patch.object(router.subprocess, "run", return_value=completed) as run, \
                mock.patch.object(router.sys, "stdin", StringIO("сам промпт")), \
                mock.patch.object(router, "inspect_observation",
                                  return_value=self.observation_forcing_codex()), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            router.main(["--entry", "print", "--force-codex"])
        sent = run.call_args.kwargs["input"]
        self.assertIn(rules, " ".join(sent.split()))
        self.assertTrue(sent.strip().endswith("сам промпт"))

    def observation_forcing_codex(self):
        return router.UsageObservation(
            route=Route("codex", CODEX_MODEL, "explicit_codex_pm_command"),
            usage=None, codex_budget=observed_codex(81), codex_error=None,
            attempted_at="2026-08-24T00:00:00+00:00", observed_at=None,
            authorization_recovery="not_attempted", error=None)

    def test_fable_is_the_default_and_opus_only_its_fallback(self):
        # The user moved the product owner to Fable on 2026-09-02, so a healthy
        # Opus no longer wins anything: only observed Fable exhaustion does.
        self.assertEqual(select_model({"seven_day_opus": {"utilization": 1}})[0], "fable")
        self.assertEqual(select_model({"seven_day_opus": {"utilization": 95.1}})[0], "fable")
        self.assertEqual(
            select_model({"limits": [
                {"percent": 100, "scope": {"model": {"display_name": "Fable"}}},
            ]})[0],
            "opus",
        )

    def test_background_entry_runs_on_opus_with_fable_as_its_fallback(self):
        # Variant B of 2026-09-23: ticks and goal sessions (--entry print) run
        # on Opus; the console keeps Fable. Each entry falls back only on an
        # explicitly reported exhaustion of its own primary model.
        self.assertEqual(select_model({}, "print"), ("opus", "no_opus_specific_limit"))
        self.assertEqual(select_model({"seven_day_fable": {"utilization": 100}}, "print")[0],
                         "opus")
        self.assertEqual(
            select_model({"limits": [
                {"percent": 100, "scope": {"model": {"display_name": "Opus"}}},
            ]}, "print"),
            ("fable", "opus_exhausted:opus_used=100%"),
        )
        self.assertEqual(select_route({}, observed_codex(80), "print").model, "opus")
        self.assertEqual(select_route({}, observed_codex(80)).model, "fable")
        codex = codex_command("print", [])
        self.assertEqual(codex[codex.index("-c") + 1], "model_reasoning_effort=high")
        # The Gmail door is print-shaped but keeps letters on the console model.
        self.assertEqual(select_model({}, "mail")[0], "fable")
        with mock.patch("claude_product_owner.inspect_observation") as observe:
            observe.return_value = router.UsageObservation(
                route=Route("claude", "fable", "probe"), usage={}, codex_budget=None,
                codex_error=None, attempted_at="2026-09-23T00:00:00+00:00",
                observed_at=None, authorization_recovery="not_attempted", error=None)
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
                router.main(["--show-command", "--entry", "mail"])
            observe.assert_called_once_with("mail")
        command = json.loads(out.getvalue())
        self.assertEqual(command[1:4], ["--model", "fable", "--print"])

    def test_reads_new_scoped_opus_limit(self):
        usage = {"limits": [{
            "kind": "weekly_scoped",
            "percent": 98,
            "scope": {"model": {"display_name": "Opus", "id": None}},
        }]}
        self.assertEqual(opus_used_percentages(usage), [98.0])
        self.assertEqual(select_model(usage)[0], "fable")

    def test_model_limit_keeps_reset_and_explicit_absence(self):
        usage = {"limits": [{
            "kind": "weekly_scoped",
            "percent": 35,
            "resets_at": "2033-05-18T03:33:20Z",
            "scope": {"model": {"display_name": "Fable"}},
        }]}
        self.assertFalse(model_limits(usage, "opus")["published"])
        fable = model_limits(usage, "fable")
        self.assertTrue(fable["published"])
        self.assertEqual(fable["limits"][0]["remaining_percent"], 65.0)
        self.assertEqual(fable["limits"][0]["resets_at"], "2033-05-18T03:33:20Z")

    def test_shared_limits_do_not_masquerade_as_opus_limit(self):
        usage = {
            "five_hour": {"utilization": 100, "resets_at": "soon"},
            "seven_day": {"utilization": 99},
            "limits": [{
                "kind": "weekly_scoped",
                "percent": 96,
                "scope": {"model": {"display_name": "Fable"}},
            }],
        }
        self.assertEqual(select_model(usage), ("fable", "fable_remaining=4%"))
        self.assertEqual(shared_limits(usage)[0]["remaining_percent"], 0.0)

    def test_malformed_values_are_ignored(self):
        self.assertEqual(select_model({"seven_day_opus": {"utilization": "96"}})[0], "fable")
        self.assertEqual(select_route({"five_hour": {"utilization": 130}}, None).engine,
                         "claude")

    def test_available_opus_and_fable_stay_on_claude(self):
        self.assertEqual(select_route({}, observed_codex(80)).engine, "claude")
        route = select_route({
            "seven_day": {"utilization": 10},
            "seven_day_opus": {"utilization": 96},
        }, observed_codex(80))
        self.assertEqual((route.engine, route.model), ("claude", "fable"))

    def test_larger_codex_remainder_keeps_product_owner_on_claude(self):
        # 2026-09-02 and 2026-09-23: the product owner runs on Claude and
        # Codex is only its fallback; its window belongs to the authors.
        usage = {"seven_day": {"utilization": 69}}
        route = select_route(usage, observed_codex(81))
        self.assertEqual(route, Route(
            "claude", "fable", "weekly_remaining:claude=31%,codex=81%"
        ))
        background = select_route(usage, observed_codex(81), "print")
        self.assertEqual((background.engine, background.model), ("claude", "opus"))
        self.assertEqual(claude_weekly_remaining(usage), 31.0)

    def test_legacy_claude_binding_obeys_global_codex_selection(self):
        def shown(usage: dict, argv: list[str]) -> list[str]:
            output = StringIO()
            diagnostic_argv = list(argv)
            if "--" in diagnostic_argv:
                diagnostic_argv.insert(diagnostic_argv.index("--"), "--show-command")
            else:
                diagnostic_argv.append("--show-command")
            with (mock.patch("claude_product_owner.fetch_usage", return_value=usage),
                  mock.patch("claude_product_owner.codex_budget.latest",
                             return_value=observed_codex(90)),
                  redirect_stdout(output)):
                self.assertEqual(router.main(diagnostic_argv), 0)
            return json.loads(output.getvalue())

        unforced = shown(
            {"seven_day": {"utilization": 90}},
            ["--entry", "interactive"],
        )
        forced_default = shown(
            {"seven_day": {"utilization": 90}},
            ["--entry", "interactive", "--force-claude", "--", "probe"],
        )
        forced_opus_when_fable_exhausted = shown(
            {
                "seven_day": {"utilization": 60},
                "seven_day_opus": {"utilization": 97},
                "seven_day_fable": {"utilization": 100},
            },
            ["--entry", "interactive", "--force-claude", "--", "probe"],
        )

        self.assertEqual(unforced[0], router.CODEX_BIN)
        self.assertEqual(forced_default[0], router.CODEX_BIN)
        self.assertEqual(forced_default[forced_default.index("--model") + 1], CODEX_MODEL)
        # Слова после имени команды — первое сообщение; без них его нет вовсе,
        # и до поручения сессия не зовёт ни модель, ни инструменты.
        self.assertEqual(forced_default[-1], "probe")
        self.assertNotIn(STARTUP_PROMPT, " ".join(unforced))
        self.assertEqual(unforced, router.codex_command("interactive", []))
        with mock.patch.dict(router.os.environ, {router.STARTUP_OVERVIEW_ENV: "1"}):
            overview = shown({"seven_day": {"utilization": 90}},
                             ["--entry", "interactive", "--", "probe"])
        self.assertTrue(overview[-1].startswith(STARTUP_PROMPT))
        self.assertTrue(overview[-1].endswith("Первый запрос пользователя: probe"))
        self.assertEqual(
            forced_opus_when_fable_exhausted[forced_opus_when_fable_exhausted.index("--model") + 1],
            CODEX_MODEL,
        )

    def test_larger_observed_claude_remainder_selects_claude(self):
        route = select_route(
            {"seven_day": {"utilization": 18}}, observed_codex(31)
        )
        self.assertEqual(route, Route(
            "claude", "fable", "weekly_remaining:claude=82%,codex=31%"
        ))

    def test_missing_remainder_is_visible_and_not_fabricated(self):
        no_codex = select_route({"seven_day": {"utilization": 69}}, None)
        self.assertEqual(no_codex.engine, "claude")
        self.assertEqual(
            no_codex.reason,
            "codex_weekly_remaining_unavailable:claude_remaining=31%",
        )
        no_claude = select_route({}, observed_codex(81))
        self.assertEqual(no_claude.engine, "claude")
        self.assertEqual(no_claude.reason, "claude_weekly_remaining_unavailable")

    def test_missing_codex_observation_preserves_the_fable_fallback(self):
        route = select_route({
            "seven_day": {"utilization": 69},
            "seven_day_opus": {"utilization": 96},
        }, None)
        self.assertEqual((route.engine, route.model), ("claude", "fable"))
        self.assertIn("codex_weekly_remaining_unavailable", route.reason)

    def test_codex_remainder_requires_a_current_explicit_weekly_window(self):
        not_weekly = {**observed_codex(81), "window_minutes": 300}
        self.assertIsNone(codex_weekly_remaining(not_weekly))
        self.assertEqual(
            select_route({"seven_day": {"utilization": 69}}, not_weekly).reason,
            "codex_weekly_remaining_unavailable:claude_remaining=31%",
        )
        stale = {**observed_codex(81), "resets_at_epoch": 1}
        self.assertIsNone(codex_weekly_remaining(stale))

    def test_codex_observation_failure_is_visible_in_status_record(self):
        with (mock.patch("claude_product_owner.codex_budget.latest",
                         side_effect=OSError("sessions unreadable")),
              mock.patch("claude_product_owner.fetch_usage", return_value={
                  "seven_day": {"utilization": 69},
              })):
            observation = inspect_observation()
        self.assertEqual(observation.route.reason,
                         "user_selected_codex_all_product_owners")
        self.assertEqual(observation.codex_error["kind"], "codex_observation")

    def test_missing_codex_budget_is_visible_in_current_routing_status(self):
        with mock.patch("claude_product_owner.codex_budget.latest", side_effect=OSError("sessions unreadable")), redirect_stdout(StringIO()) as out:
            router.main(["--status"])
        record = json.loads(out.getvalue())
        self.assertEqual(record["engine"], "codex")
        self.assertEqual(record["codex_quota_observation"]["error"]["kind"], "codex_observation")

    def test_codex_show_command_for_all_entries(self):
        with mock.patch("claude_product_owner.fetch_usage", side_effect=AssertionError("Claude queried")) as fetch, redirect_stdout(StringIO()) as out:
            for entry in ("interactive", "print", "mail"):
                router.main(["--entry", entry, "--show-command"])
        commands = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(commands), 3)
        for argv in commands:
            self.assertEqual(argv[0], router.CODEX_BIN)
            self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.3-astra")
            self.assertEqual(argv[argv.index("-c") + 1], "model_reasoning_effort=high")
        self.assertNotIn("--ephemeral", commands[0])
        self.assertIn("--ephemeral", commands[1])
        self.assertIn("--ephemeral", commands[2])
        fetch.assert_not_called()

    def test_mail_entry_ignores_legacy_claude_flag_without_claude_query(self):
        with mock.patch("claude_product_owner.fetch_usage", side_effect=OSError("offline")) as fetch, redirect_stdout(StringIO()) as out:
            router.main(["--entry", "mail", "--force-claude", "--show-command"])
        argv = json.loads(out.getvalue())
        self.assertEqual(argv[argv.index("--model") + 1], CODEX_MODEL)
        self.assertIn("--ephemeral", argv)
        fetch.assert_not_called()

    def test_observed_shared_exhaustion_selects_codex(self):
        route = select_route({
            "five_hour": {"utilization": 100, "resets_at": "2033-05-18T03:33:20Z"},
        }, observed_codex(80))
        self.assertEqual(route, Route(
            "codex", CODEX_MODEL, "observed_shared_limit_exhausted:five_hour"
        ))

    def test_background_codex_route_keeps_diagnostics_out_of_composer_stdout(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='SILENT\n', stderr='codex diagnostic\n')
        stdout, stderr = StringIO(), StringIO()
        with (mock.patch("claude_product_owner.fetch_usage", return_value={
                  "five_hour": {"utilization": 100, "resets_at": "later"},
              }),
              mock.patch("claude_product_owner.subprocess.run", return_value=completed),
              mock.patch("claude_product_owner.sys.stdin", StringIO("prompt")),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            self.assertEqual(router.main(["--entry", "print"]), 0)
        self.assertEqual(stdout.getvalue(), "SILENT\n")
        self.assertIsNone(thread_tick.parse_composed_message(stdout.getvalue()))
        self.assertIn("product-owner: route selected; Codex", stderr.getvalue())
        self.assertIn("Codex (gpt-6.3-astra, high)", stderr.getvalue())
        self.assertIn("codex diagnostic", stderr.getvalue())

    def test_only_observed_exhaustion_of_both_scoped_models_selects_codex(self):
        usage = {"limits": [
            {"percent": 100, "scope": {"model": {"display_name": "Opus"}}},
            {"percent": 100, "scope": {"model": {"display_name": "Fable"}}},
        ]}
        self.assertEqual(model_used_percentages(usage, "fable"), [100.0])
        self.assertEqual(select_route(usage, observed_codex(80)).engine, "codex")

    def test_fable_exhaustion_does_not_discard_remaining_opus(self):
        usage = {"limits": [
            {"percent": 96, "scope": {"model": {"display_name": "Opus"}}},
            {"percent": 100, "scope": {"model": {"display_name": "Fable"}}},
        ]}
        route = select_route(usage, observed_codex(3))
        self.assertEqual((route.engine, route.model), ("claude", "opus"))

    def test_unavailable_or_unknown_usage_keeps_fail_visible_default(self):
        # A failed observation must not quietly restore the expensive model.
        with mock.patch("claude_product_owner.fetch_usage", side_effect=OSError("offline")):
            route, usage, error = inspect_live()
        self.assertEqual((route.engine, route.model), ("codex", CODEX_MODEL))
        self.assertIsNone(usage)
        self.assertIsNone(error)

    def test_current_route_does_not_request_claude_authorization_recovery(self):
        unauthorized = urllib.error.HTTPError(
            "https://example.invalid/usage", 401, "Unauthorized", {}, None
        )
        payload = {"five_hour": {"utilization": 4, "resets_at": "later"}, "limits": []}
        with (
            mock.patch("claude_product_owner.fetch_usage", side_effect=[unauthorized, unauthorized, payload]),
            mock.patch("claude_product_owner.refresh_authorization_with_claude") as refresh,
        ):
            observation = inspect_observation()
        refresh.assert_not_called()
        self.assertEqual(observation.authorization_recovery, "not_requested")
        self.assertEqual(observation.route.engine, "codex")
        self.assertIsNone(observation.error)

    def test_authorization_refresh_never_reads_the_callers_stdin(self):
        # A background wake hands its text over through stdin. A `--print`
        # child reads an inherited pipe to the end, and the whole wake is then
        # lost: the real run meets an empty stdin and dies with «Input must be
        # provided». This refresh has nothing to say to stdin at all.
        completed = mock.Mock(returncode=0, stdout=json.dumps(
            {"is_error": False, "num_turns": 0, "total_cost_usd": 0,
             "usage": {"input_tokens": 0, "output_tokens": 0}}))
        with mock.patch("claude_product_owner.subprocess.run",
                        return_value=completed) as run:
            router.refresh_authorization_with_claude()
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_authorization_failure_has_no_fabricated_quota(self):
        unauthorized = urllib.error.HTTPError(
            "https://example.invalid/usage", 401, "Unauthorized", {}, None
        )
        with (
            mock.patch("claude_product_owner.fetch_usage", side_effect=unauthorized),
            mock.patch(
                "claude_product_owner.refresh_authorization_with_claude",
                side_effect=RuntimeError("refresh failed"),
            ),
        ):
            observation = inspect_observation()
        self.assertIsNone(observation.usage)
        self.assertEqual(observation.route.reason, "user_selected_codex_all_product_owners")
        self.assertIsNone(observation.error)

    def test_unknown_live_schema_is_visible_not_exhaustion(self):
        with mock.patch(
            "claude_product_owner.fetch_usage",
            side_effect=ValueError("usage response has no recognized quota fields"),
        ):
            observation = inspect_observation()
        self.assertEqual(observation.route, Route("codex", CODEX_MODEL, "user_selected_codex_all_product_owners"))
        self.assertIsNone(observation.error)

    def test_background_engines_have_the_same_owner_cwd_and_access(self):
        # The directories are the installation's own answer, so the test states
        # one instead of asserting the shelf of whichever machine runs it.
        shelf = ["/srv/example-projects", "/srv/example-lab"]
        with mock.patch.object(router.product_memory, "workspace_dirs",
                               return_value=shelf):
            claude = claude_command("opus", "print", [])
            codex = codex_command("print", [])
        for command in (claude, codex):
            self.assertEqual([command[index + 1] for index, item
                              in enumerate(command) if item == "--add-dir"], shelf)
        # Where this product owner is installed, not where one server keeps it.
        self.assertEqual(codex[codex.index("-C") + 1], str(router.HOME))
        self.assertEqual(codex[codex.index("--model") + 1], "gpt-6.3-astra")

    def test_legacy_claude_exec_starts_codex_in_the_owner_checkout(self):
        with mock.patch("claude_product_owner.os.execvpe", side_effect=RuntimeError("exec boundary")) as execute, self.assertRaisesRegex(RuntimeError, "exec boundary"):
            router.main(["--entry", "interactive", "--force-claude"])
        argv = execute.call_args.args[1]
        self.assertEqual(argv[argv.index("-C") + 1], str(router.HOME))
        self.assertEqual(execute.call_args.args[0], router.CODEX_BIN)
        self.assertNotIn("--ephemeral", argv)

    def test_the_codex_route_notice_is_a_diagnostic_and_not_part_of_the_letter(self):
        """«Ровно `SILENT` остаётся молчанием» — 2026-08-23.

        On the print path stdout is the letter. Until this day the router put its
        Russian routing notice there, so every Codex-routed letter opened with
        it, and a wake-up that answered exactly `SILENT` produced a two-line
        letter that `thread_tick` no longer recognized as silence: the word
        itself was mailed to the user at 11:35 UTC as Gmail `message-id`.
        """
        out, err = StringIO(), StringIO()
        answer = subprocess.CompletedProcess([], 0, stdout="SILENT\n", stderr="")
        with (mock.patch("claude_product_owner.codex_budget.latest",
                         return_value=observed_codex(81)),
              mock.patch("claude_product_owner.fetch_usage", return_value={
                  "seven_day": {"utilization": 100},
              }),
              mock.patch("claude_product_owner.sys.stdin") as stdin,
              mock.patch("claude_product_owner.subprocess.run", return_value=answer),
              redirect_stdout(out), redirect_stderr(err)):
            stdin.read.return_value = "проснись"
            router.main(["--entry", "print"])
        self.assertEqual(out.getvalue().strip(), "SILENT")
        self.assertIn("product-owner: route selected; Codex", err.getvalue())
        self.assertIn("по решению пользователя", err.getvalue())

    def test_an_installation_that_names_no_directories_gets_no_flag(self):
        # A fresh clone works in its own checkout: an empty `--add-dir` would be
        # a broken command line, and a default shelf would be somebody else's.
        with mock.patch.object(router.product_memory, "workspace_dirs",
                               return_value=[]):
            self.assertNotIn("--add-dir", claude_command("opus", "print", []))
            self.assertNotIn("--add-dir", codex_command("print", []))


# Both envelopes below were printed by Claude Code 2.1.247 under
# `--output-format json`, and are quoted whole rather than summarised: a
# shortened fixture would let this file agree with a reading of the client the
# client never gave. The refusal came from a stub API answering 403 with the
# verbatim message of the 27 August 2026 incident; the same shape came back
# from that stub answering 401 and from the real API answering 401 to a bad
# key. The control is an ordinary answered request. Task 1315 keeps how they
# were taken and how to take them again.
REFUSED_BEFORE_ANY_MOVE = json.loads("""
{
  "is_error": true, "duration_api_ms": 0, "num_turns": 1,
  "stop_reason": "stop_sequence", "total_cost_usd": 0,
  "session_id": "59033547-a616-44ec-8ea0-d0cce58aa527",
  "usage": {
    "input_tokens": 0, "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0, "output_tokens": 0,
    "output_tokens_details": {"thinking_tokens": 0},
    "server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0},
    "service_tier": "standard", "inference_geo": "", "iterations": [],
    "cache_creation": {"ephemeral_1h_input_tokens": 0,
                       "ephemeral_5m_input_tokens": 0},
    "speed": "standard"
  },
  "modelUsage": {}, "permission_denials": [], "terminal_reason": "api_error",
  "fast_mode_state": "off", "fast_mode_disabled_reason": "sdk_opt_in_required",
  "subtype": "success", "api_error_status": 403,
  "result": "Failed to authenticate. API Error: 403 Your organization has disabled Claude subscription access for Claude Code",
  "type": "result", "duration_ms": 333,
  "uuid": "f3b2d3b3-79b3-413e-9c40-b7580fd3b405", "queued_turn_count": 0
}
""")

ANSWERED = json.loads("""
{
  "is_error": false, "duration_api_ms": 3641, "num_turns": 1,
  "stop_reason": "end_turn", "total_cost_usd": 0.145144,
  "session_id": "d6f4eac2-e7c7-4e8b-a736-26584b2a3601",
  "usage": {
    "input_tokens": 2, "cache_creation_input_tokens": 6397,
    "cache_read_input_tokens": 16023, "output_tokens": 4,
    "output_tokens_details": {"thinking_tokens": 0},
    "server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0},
    "service_tier": "standard", "inference_geo": "not_available",
    "cache_creation": {"ephemeral_1h_input_tokens": 6397,
                       "ephemeral_5m_input_tokens": 0},
    "speed": "standard"
  },
  "modelUsage": {
    "claude-fable-5": {"inputTokens": 2, "outputTokens": 4,
                       "cacheReadInputTokens": 16023,
                       "cacheCreationInputTokens": 6397,
                       "costUSD": 0.144183,
                       "canonicalModel": "claude-fable-5"}
  },
  "permission_denials": [], "terminal_reason": "completed",
  "subtype": "success", "api_error_status": null, "result": "ок",
  "type": "result", "duration_ms": 2716,
  "uuid": "3b47c4d7-388e-4441-bbe8-9b62810b0686", "queued_turn_count": 0
}
""")


class EngineNeverMovedTests(unittest.TestCase):
    """The one fact the door cannot see for itself, decided where it is known."""

    def test_the_refusal_that_lost_a_request_is_recognised(self):
        self.assertTrue(router.engine_never_moved(REFUSED_BEFORE_ANY_MOVE))

    def test_an_answered_request_is_not_a_missing_move(self):
        self.assertFalse(router.engine_never_moved(ANSWERED))

    def test_the_count_of_turns_is_not_what_decides(self):
        # `num_turns` reads 1 for the refusal and 0 for `/usage`, which asks
        # nothing of the model: it is the wrong way round for this question and
        # is deliberately not consulted.
        self.assertEqual(REFUSED_BEFORE_ANY_MOVE["num_turns"], 1)
        self.assertTrue(router.engine_never_moved(REFUSED_BEFORE_ANY_MOVE))

    def test_a_refusal_after_the_model_has_worked_is_not_repeatable(self):
        # The case the whole test exists to exclude: the provider refuses turn
        # seven of a session that has already created a task or sent a message.
        # Repeating that request would repeat what it did.
        worked_then_refused = {
            **REFUSED_BEFORE_ANY_MOVE,
            "num_turns": 7,
            "usage": {**REFUSED_BEFORE_ANY_MOVE["usage"], "input_tokens": 1801},
            "modelUsage": {"claude-opus-5": {"inputTokens": 1801}},
        }
        self.assertFalse(router.engine_never_moved(worked_then_refused))

    def test_an_answer_that_is_not_an_envelope_decides_nothing(self):
        for value in (None, "", [], {"result": "ок"}):
            self.assertFalse(router.engine_never_moved(value))


class BackgroundEngineTests(unittest.TestCase):
    """What the caller of the background entry gets back, and what it means."""

    def run_engine(self, returncode: int, stdout: str, stderr: str = ""):
        completed = subprocess.CompletedProcess([], returncode, stdout, stderr)
        out, err = StringIO(), StringIO()
        with (mock.patch("claude_product_owner.subprocess.run",
                         return_value=completed) as run,
              redirect_stdout(out), redirect_stderr(err)):
            code = router.run_background_engine(["claude", "--print"], {})
        return code, out.getvalue(), err.getvalue(), run

    def test_a_refused_start_is_reported_as_a_temporary_failure(self):
        code, out, err, _ = self.run_engine(
            1, json.dumps(REFUSED_BEFORE_ANY_MOVE))
        self.assertEqual(code, router.ENGINE_NEVER_MOVED_EXIT)
        self.assertIn("движок не ответил", err)
        self.assertIn("403", err)

    def test_the_caller_still_reads_the_plain_answer_on_stdout(self):
        # `thread_tick` and `daily_standup` parse this stdout. Reading the
        # envelope must not put the envelope in front of them.
        code, out, _, run = self.run_engine(0, json.dumps(ANSWERED))
        self.assertEqual(code, 0)
        self.assertEqual(out, "ок\n")
        self.assertEqual(run.call_args.args[0][-2:], ["--output-format", "json"])

    def test_a_run_that_left_no_envelope_is_passed_through_unchanged(self):
        # A crash mid-work prints no envelope, and inventing a verdict for it is
        # exactly how a request with effects would get repeated.
        # Byte for byte, because that is what replacing this process with the
        # engine used to produce.
        code, out, _, _ = self.run_engine(1, "half an answer", "boom\n")
        self.assertEqual(code, 1)
        self.assertEqual(out, "half an answer")

    def test_the_reserved_code_is_never_repeated_by_accident(self):
        code, _, _, _ = self.run_engine(
            router.ENGINE_NEVER_MOVED_EXIT, "not json at all")
        self.assertEqual(code, 1)

    def test_the_interactive_entry_still_hands_the_terminal_over(self):
        with (mock.patch("claude_product_owner.codex_budget.latest",
                         return_value=observed_codex(81)),
              mock.patch("claude_product_owner.fetch_usage", return_value={
                  "seven_day": {"utilization": 18},
              }),
              mock.patch("claude_product_owner.os.chdir"),
              mock.patch("claude_product_owner.os.execvpe",
                         side_effect=RuntimeError("exec boundary")),
              mock.patch("claude_product_owner.run_background_engine") as engine,
              redirect_stderr(StringIO()),
              self.assertRaisesRegex(RuntimeError, "exec boundary")):
            router.main(["--entry", "interactive"])
        engine.assert_not_called()


if __name__ == "__main__":
    unittest.main()
