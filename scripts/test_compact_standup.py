"""Contract boundaries, journal-to-news and continuity of the concise edition."""
import copy
import re
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import daily_standup as daily
import regular_jobs as jobs
from test_daily_standup import SAMPLE

NOW = datetime(2026, 11, 15, 17, tzinfo=timezone.utc)
CONFIG = dict(id='archive', title='Архив', unit='example.service', source='journal:example', journal_argv=['journal-read'])


def journal(at, message):
    return {'__REALTIME_TIMESTAMP': str(int(at.timestamp() * 1_000_000)), 'MESSAGE': message}


def episode(hours, recovered=False):
    start = NOW - timedelta(hours=hours)
    rows = [journal(start - timedelta(hours=1), 'example.service: Deactivated successfully.'),
            journal(start, "example.service: Failed with result 'exit-code'.")]
    if hours > 24:
        rows.append(journal(NOW - timedelta(minutes=2), "example.service: Failed with result 'exit-code'."))
    if recovered:
        rows.append(journal(NOW - timedelta(minutes=1), 'example.service: Deactivated successfully.'))
    return jobs.summarize(rows, CONFIG, NOW)


def directed(value, *, rows):
    """A composition whose rows all sit in the one test direction."""
    value = copy.deepcopy(value)
    value['rows'] = [dict(direction='work', priority='other', state='in_progress', attention=False, line=row['work'],
                          origin=dict(kind='unknown', recorded=False, basis='не записано'), **row) for row in rows]
    return value


