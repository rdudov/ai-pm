"""Identity/evidence invariants. Meaning and factual quality require live review."""
import copy
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import subprocess
from unittest import mock

import pytest

import daily_standup as daily
import outbound
import process_map_state as observer
import product_memory
import standup_activity as activity
import startup_context
import task_news
import thread_tick

NOW = datetime(2026, 12, 15, 7, tzinfo=timezone.utc)
CONFIG = {"threads": {"alpha": {"title": "Направление", "projects": ["alpha"]}}}


def facts(*args):
    return {"events": [], "cursors": {}, "more": False}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    (tmp_path / 'tasks').mkdir()
    (tmp_path / 'state').mkdir()
    monkeypatch.setattr(product_memory, 'tasks_repo', lambda: tmp_path)
    monkeypatch.setattr(product_memory, 'installation', lambda: copy.deepcopy(CONFIG))
    monkeypatch.setattr(thread_tick, 'STATE_DIR', tmp_path / 'state')
    monkeypatch.setattr(task_news, 'engine_facts', facts)
    catalogue = []
    def query(args, limit=60, *, strict=False):
        assert args == ['--status', 'all'] and limit is None and strict
        return catalogue
    monkeypatch.setattr(observer, 'query_tasks', query)
    return tmp_path, catalogue


def task(runtime, number, stamp=None):
    root, catalogue = runtime
    directory = root / 'tasks' / f'{number}-example'
    directory.mkdir()
    catalogue.append({'id': number, 'title': 'Работа', 'path': str(directory),
                      'date': '2020-01-01', 'status': 'completed', 'projects': ['data/projects/alpha/project.md']})
    for name in ('task.md', 'findings.md', 'verification.md', 'trace.md'):
        p = directory / name
        p.write_text(f'{NOW.isoformat()} {name}: измерен результат на копии, без установки.\n')
        at = (stamp or NOW - timedelta(seconds=1)).timestamp()
        os.utime(p, (at, at))
    return directory


def document(inventory, disposition='result'):
    decisions, results = [], []
    for candidate in inventory['candidates']:
        decisions.append({'id': candidate['id'], 'disposition': disposition,
                          'at': NOW.isoformat(), 'reason': 'Прочитаны датированные первичные результаты.',
                          'evidence': [{'source': ref['source'], 'quote': Path(ref['source']).read_text()}
                                       for ref in candidate['sources']]})
        if disposition == 'result':
            results.append({'direction': 'alpha', 'task_ids': [candidate['id']],
                            'work': 'Измерение', 'detail': f'Получен результат варианта {candidate["id"]}.',
                            'outcome_ids': []})
    return {'intro': 'Продолжаю план.', 'headline': 'Получены результаты', 'plans': [],
            'outcomes': [], 'rows': [], 'extras': [], 'removed': [], 'waiting': [],
            'waiting_count': 0, 'questions': [], 'quiet': False,
            'activity_assessments': decisions, 'daily_results': results}


def test_full_inventory_is_not_a_plan_catalogue_status_date_or_first_n_filter(runtime):
    for i in range(1, 21):
        task(runtime, i)
    # A report copied later still needs semantic assessment, not exclusion.
    task(runtime, 99, NOW + timedelta(hours=1))
    old = task(runtime, 100, NOW - timedelta(days=2))
    (old / 'test-runtime').mkdir()
    (old / 'test-runtime' / 'findings.md').write_bytes(b'\xff')
    inventory = activity.collect(NOW, 'UTC')
    assert inventory['catalogue_count'] == 22
    assert {row['id'] for row in inventory['candidates']} == {str(i) for i in range(1, 21)} | {'99'}
    assert inventory['window'] == {'start': (NOW-timedelta(days=1)).isoformat(),
                                    'end': NOW.isoformat(), 'timezone': 'UTC', 'interval': '(start,end]'}
    assert inventory['directions']['alpha']['projects'] == ['alpha']
    assert not daily.mechanically_empty({'plan':'', 'snapshots':{}, 'threads':{}, 'daily_activity':inventory})