class CompactContract(unittest.TestCase):
    def test_separate_row_news_and_cell_boundaries(self):
        # A count limit would cost a whole second model pass before the deadline;
        # brevity is asked for in words, so a ninth planned row or a fourth
        # deviation is accepted.
        value = copy.deepcopy(SAMPLE)
        value['plans'] *= 9
        value = directed(value, rows=[dict(work='Работа', outcome_ids=[], plan_indexes=[i]) for i in range(9)])
        daily.validate_composition(value, [])
        value = copy.deepcopy(SAMPLE); value['deviations'] = [dict(text='Событие', rows=[])] * 4
        daily.validate_composition(value, [])
        for count in (90, 91):
            value = copy.deepcopy(SAMPLE); value['rows'][0]['work'] = 'я' * count
            if count == 90: daily.validate_composition(value, [])
            else:
                with self.assertRaises(ValueError): daily.validate_composition(value, [])

    def test_one_correction_then_refusal_and_engine_failure_not_retried(self):
        bad = copy.deepcopy(SAMPLE); bad['rows'][0]['work'] = 'x' * 91
        for answers, accepted in [([bad, SAMPLE], True), ([bad, bad], False)]:
            seen = []

            def model(*args, input, **kwargs):
                seen.append(input)
                if len(seen) == 2:
                    # The second pass corrects the rejected answer, which is still on disk.
                    previous = re.search(r'лежит в "([^"]+)"', input).group(1)
                    self.assertEqual(json.loads(open(previous, encoding='utf-8').read()), bad)
                return subprocess.CompletedProcess([], 0, json.dumps(answers[len(seen) - 1]), '')

            with mock.patch.object(daily.subprocess, 'run', side_effect=model) as run:
                if accepted: daily.compose({}, '2026-11-16')
                else:
                    with self.assertRaises(ValueError): daily.compose({}, '2026-11-16')
                self.assertEqual(run.call_count, 2)
            self.assertNotIn('лежит в', seen[0])
            self.assertIn('Не составляй письмо заново', seen[1])
            self.assertIn('90', seen[1].rsplit('отклонила:', 1)[1])

    def test_a_recorded_origin_passes_compose_with_the_days_activity(self):
        # 23.12.2026: compose() validated the answer a second time without the
        # day's activity and refused rows whose origin the task header records.
        activity = dict(candidates=[dict(id='2004', origin=dict(kind='owner_request', ref='mail:1'))])
        value = two_directions()
        value['rows'][1].update(task_ids=['2004'], result_ids=['2004/1'],
                                origin=dict(kind='owner_request', recorded=True, basis='поле origin'))
        value['activity_assessments'] = [dict(results=[dict(id='2004/1', takeaway='Правка принята')])]
        packet = dict(daily_activity=activity, directions=STORED)
        with mock.patch.object(daily.standup_activity, 'validate') as sources, \
                mock.patch.object(daily.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(value), '')) as run:
            self.assertEqual(daily.compose(packet, '2026-12-23'), value)
        self.assertEqual(run.call_count, 1)
        self.assertIs(sources.call_args.args[1], activity)
        with mock.patch.object(daily.subprocess, 'run', return_value=subprocess.CompletedProcess([], 2, '', 'fail')) as run:
            with self.assertRaises(RuntimeError): daily.compose({}, '2026-11-16')
            self.assertEqual(run.call_count, 1)

    def test_eight_previous_steps_and_new_step_all_visible(self):
        previous = [dict(id=f'old-{i}', product='Работа', action=f'Шаг {i}', result='Итог') for i in range(8)]
        value = copy.deepcopy(SAMPLE)
        value['plans'] = [dict(product='Новая', action='Сделать', result='Готово', deadline='16.11')]
        value['outcomes'] = [dict(id=p['id'], status='получилось', detail=f'Итог {i}') for i, p in enumerate(previous)]
        rows = [dict(work=f'Работа {i}', outcome_ids=[f'old-{i}'], plan_indexes=[]) for i in range(7)]
        rows[0]['outcome_ids'].append('old-7')
        rows.append(dict(work='Новая', outcome_ids=[], plan_indexes=[0]))
        value = directed(value, rows=rows)
        daily.validate_composition(value, [dict(plans=previous)])
        attachment = daily.standup_letter.render_attachment(value, '16.11.2026')
        for i in range(8): self.assertEqual(attachment.count(f'Итог {i}'), 1)
        self.assertIn('Сделать → Готово', attachment)
        for ids in ([], ['old-0', 'old-0'], ['foreign']):
            bad = copy.deepcopy(value); bad['rows'][0]['outcome_ids'] = ids
            with self.assertRaises(ValueError): daily.validate_composition(bad, [dict(plans=previous)])

    def test_quiet_keeps_structured_plan_and_transfer_and_refuses_events(self):
        value = copy.deepcopy(SAMPLE)
        value.update(quiet=True, questions=[], deviations=[], outcomes=[dict(id='old', status='перенесено',
                     detail='Ждём ответа', deadline='16.11', approach='Другой источник')])
        value['rows'][0]['outcome_ids'] = ['old']
        previous = [dict(plans=[{**value['plans'][0], 'id': 'old'}])]
        daily.validate_composition(value, previous)
        self.assertEqual(daily.render_plain(value), 'Без изменений. В работе 1, вопросов нет.')
        for event in (dict(deviations=[dict(text='Новость', rows=[])]), dict(decided=[dict(text='Решил', task_ids=[])])):
            with self.subTest(event=list(event)), self.assertRaises(ValueError):
                daily.validate_composition({**value, **event}, previous)

    def test_no_long_intro_question_or_line(self):
        value = copy.deepcopy(SAMPLE); value['intro'] = 'x' * 151
        with self.assertRaises(ValueError): daily.validate_composition(value, [])
        value = copy.deepcopy(SAMPLE); value['questions'][0]['tradeoff'] = 'x' * 301
        with self.assertRaises(ValueError): daily.validate_composition(value, [])
        value = copy.deepcopy(SAMPLE); value['rows'][0]['line'] = 'x' * 201
        with self.assertRaises(ValueError): daily.validate_composition(value, [])


STORED = [dict(key='robot', title='Торговый робот'), dict(key='app', title='Приложение')]