def test_product_receipt_includes_old_task_and_validates_actual_proof(runtime):
    directory = task(runtime, 1, NOW-timedelta(days=10))
    proof = directory / 'installed.json'
    proof.write_text('{"result":"installed and checked"}')
    receipt = {'outcome': {'checked_at': NOW.isoformat(), 'source': str(proof),
                           'sha256': activity.source(proof)['sha256']}}
    checkpoint = runtime[0] / 'state' / 'alpha.json'
    checkpoint.write_text(json.dumps({'task_news': {'tasks': {'1': {'last_outcome': receipt}}}}))
    value = activity.collect(NOW, 'UTC')
    assert value['candidates'][0]['receipts'][0]['proof']['source'] == str(proof)
    proof.write_text('different bytes')
    with pytest.raises(ValueError, match='квитанции изменился'):
        activity.collect(NOW, 'UTC')


def test_event_only_candidate_uses_all_public_pages_and_never_acknowledges_them(runtime, monkeypatch):
    directory = task(runtime, 1, NOW-timedelta(days=10))
    (directory / 'reviews').mkdir()
    (directory / 'reviews' / 'rounds.jsonl').write_text('{}\n')
    pages = [{'events': [{'fact': {'recorded_at': NOW.isoformat()}, 'id': str(i)}],
              'cursors': {'page': i}, 'more': i == 1} for i in (1, 2)]
    reader = mock.Mock(side_effect=pages)
    monkeypatch.setattr(task_news, 'engine_facts', reader)
    value = activity.collect(NOW, 'UTC')
    assert len(value['candidates'][0]['events']) == 2
    assert reader.call_args_list[1].args[1] == {'page': 1}
    assert (directory / 'reviews' / 'rounds.jsonl').read_text() == '{}\n'


def test_unreadable_source_partial_event_page_and_size_refuse_without_truncation(runtime, monkeypatch):
    directory = task(runtime, 1)
    (directory / 'findings.md').write_bytes(b'\xff')
    with pytest.raises(startup_context.InputLimitError, match='findings.md'):
        activity.collect(NOW, 'UTC')
    (directory / 'findings.md').write_text('complete original')
    monkeypatch.setattr(task_news, 'engine_facts', lambda *args: {'events': [], 'cursors': {}, 'more': True})
    with pytest.raises(ValueError, match='Неполная страница'):
        activity.collect(NOW, 'UTC')
    monkeypatch.setattr(task_news, 'engine_facts', facts)
    monkeypatch.setattr(activity, 'MAX_SOURCE_BYTES', 2)
    with pytest.raises(startup_context.InputLimitError):
        activity.collect(NOW, 'UTC')
    assert (directory / 'findings.md').read_text() == 'complete original'


@pytest.mark.parametrize('bad', ['missing', 'duplicate', 'foreign', 'invisible', 'twice', 'wrong_direction',
                                  'quiet', 'insufficient', 'no_quote', 'invented_quote'])
def test_closed_coverage_refuses_false_success(runtime, bad):
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory)
    if bad == 'missing': value['activity_assessments'] = []
    if bad == 'duplicate': value['activity_assessments'] *= 2
    if bad == 'foreign': value['activity_assessments'][0]['id'] = '999'
    if bad == 'invisible': value['daily_results'] = []
    if bad == 'twice': value['daily_results'] *= 2
    if bad == 'wrong_direction': value['daily_results'][0]['direction'] = 'excluded'
    if bad == 'quiet': value['quiet'] = True
    if bad == 'insufficient': value['activity_assessments'][0]['disposition'] = 'insufficient'
    if bad == 'no_quote': value['activity_assessments'][0]['evidence'] = []
    if bad == 'invented_quote': value['activity_assessments'][0]['evidence'][0]['quote'] = 'never in source'
    with pytest.raises((ValueError, KeyError)):
        daily.validate_composition(value, [], inventory)


@pytest.mark.parametrize('offset,accepted', [(0,True), (-86400,False), (-86399,True), (1,False)])
def test_actual_action_dates_obey_one_absolute_window(runtime, offset, accepted):
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory)
    value['activity_assessments'][0]['at'] = (NOW+timedelta(seconds=offset)).astimezone(timezone(timedelta(hours=3))).isoformat()
    if accepted:
        activity.validate(value, inventory)
    else:
        with pytest.raises(ValueError, match='вне общего окна'):
            activity.validate(value, inventory)


def test_changed_sources_and_unread_results_cannot_pass(runtime):
    directory = task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory)
    value['activity_assessments'][0]['evidence'] = value['activity_assessments'][0]['evidence'][:1]
    with pytest.raises(ValueError, match='findings/verification'):
        activity.validate(value, inventory)
    value = document(inventory)
    (directory / 'findings.md').write_text('new source')
    with pytest.raises(ValueError):
        activity.validate(value, inventory)


def test_same_work_multiple_traces_requires_one_confirmed_owner(runtime):
    task(runtime, 1); task(runtime, 2)
    inventory = activity.collect(NOW, 'UTC'); value = document(inventory)
    value['activity_assessments'][1].update(disposition='duplicate', duplicate_of='1')
    value['daily_results'].pop()
    activity.validate(value, inventory)
    value['activity_assessments'][1]['duplicate_of'] = '2'
    with pytest.raises(ValueError, match='Повтор требует'):
        activity.validate(value, inventory)


def test_twenty_results_five_prior_promises_one_future_step_mime_and_ledger(runtime, monkeypatch):
    for i in range(1,21): task(runtime, i)
    inventory = activity.collect(NOW, 'UTC'); value = document(inventory)
    previous = [{'id':f'prior-{i}', 'product':'Проверка', 'action':f'Бывший шаг {i}',
                 'result':'Ответ', 'deadline':'Вчера'} for i in range(5)]
    editions = [{'event_id':'daily:2026-12-14', 'plans':previous}]
    value['outcomes'] = [{'id':p['id'], 'status':'получилось', 'detail':'Проверка завершена.'} for p in previous]
    for i in range(5): value['daily_results'][i]['outcome_ids'] = [previous[i]['id']]
    value['plans'] = [{'product':'Следующая проверка', 'action':'Проверить иной вариант', 'result':'Сравнение', 'deadline':'Завтра'}]
    value['rows'] = [{'work':'Продолжение', 'outcome_ids':[], 'plan_indexes':[0]}]
    ledger_path = runtime[0] / 'outbound.json'
    monkeypatch.setattr(outbound, 'LEDGER', ledger_path)
    with outbound.Ledger() as ledger:
        outbound.remember_delivery(ledger.thread('portfolio'), event_id=editions[0]['event_id'],
                                   subject='Previous', body='Previous edition', kind='daily',
                                   now=NOW-timedelta(days=1), message_id='prior-gmail',
                                   daily_edition={'plans':previous})
    monkeypatch.setattr(thread_tick, 'MAIL_TO', 'user@example.test')
    monkeypatch.setattr(thread_tick, 'MAIL_SCRIPT', Path(__file__))
    monkeypatch.setattr(thread_tick, 'MAIL_PYTHON', Path(__file__))
    monkeypatch.setattr(daily, 'previous_editions', lambda *args: copy.deepcopy(editions))
    packet = {'plan':'Текущий план', 'snapshots':{}, 'threads':{}, 'daily_activity':inventory}
    monkeypatch.setattr(daily, 'source_packet', lambda *args: copy.deepcopy(packet))
    provider = mock.Mock(return_value=subprocess.CompletedProcess([],0,json.dumps(value),''))
    monkeypatch.setattr(daily.subprocess, 'run', provider)
    sender = mock.Mock(return_value='gmail-controlled')
    monkeypatch.setattr(thread_tick, 'send_mail', sender)
    assert daily.maybe_send(NOW)['action'] == 'send'
    provider.assert_called_once()
    assert daily.maybe_send(NOW)['action'] == 'skip'
    sender.assert_called_once()
    msg = BytesParser(policy=policy.default).parsebytes(sender.call_args.kwargs['raw_message'])
    for kind in ('plain','html'):
        body = msg.get_body(preferencelist=(kind,)).get_content()
        assert 'За сутки:' in body and 'UTC' in body
        assert 'следующих шагов 1' in body
        for row in value['daily_results']: assert body.count(row['detail']) == 1
    with outbound.Ledger() as ledger:
        actual = ledger.thread('portfolio')['daily_editions'][-1]
    assert len(actual['composition']['outcomes']) == 5
    assert actual['previous_event_id'] == editions[0]['event_id']
    assert len(actual['composition']['daily_results']) == 20
    assert '<table' in actual['html']