def two_directions():
    """Two rows in two stored directions: an asked open work and a breakage."""
    value = copy.deepcopy(SAMPLE)
    value['plans'] *= 2
    value.update(new_directions=[], directions=[
        dict(key='robot', state='broken', status='Входы закрыты.'),
        dict(key='app', state='waiting_owner', status='Ждёт ответа о списании.')])
    value['rows'] = [
        dict(work='Шаг цены', direction='robot', priority='breakage', state='broken', attention=True,
             line='Шаг цены сменился; входы закрыты.', outcome_ids=[], plan_indexes=[0],
             origin=dict(kind='product_breakage', recorded=False, basis='нашёл продакт')),
        dict(work='Отмена фразой', direction='app', priority='asked', state='waiting_owner', attention=True,
             line='Отмена фразой ждёт решения о списании.', outcome_ids=[], plan_indexes=[1],
             origin=dict(kind='owner_request', recorded=False, basis='просьба в письме'),
             progress=dict(done=11, total=12, counts='правок серии', source='sequence.json'))]
    return value


class LetterContract(unittest.TestCase):
    def test_directions_come_from_the_stored_list_or_are_proposed_once(self):
        value = two_directions()
        daily.validate_composition(value, [], directions=STORED)
        stray = copy.deepcopy(value); stray['rows'][0]['direction'] = 'lab'
        with self.assertRaises(ValueError): daily.validate_composition(stray, [], directions=STORED)
        stray['new_directions'] = [dict(key='lab', title='Лаборатория', basis='новая серия')]
        stray['directions'][0]['key'] = 'lab'
        daily.validate_composition(stray, [], directions=STORED)
        unused = copy.deepcopy(value); unused['new_directions'] = [dict(key='spare', title='Запас', basis='—')]
        with self.assertRaises(ValueError): daily.validate_composition(unused, [], directions=STORED)
        twice = copy.deepcopy(value); twice['new_directions'] = [dict(key='robot', title='Робот', basis='—')]
        with self.assertRaises(ValueError): daily.validate_composition(twice, [], directions=STORED)
        missing = copy.deepcopy(value); missing['directions'].pop()
        with self.assertRaises(ValueError): daily.validate_composition(missing, [], directions=STORED)

    def test_decided_work_never_waits_for_the_owner(self):
        value = two_directions()
        value['rows'][1].update(result_ids=[], task_ids=['2004'])
        value['rows'][1].pop('result_ids')
        value['decided'] = [dict(text='Ограничусь подтверждением отмены.', task_ids=['2004'])]
        # task_ids without results are refused anyway; the decision check reads them when present.
        with self.assertRaises(ValueError): daily.validate_composition(value, [], directions=STORED)
        value = two_directions()
        value['directions'][0]['state'] = 'done'
        with self.assertRaises(ValueError): daily.validate_composition(value, [], directions=STORED)

    def test_progress_needs_a_named_list(self):
        for progress in (dict(done=3, total=2, counts='шагов', source='x'), dict(done=0, total=0, counts='шагов', source='x'),
                         dict(done=1, total=2, counts='шагов'), dict(done='1', total=2, counts='шагов', source='x')):
            value = two_directions(); value['rows'][1]['progress'] = progress
            with self.subTest(progress=progress), self.assertRaises(ValueError):
                daily.validate_composition(value, [], directions=STORED)

    def test_recorded_origin_is_taken_from_the_task_header(self):
        activity = dict(candidates=[dict(id='2004', origin=dict(kind='owner_request', ref='mail:1'))])
        value = two_directions()
        value['rows'][1].update(task_ids=['2004'], result_ids=['2004/1'])
        value['activity_assessments'] = [dict(results=[dict(id='2004/1', takeaway='Правка принята')])]
        letter = daily.validate_letter
        with self.assertRaises(ValueError): letter(value, STORED, activity)  # recorded=False despite the field
        value['rows'][1]['origin'] = dict(kind='owner_request', recorded=True, basis='поле origin')
        letter(value, STORED, activity)
        value['rows'][1]['priority'] = 'other'
        with self.assertRaises(ValueError): letter(value, STORED, activity)
        value = two_directions(); value['rows'][0]['origin']['recorded'] = True
        with self.assertRaises(ValueError): letter(value, STORED, activity)

    def test_layout_is_by_direction_worst_first_and_tells_an_event_once(self):
        value = two_directions()
        value['questions'] = [dict(question='Списывать за ответ после отмены?', recommendation='Нет.',
                                   tradeoff='Пользователь спросит ещё раз.', task_ids=[])]
        value['decided'] = [dict(text='Обновлю шаг цены и проверю группу', task_ids=[])]
        value['deviations'] = [dict(text='С утра закрыты входы шести стратегий; обновляю шаг цены.', rows=[0])]
        value['cleanup'] = dict(closed=[dict(what='Сверка маржи', why='сделано в прошлой задаче', product='app.md')],
                                ask=[], contradictions=[dict(what='Пауза против очереди', already_recorded=False)])
        daily.validate_composition(value, [], directions=STORED)
        daily.place_directions(value, STORED)
        plain = daily.render_plain(value)
        order = [plain.index(x) for x in ('Нужно от вас', 'Решил сам', 'По направлениям', 'Торговый робот — сломано',
                                          'Приложение — ждёт вас.', 'Отклонения', 'Уборка бэклога')]
        self.assertEqual(order, sorted(order))
        self.assertEqual(plain.count('входы закрыты'), 0)  # the breakage is told in the deviation only
        self.assertEqual(plain.count('закрыты входы шести стратегий'), 1)
        self.assertIn('★ Отмена фразой ждёт решения о списании. (11 из 12 правок серии) [ждёт вас]', plain)
        self.assertIn('Противоречий при уборке 1, из них новых 1.', plain)
        self.assertIn('- Сверка маржи — сделано в прошлой задаче.', plain)
        attachment = daily.standup_letter.render_attachment(value, '22.12.2026')
        self.assertNotIn('Нужно от вас', attachment)
        self.assertNotIn('<script', attachment)
        self.assertNotIn('http', attachment)
        self.assertIn('Шаг цены сменился; входы закрыты.', attachment)
        self.assertIn('по входам задачи, не записано', attachment)
        self.assertNotIn('box-shadow', attachment)
        self.assertNotIn('border-radius:1', attachment)

    def test_idle_directions_are_the_stored_ones_without_work(self):
        value = two_directions()
        value['rows'].pop(); value['directions'].pop(); value['plans'].pop()
        daily.place_directions(value, STORED + [dict(key='voice', title='Голос')])
        self.assertEqual(value['idle_directions'], ['Приложение', 'Голос'])
        self.assertIn('Без движения за сутки: Приложение, Голос.', daily.render_plain(value))


class JournalNews(unittest.TestCase):
    def test_single_failed_run_does_not_establish_outage_duration(self):
        failed_at = NOW - timedelta(days=6)
        rows = [journal(failed_at, "example.service: Failed with result 'exit-code'."),
                journal(failed_at + timedelta(seconds=1), 'Failed to start example.service Archive.')]
        for observed_at in (NOW, NOW + timedelta(days=7)):
            state = jobs.summarize(rows, CONFIG, observed_at)
            self.assertEqual(state['state'], 'failed')
            self.assertEqual(jobs.required_news([state], None), [
                f"Архив: запуск {failed_at:%d.%m.%Y} завершился сбоем; длительность не установлена"
            ])

    def test_long_short_recovered_and_delivered_cutoff(self):
        self.assertIn('продолжается', jobs.required_news([episode(49)], None)[0])
        self.assertEqual(jobs.required_news([episode(23)], None), [])
        self.assertEqual(jobs.required_news([episode(24)], None), [])
        recovered = episode(97, True)
        self.assertEqual(recovered['state'], 'ok')
        self.assertIn('теперь работает', jobs.required_news([recovered], (NOW-timedelta(days=1)).isoformat())[0])
        self.assertEqual(jobs.required_news([recovered], NOW.isoformat()), [])
        self.assertTrue(jobs.required_news([episode(49)], NOW.isoformat()))

    def test_recovered_episode_does_not_claim_current_health_after_new_failure(self):
        rows = [journal(NOW-timedelta(days=4), "example.service: Failed with result 'timeout'."),
                journal(NOW-timedelta(days=2), "example.service: Failed with result 'timeout'."),
                journal(NOW-timedelta(hours=2), 'example.service: Deactivated successfully.'),
                journal(NOW-timedelta(hours=1), "example.service: Failed with result 'exit-code'.")]
        state = jobs.summarize(rows, CONFIG, NOW)
        self.assertEqual(state['state'], 'failed')
        news = jobs.required_news([state], None)
        self.assertIn('новый сбой', news[0])
        self.assertNotIn('теперь работает', news[0])

    def test_a_check_that_exits_with_findings_completed_its_run(self):
        config = dict(CONFIG, findings_exit_status=[1])
        rows = [journal(NOW - timedelta(days=2), 'example.service: Deactivated successfully.'),
                journal(NOW - timedelta(days=1), 'example.service: Main process exited, code=exited, status=1/FAILURE'),
                journal(NOW - timedelta(days=1), "example.service: Failed with result 'exit-code'.")]
        state = jobs.summarize(rows, config, NOW)
        self.assertEqual((state['state'], state['episodes']), ('ok', []))
        self.assertEqual(jobs.required_news([state], None), [])
        self.assertEqual(jobs.summarize(rows, CONFIG, NOW)['state'], 'failed')
        crashed = rows[:1] + [journal(NOW - timedelta(hours=1), 'example.service: Main process exited, code=exited, status=2/INVALIDARGUMENT'),
                              journal(NOW - timedelta(hours=1), "example.service: Failed with result 'exit-code'.")]
        self.assertEqual(jobs.summarize(crashed, config, NOW)['state'], 'failed')

    def test_source_unavailable_and_empty_are_unknown(self):
        with mock.patch.object(jobs.product_memory, 'installation', return_value={'regular_jobs':[CONFIG]}), \
             mock.patch.object(jobs.subprocess, 'run', side_effect=OSError('offline')):
            state = jobs.collect(NOW)
        self.assertEqual(state[0]['state'], 'unknown')
        self.assertIn('неизвестно', jobs.required_news(state, None)[0])
        self.assertEqual(jobs.summarize([], CONFIG, NOW)['state'], 'unknown')

    def test_preservation_report_and_newer_native_failure_without_journal(self):
        started = NOW - timedelta(days=2)
        finished = started + timedelta(minutes=2)
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            report, native = root / 'report.json', root / 'native.txt'
            report.write_text(json.dumps({
                'schema_version': 1, 'state': 'complete', 'exit_status': 0, 'unit': CONFIG['unit'],
                'hosts': ['fixture'], 'boot_id': 'boot', 'started_at': started.isoformat(),
                'finished_at': finished.isoformat(), 'started_monotonic_us': 11,
                'finished_monotonic_us': 19, 'errors': [],
                'servers': [{'host': 'fixture', 'errors': [], 'repositories': [
                    {'path': '/fixture', 'findings': ['Найдена неопубликованная ветка.'], 'errors': []}]}],
            }))
            settings = {'hosts': ['fixture'], 'max_age_days': 8,
                        'file_argv': ['cat', str(report)], 'unit_argv': ['cat', str(native)]}
            config = dict(CONFIG, journal_argv=['true'], preservation_report=settings)
            with mock.patch.object(jobs.product_memory, 'installation', return_value={'regular_jobs': [config]}):
                for changed, start_us, exit_us, active, result, code, status in (
                    (finished, 10, 20, 'inactive', 'success', 1, 0),
                    (finished + timedelta(minutes=1), 30, 40, 'failed', 'signal', 2, 9),
                ):
                    properties = {
                        'Id': CONFIG['unit'], 'BootID': 'boot', 'ActiveState': active, 'Result': result,
                        'ExecMainStartTimestamp': f'@{int(started.timestamp())}',
                        'StateChangeTimestamp': f'@{int(changed.timestamp())}',
                        'ExecMainStartTimestampMonotonic': start_us, 'ExecMainExitTimestampMonotonic': exit_us,
                        'ExecMainCode': code, 'ExecMainStatus': status,
                    }
                    native.write_text(''.join(f'{key}={value}\n' for key, value in properties.items()))
                    state = jobs.collect(NOW)[0]
                    if status == 0:
                        self.assertEqual((state['state'], state['last_success']), ('ok', finished.isoformat()))
                        self.assertEqual(state['report']['findings'], 1)
                    else:
                        self.assertEqual(state['state'], 'failed')
                        self.assertNotIn('report', state)
                        self.assertEqual(state['last_saved_report']['findings'], 1)
                        self.assertIn('signal', jobs.required_news([state], None)[0])

    def test_multiple_jobs_bounded_and_mandatory_even_after_success(self):
        states = [dict(episode(97, True), id=str(i), title=f'Работа {i}') for i in range(5)]
        facts = jobs.required_news(states, None)
        self.assertLessEqual(len(facts), 3)
        # The composer gets the facts and must not hide them in a quiet edition.
        text = daily.prompt({'regular_jobs': states}, '2026-11-16')
        for i in range(5): self.assertIn(f'Работа {i}', text.split('required_job_news')[-1])
        data = copy.deepcopy(SAMPLE); data['deviations'] = []
        with self.assertRaises(ValueError):
            daily.check_job_news(data, {'regular_jobs': states})
        data['deviations'] = [dict(text='Резервная копия кода не обновлялась пять дней; разбираюсь.', rows=[])]
        data['quiet'] = False
        daily.check_job_news(data, {'regular_jobs': states})

    def test_real_reader_to_packet_to_composer_to_news_with_controlled_transport(self):
        rows = [journal(NOW-timedelta(days=4), "example.service: Failed with result 'exit-code'."),
                journal(NOW-timedelta(days=2), "example.service: Failed with result 'exit-code'."),
                journal(NOW-timedelta(hours=1), 'example.service: Deactivated successfully.')]
        def read(argv, **kw):
            kw['stdout'].write(('\n'.join(json.dumps(x) for x in rows)).encode())
            return subprocess.CompletedProcess(argv, 0)
        with mock.patch.object(jobs.product_memory, 'installation', return_value={'regular_jobs':[CONFIG]}), \
             mock.patch.object(jobs.subprocess, 'run', side_effect=read):
            states = jobs.collect(NOW)
        told = 'Архив несколько раз завершался сбоем, затем успешно отработал; слежу.'
        answer = copy.deepcopy(SAMPLE); answer['deviations'] = [dict(text=told, rows=[])]
        with mock.patch.object(daily.subprocess, 'run', return_value=subprocess.CompletedProcess([],0,json.dumps(answer),'')) as model:
            data = daily.compose({'regular_jobs':states}, '2026-11-16')
        self.assertIn('last_success', model.call_args.kwargs['input'])
        self.assertIn('journal:example', model.call_args.kwargs['input'])
        self.assertIn('теперь работает', model.call_args.kwargs['input'].split('required_job_news')[-1])
        self.assertIn(told, daily.render_plain(data))
        self.assertIn(told, daily.render_html(data))


if __name__ == '__main__': unittest.main()