def test_no_actual_work_is_assessed_explicitly_and_cannot_be_fabricated_by_freshness(runtime):
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    for disposition in ('no_change','outside_scope'):
        value = document(inventory, disposition)
        activity.validate(value, inventory)
        value['daily_results'] = [{'direction':'alpha','task_ids':['1'],'work':'False','detail':'False','outcome_ids':[]}]
        with pytest.raises(ValueError, match='подтверждённая'):
            activity.validate(value, inventory)


def test_strict_catalogue_refuses_errors_but_legacy_observers_retain_their_policy(tmp_path):
    executable = tmp_path / 'index.py'; executable.touch()
    with mock.patch.object(observer, 'TASKS_INDEX', executable):
        for response in (subprocess.CompletedProcess([],1,'','unavailable'),
                         subprocess.CompletedProcess([],0,'broken',''),
                         subprocess.CompletedProcess([],0,'{}','')):
            with mock.patch.object(observer.subprocess,'run',return_value=response):
                with pytest.raises(ValueError):
                    observer.query_tasks(['--status','all'],limit=None,strict=True)
                assert observer.query_tasks(['--status','all'],limit=None) == []


def test_packet_and_complete_prompt_caps_count_actual_characters_without_slicing():
    for bound in (480000,600000):
        text = 'я' * bound
        assert startup_context.require_size(text,bound,'check') == text
        with pytest.raises(startup_context.InputLimitError):
            startup_context.require_size(text+'я',bound,'check')


def test_addressed_primary_proof_is_digest_bound_and_confined_before_read(runtime):
    directory = task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC'); value = document(inventory)
    proof = directory/'evidence'/'measurement.json'
    proof.parent.mkdir(); proof.write_text('{"count":42,"at":"2026-12-15T07:00:00+00:00"}')
    citation = {'source':str(proof), 'quote':'"count":42', 'sha256':activity.source(proof)['sha256']}
    value['activity_assessments'][0]['evidence'].append(citation)
    activity.validate(value, inventory)
    citation['sha256'] = 'wrong'
    with pytest.raises(ValueError): activity.validate(value, inventory)
    citation.update(source=str(runtime[0]/'outside.json'),quote='x')
    with mock.patch.object(activity, 'source', wraps=activity.source) as read:
        with pytest.raises((OSError,ValueError)): activity.validate(value, inventory)
        assert all(str(call.args[0]) != citation['source'] for call in read.call_args_list)


def test_prior_result_without_future_action_leaves_current_work_table():
    value = {'plans':[], 'outcomes':[{'id':'prior','status':'получилось','detail':'Итог закрыт'}],
             'rows':[{'work':'Законченная проверка','outcome_ids':['prior'],'plan_indexes':[]}],
             'intro':'', 'headline':'Итог', 'quiet':False,'waiting_count':0,
             'extras':[], 'questions':[], 'removed':[], 'waiting':[]}
    for body in (daily.render_plain(value), daily.render_html(value)):
        assert 'Итоги прежнего плана' in body
        assert body.count('Итог закрыт') == 1
        assert 'В работе' not in body and '<table' not in body


def test_manual_product_check_without_run_receipt_or_root_touch_is_candidate(runtime):
    directory = task(runtime, 1, NOW-timedelta(days=20))
    nested = directory/'product-owner'/'installed'
    nested.mkdir(parents=True)
    proof=nested/'acceptance.json';proof.write_text('{"at":"2026-12-15T07:00:00+00:00","result":"checked"}')
    value = activity.collect(NOW,'UTC')
    assert [row['id'] for row in value['candidates']] == ['1']
    assert value['candidates'][0]['product_records']['directories'] == [
        {'directory':str(nested),'files':[{'name':'acceptance.json'}]}]
