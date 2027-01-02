"""Identity/evidence invariants. Meaning and factual quality require live review."""
import copy
import hashlib
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest import mock

import pytest

import daily_standup as daily
from test_daily_standup import letter
import outbound
import process_map_state as observer
import product_memory
import product_goal
import regular_jobs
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
    monkeypatch.setattr(product_goal, 'root', lambda: tmp_path / 'goals')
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
    units = activity.assessment_units(inventory)
    for candidate in units.values():
        evidence = [{'source': ref['source'], 'quote': activity.read_source(Path(ref['source'])).decode()}
                    for ref in candidate['sources']]
        decisions.append({'id': candidate['id'], 'disposition': disposition,
                          'reason': 'Прочитаны датированные первичные результаты.',
                          'evidence': evidence, 'results': ([{'id':candidate['id']+'/1',
                              'at':NOW.isoformat(), 'finding':'Проверили вариант на копии.',
                              'takeaway': f'Получен результат варианта {candidate["id"]}.',
                              'evidence_indexes':list(range(len(evidence)))}]
                              if disposition == 'result' else [])})
        if disposition == 'result':
            results.append({'thread': 'alpha', 'task_ids': [candidate['task_id']],
                            'work': 'Измерение',
                            'result_ids': [candidate['id'] + '/1'],
                            'outcome_ids': [], 'plan_indexes': []})
    return letter({'intro': 'Продолжаю план.', 'headline': 'Получены результаты', 'plans': [],
                   'outcomes': [], 'removed': [], 'questions': [], 'quiet': False,
                   'activity_assessments': decisions, 'rows': results})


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
    assert inventory['threads']['alpha']['projects'] == ['alpha']
    assert not daily.mechanically_empty({'plan':'', 'snapshots':{}, 'threads':{}, 'daily_activity':inventory})


def test_large_inventory_keeps_complete_window_events_and_catalog(runtime, tmp_path, monkeypatch):
    task(runtime, 1)
    task(runtime, 2)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    facts_path = runtime[0] / "tasks" / "1-example" / "phases.json"
    facts_path.write_text("{}")
    events = [{"id": str(index), "fact": {"recorded_at": NOW.isoformat(), "detail": "я" * 2500}}
              for index in range(110)]
    monkeypatch.setattr(task_news, "engine_facts",
                        lambda *args: {"events": events, "cursors": {"page": 1}, "more": False})
    position = tmp_path / "standup-position.json"
    with pytest.raises(startup_context.InputLimitError, match="daily activity inventory"):
        activity.collect(NOW, "UTC", checkpoint_path=position)
    assert not position.exists()

    context = activity.collect(NOW, "UTC", snapshot=snapshot, checkpoint_path=position)
    assert position.is_file()
    assert len(startup_context.render(context)) < activity.INLINE_ACTIVITY_CHARS
    rebuilt = activity.read_activity(context, snapshot)
    assert len(startup_context.render(rebuilt)) > startup_context.MAX_PACKET_CHARS
    assert [row["events"] for row in rebuilt["candidates"]] == [events, events]
    assert len(activity.assessment_units(rebuilt)) == 2
    assert rebuilt["window"]["end"] == NOW.isoformat()

    omitted = copy.deepcopy(context)
    omitted["candidates"]["pages"].pop()
    with pytest.raises(activity.SourceUnavailable, match="не совпадает"):
        activity.read_activity(omitted, snapshot)

    ref = context["candidates"]["pages"][0]
    address = activity.snapshot_address(snapshot, Path(ref["source"]), ref["bytes"], ref["sha256"])
    address.unlink()
    with pytest.raises(activity.SourceUnavailable, match="Не прочитан снимок"):
        activity.read_activity(context, snapshot)


def test_product_receipt_includes_old_task_and_validates_actual_proof(runtime):
    directory = task(runtime, 1, NOW-timedelta(days=10))
    proof = directory / 'installed.json'
    proof.write_text('{"result":"installed and checked"}')
    receipt = {'outcome': {'checked_at': NOW.isoformat(), 'source': str(proof),
                           'sha256': activity.source(proof)['sha256']}}
    checkpoint = runtime[0] / 'state' / 'alpha.json'
    checkpoint.write_text(json.dumps({'task_news': {'tasks': {'1': {'last_outcome': receipt}}}}))
    value = activity.collect(NOW, 'UTC')
    units = activity.assessment_units(value)
    checked = next(unit for unit in units.values() if unit.get('primary_source') == str(proof))
    assert checked['required_sources'] == [str(proof)]
    assert checked['checks'] == [{'at': NOW.isoformat(), 'checkpoint': str(checkpoint), 'direction': 'alpha'}]
    complete = document(value)
    activity.validate(complete, value)
    root_only = copy.deepcopy(complete)
    root_only['activity_assessments'] = [row for row in complete['activity_assessments'] if row['id'] == '1']
    root_only['rows'] = complete['rows'][:1]
    with pytest.raises(ValueError, match='Каждый кандидат'):
        activity.validate(root_only, value)
    unread = copy.deepcopy(complete)
    next(row for row in unread['activity_assessments'] if row['id'] == checked['id'])['evidence'] = [
        {'source': str(directory/'findings.md'), 'quote': 'findings.md'}]
    with pytest.raises(ValueError, match='первичных оснований'):
        activity.validate(unread, value)
    proof.write_text('different bytes')
    with pytest.raises(ValueError, match='квитанции изменился'):
        activity.collect(NOW, 'UTC')


def test_appended_receipts_keep_versions_and_window_boundaries(runtime):
    directory = task(runtime, 43, NOW - timedelta(days=10))
    path = directory / "check.md"
    first = "Первая сверка без завершающего перевода строки".encode()
    second = first + "\nВторая сверка".encode()
    latest = second + "\nТретья сверка".encode()
    path.write_bytes(latest)
    start = NOW - timedelta(days=1)

    def receipt(raw, at):
        return {"outcome": {"checked_at": at.isoformat(), "source": str(path),
                            "sha256": hashlib.sha256(raw).hexdigest()}}

    early = receipt(first, start + timedelta(seconds=1))
    next_check = receipt(second, NOW)
    checkpoint = runtime[0] / "state/alpha.json"
    checkpoint.write_text(json.dumps({"task_news": {"tasks": {"43": {
        "last_outcome": next_check, "handled_pending": {
            "first": early, "again": early, "before": receipt(b"stale", start),
            "after": receipt(b"future", NOW + timedelta(seconds=1)),
        },
    }}}}))
    snapshot = runtime[0] / "snapshot"
    snapshot.mkdir()
    inventory = activity.collect(NOW, "UTC", start=start, snapshot=snapshot)
    observations = {item["primary_source"]: item for item in activity.assessment_units(inventory).values()
                    if "primary_source" in item}
    expected = {f"{path}#bytes=0,{len(first)}": (first, early),
                f"{path}#bytes=0,{len(second)}": (second, next_check), str(path): (latest, None)}
    assert observations.keys() == expected.keys()
    for address, (raw, check) in expected.items():
        unit = observations[address]
        assert unit["task_id"] == "43"
        ref, = unit["sources"]
        assert activity.read_inventory_source(
            Path(address), ref["bytes"], ref["sha256"], snapshot=snapshot).encode() == raw
        assert [r["at"] for r in unit.get("checks", [])] == ([check["outcome"]["checked_at"]] if check else [])

    position = runtime[0] / "daily-activity.json"
    saved = position.read_bytes()
    for invalid in (b"!" + latest[1:], first[:-1], None):
        if invalid is None:
            path.unlink()
        else:
            path.write_bytes(invalid)
        with pytest.raises(ValueError, match="check.md"):
            activity.collect(NOW, "UTC", start=start, snapshot=snapshot)
        assert position.read_bytes() == saved


def test_large_appended_receipt_keeps_exact_partial_last_part(tmp_path):
    path = tmp_path / "report.md"
    early = ("Сверка сделана.\n".encode() * 80000) + "Ранний итог.".encode()
    assert len(early) > activity.MAX_SOURCE_BYTES
    latest = early + "\nДальнейшая сверка.".encode()
    path.write_bytes(latest)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    sha = hashlib.sha256(early).hexdigest()
    current, versions = activity.receipt_versions(path, {sha}, snapshot=snapshot)
    proof = versions[sha]
    assert proof["source"] == f"{path}#bytes=0,{len(early)}"
    assert proof["parts"][:-1] == current["parts"][:-1]
    assert proof["parts"][-1]["bytes"] < current["parts"][-1]["bytes"]
    assert all(part["bytes"] <= activity.SOURCE_PART_BYTES for part in proof["parts"])
    assert "".join(activity.large_source_chunks(proof, snapshot)).encode() == early
    assert "".join(activity.large_source_chunks(current, snapshot)).encode() == latest
    activity.verify_large_citations(proof, {"Ранний итог."}, snapshot, require_reads=False)
    with pytest.raises(ValueError, match="Цитата отсутствует"):
        activity.verify_large_citations(proof, {"Дальнейшая сверка."}, snapshot, require_reads=False)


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
    if bad == 'invisible': value['rows'] = []
    if bad == 'twice': value['rows'] *= 2
    if bad == 'wrong_direction': value['rows'][0]['thread'] = 'excluded'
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
    value['activity_assessments'][0]['results'][0]['at'] = (NOW+timedelta(seconds=offset)).astimezone(timezone(timedelta(hours=3))).isoformat()
    if accepted:
        activity.validate(value, inventory)
    else:
        with pytest.raises(ValueError, match='вне общего окна'):
            activity.validate(value, inventory)


def test_gmail_delivery_is_bound_to_the_task_proof_and_receipt_date(runtime, monkeypatch):
    root = task(runtime, 1)
    message_id = "fixture-message-id"
    proof = root / "verification.md"
    proof.write_text(f"Вложение проверено позже. Квитанция отправки {message_id}.\n")
    store = runtime[0] / "sent"
    monkeypatch.setenv("GMAIL_SENT_DIR", str(store))
    path = store / message_id / "metadata.json"
    path.parent.mkdir(parents=True)
    metadata = {"message_id": message_id, "thread_id": "thread1", "rfc_message_id": "<message@example.test>",
                "from": "sender@example.test", "date": "Tue, 15 Dec 2026 08:00:00 +0000"}
    path.write_text(json.dumps(metadata))
    primary_path = thread_tick.STATE_DIR.parent / "standup-gmail-headers" / f"{message_id}.json"
    primary_path.parent.mkdir()
    headers = [{"name": "Message-ID", "value": metadata["rfc_message_id"]},
               {"name": "From", "value": metadata["from"]}]
    captured = {"id": message_id, "threadId": metadata["thread_id"], "labelIds": ["SENT"],
                "payload": {"headers": headers}}
    with pytest.raises(activity.SourceUnavailable, match="исходного Date"):
        activity.gmail_receipt(message_id)
    primary_path.write_text(json.dumps(captured))
    with pytest.raises(activity.SourceUnavailable, match="исходного Date"):
        activity.gmail_receipt(message_id)
    headers.append({"name": "Date", "value": "Mon, 14 Dec 2026 23:00:00 -0800"})
    primary_path.write_text(json.dumps(captured))
    inventory = activity.collect(NOW, "UTC")
    value = document(inventory)
    result = value["activity_assessments"][0]["results"][0]
    primary = activity.gmail_receipt(message_id)
    assert primary["at"] == NOW.isoformat()
    result["gmail_receipt"] = primary["receipt"]
    activity.validate(value, inventory)

    primary_path.write_text(json.dumps(captured) + "\n")
    with pytest.raises(ValueError, match="Дата или байты"):
        activity.validate(value, inventory)
    primary_path.write_text(json.dumps(captured))
    for changed in ({"id": "foreign"}, {"threadId": "foreign"}, {"labelIds": ["INBOX"]},
                    {"payload": {"headers": headers + [headers[-1]]}},
                    {"payload": {"headers": headers[:-1] + [{"name": "Date", "value": "15 Dec 2026 07:00:00 -0000"}]}},
                    {"payload": {"headers": headers[1:]}},
                    {"payload": {"headers": headers[:1] + headers[2:]}}):
        primary_path.write_text(json.dumps({**captured, **changed}))
        with pytest.raises(activity.SourceUnavailable, match="исходного Date"):
            activity.validate(value, inventory)
    primary_path.write_text(json.dumps(captured))

    result["at"] = (NOW - timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="Дата или байты"):
        activity.validate(value, inventory)
    result["at"] = primary["at"]
    with pytest.raises(ValueError, match="вне общего окна"):
        activity.validate(value, {**inventory, "window": {**inventory["window"],
                          "start": NOW.isoformat(), "end": (NOW + timedelta(days=1)).isoformat()}})

    evidence = value["activity_assessments"][0]["evidence"]
    indexes = result["evidence_indexes"]
    result["evidence_indexes"] = [index for index in indexes if evidence[index]["source"] != str(proof)]
    with pytest.raises(ValueError, match="цитату подтверждения"):
        activity.validate(value, inventory)
    result["evidence_indexes"] = indexes
    path.write_text(json.dumps({**metadata, "message_id": "foreign"}))
    with pytest.raises(activity.SourceUnavailable):
        activity.validate(value, inventory)
    path.write_text(json.dumps({**metadata, "from": ""}))
    with pytest.raises(activity.SourceUnavailable):
        activity.validate(value, inventory)


@pytest.mark.parametrize("second", ["valid", "stale", "partial", "tampered", "symlink", "incomplete"])
def test_composer_reads_only_the_current_receipted_complete_file(runtime, monkeypatch, second):
    task(runtime, 1)
    inventory = activity.collect(NOW, "UTC")
    answer = document(inventory)
    complete = json.dumps(answer, ensure_ascii=False).encode()
    calls = []

    def engine(command, *, input, **kwargs):
        path = Path(json.loads(re.search(r'в ("[^"\n]*/response-\d\.json")', input)[1]))
        attempt = re.search(r'"standup_attempt": "([a-f0-9]{64})"', input)[1]
        calls.append((path, attempt))
        if len(calls) == 1:
            path.write_bytes(complete)
            return subprocess.CompletedProcess(command, 0, str(path), "")
        previous, previous_attempt = calls[0]
        # The rejected answer stays on disk for the correction, under its own name.
        assert path != previous and previous.exists() and attempt != previous_attempt
        assert json.dumps(str(previous), ensure_ascii=False) in input.rsplit("лежит в", 1)[1]
        blob = b"\n" * 1_000_000 + complete
        if second == "partial":
            blob = blob[:-1]
        elif second == "incomplete":
            blob = json.dumps({**answer, "rows": []}).encode()
        if second == "symlink":
            other = runtime[0] / "other.json"
            other.write_bytes(blob)
            path.symlink_to(other)
        else:
            path.write_bytes(blob + b"\n" if second == "tampered" else blob)
        receipt = {"standup_attempt": previous_attempt if second == "stale" else attempt,
                   "sha256": hashlib.sha256(blob).hexdigest()}
        return subprocess.CompletedProcess(command, 0, json.dumps(receipt), "")

    monkeypatch.setattr(daily.subprocess, "run", engine)
    packet = {"daily_activity": inventory}
    if second == "valid":
        assert daily.compose(packet, "2026-12-15") == answer
    else:
        with pytest.raises(ValueError):
            daily.compose(packet, "2026-12-15")
    assert len(calls) == 2 and not any(path.parent.exists() for path, _ in calls)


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


def test_appended_report_keeps_earlier_bytes_and_next_collection_reads_addition(runtime):
    directory = task(runtime, 1)
    report = directory / "verification.md"
    before = activity.collect(NOW, "UTC")
    answer = document(before)
    later = NOW + timedelta(hours=1)
    addition = f"{later.isoformat()} Проверка дополнительных данных дала другой результат."
    report.write_text(report.read_text() + addition + "\n")
    activity.validate(answer, before)

    row = answer["activity_assessments"][0]
    row["results"][0]["evidence_indexes"].append(len(row["evidence"]))
    row["evidence"].append({"source": str(report), "quote": addition})
    with pytest.raises(ValueError, match="Цитата отсутствует в байтах описи"):
        activity.validate(answer, before)

    after = activity.collect(later, "UTC")
    answer = document(after)
    answer["activity_assessments"][0]["results"][0]["at"] = later.isoformat()
    activity.validate(answer, after)
    assert any(addition in citation["quote"] for citation in answer["activity_assessments"][0]["evidence"])


def test_goal_replacement_uses_exact_owner_archive_and_refuses_corruption(runtime):
    goal = product_goal.root() / "0042.json"
    goal.parent.mkdir()
    goal.write_text('{"id":"0042","state":"old"}\n')
    expected = activity.source(goal)
    archived = product_memory.archive_current(goal, goal.parent / "history" / goal.stem)
    goal.write_text('{"id":"0042","state":"new"}\n')
    assert activity.read_inventory_source(goal, expected["bytes"], expected["sha256"]) == archived.read_text()

    goal.write_text('{"id":"0043","state":"new"}\n')
    with pytest.raises(startup_context.InputLimitError, match="Повреждена текущая цель"):
        activity.read_inventory_source(goal, expected["bytes"], expected["sha256"])
    goal.write_text('{"id":"0042","state":"new"}\n')
    archived.write_text(archived.read_text() + "\n")
    with pytest.raises(startup_context.InputLimitError, match="Не совпадают байты"):
        activity.read_inventory_source(goal, expected["bytes"], expected["sha256"])
    goal.unlink()
    with pytest.raises(startup_context.InputLimitError, match="не прочитан"):
        activity.read_inventory_source(goal, expected["bytes"], expected["sha256"])


def test_unrecoverable_inventory_drift_does_not_retry_composition(runtime, monkeypatch):
    directory = task(runtime, 1)
    inventory = activity.collect(NOW, "UTC")
    answer = document(inventory)
    report = directory / "verification.md"
    report.write_text("!" + report.read_text()[1:])
    provider = mock.Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(answer), ""))
    monkeypatch.setattr(daily.subprocess, "run", provider)
    with pytest.raises(activity.SourceUnavailable, match="Не совпадают байты"):
        daily.compose({"daily_activity": inventory}, "2026-12-15")
    provider.assert_called_once()


def test_duplicate_is_one_observed_result_and_leaves_other_results_visible(runtime):
    task(runtime, 1); task(runtime, 2)
    inventory = activity.collect(NOW, 'UTC'); value = document(inventory)
    row = value['activity_assessments'][1]
    match, = row['results']
    distinct = {**match, 'id': '2/2'}
    row['results'].append(distinct)
    match.pop('takeaway')
    match.update(duplicate_of='1/1', same_outcome='Обе записи подтверждают одно измерение.')
    value['rows'][1]['result_ids'] = ['2/2']
    activity.validate(value, inventory)
    for wrong_target in ('1', '2/1', 'foreign/1'):
        match['duplicate_of'] = wrong_target
        with pytest.raises(ValueError, match='Повтор требует'):
            activity.validate(value, inventory)
    match['duplicate_of'] = '1/1'
    row.update(disposition='duplicate', duplicate_of='1')
    with pytest.raises(ValueError, match='Неизвестный исход'):
        activity.validate(value, inventory)


@pytest.mark.parametrize("indexes", [[], [-1], [True], [999], [0, 0], ["0"]])
def test_evidence_indexes_must_identify_distinct_citations_in_the_assessment(runtime, indexes):
    task(runtime, 1)
    inventory = activity.collect(NOW, "UTC")
    answer = document(inventory)
    answer["activity_assessments"][0]["results"][0]["evidence_indexes"] = indexes
    with pytest.raises(ValueError, match="собственные цитаты"):
        activity.validate(answer, inventory)


def test_twenty_results_five_prior_promises_one_future_step_mime_and_ledger(runtime, monkeypatch):
    tasks = [task(runtime, i) for i in range(1, 21)]
    inventory = activity.collect(NOW, 'UTC'); value = document(inventory)
    previous = [{'id':f'prior-{i}', 'product':'Проверка', 'action':f'Бывший шаг {i}',
                 'result':'Ответ', 'deadline':'Вчера'} for i in range(5)]
    editions = [{'event_id':'daily:2026-12-14', 'plans':previous, 'body':'Previous edition'}]
    value['outcomes'] = [{'id':p['id'], 'status':'получилось', 'detail':'Проверка завершена.'} for p in previous]
    for i in range(5): value['rows'][i]['outcome_ids'] = [previous[i]['id']]
    value['plans'] = [{'product':'Следующая проверка', 'action':'Проверить иной вариант', 'result':'Сравнение', 'deadline':'Завтра', 'due_at':None}]
    value['rows'][0]['plan_indexes'] = [0]
    # The unreadable regular job is news the composer must tell in its words.
    value['deviations'] = [{'text': 'Журнал копии кода не читается; выясняю, работает ли она.', 'rows': []}]
    value['quiet'] = False
    ledger_path = runtime[0] / 'outbound.json'
    monkeypatch.setattr(outbound, 'LEDGER', ledger_path)
    with outbound.Ledger() as ledger:
        outbound.remember_delivery(ledger.thread('portfolio'), event_id=editions[0]['event_id'],
                                   subject='Previous', body='Previous edition', kind='daily',
                                   now=NOW-timedelta(days=1), message_id='prior-gmail',
                                   daily_edition={'plans':previous, 'body':editions[0]['body']})
    monkeypatch.setattr(thread_tick, 'MAIL_TO', 'user@example.test')
    monkeypatch.setattr(thread_tick, 'MAIL_SCRIPT', Path(__file__))
    monkeypatch.setattr(thread_tick, 'MAIL_PYTHON', Path(__file__))
    job = dict(id='code-backup', title='Копия кода', unit='example.service',
               source='journal:example', journal_argv=['journal-read'])
    with mock.patch.object(product_memory, 'installation', return_value={'regular_jobs': [job]}), \
         mock.patch.object(regular_jobs.subprocess, 'run', side_effect=OSError('journal unavailable')):
        jobs = regular_jobs.collect(NOW)
    packet = {'plan':'Текущий план', 'snapshots':{}, 'threads':{}, 'daily_activity':inventory,
              'regular_jobs':jobs}
    snapshots = []

    # The day's window ends at the collection hour; here that is NOW itself.
    monkeypatch.setattr(daily, 'COLLECT_AT', NOW.astimezone(daily.DAY_ZONE).time())
    monkeypatch.setattr(activity, 'INLINE_ACTIVITY_CHARS', 1)

    def collect_packet(moment, *, snapshot, start=None, carried=None):
        assert moment == NOW and start == NOW - timedelta(hours=24)
        snapshots.append(snapshot)
        return {**packet, 'daily_activity': activity.collect(moment, 'UTC', snapshot=snapshot, start=start)}

    def compose_after_replacement(*args, input, **kwargs):
        assert f'--snapshot "{snapshots[0]}" --source' in input
        (tasks[0] / 'findings.md').write_text('Сокращённая новая редакция.')
        request = json.loads(input.split('Источник:\n', 1)[1])
        assert request['required_job_news'] == ['Копия кода: состояние неизвестно, журнал недоступен']
        assert activity.read_activity(request['daily_activity'], snapshots[0]) == inventory
        ref = request['previous_editions'][0]['body_source']
        text = activity.read_inventory_source(Path(ref['source']), ref['bytes'], ref['sha256'], snapshot=snapshots[0])
        value['previous_edition_reads'] = [{'source':ref['source'], 'quote':text}]
        return subprocess.CompletedProcess([], 0, json.dumps(value), '')

    monkeypatch.setattr(daily, 'source_packet', collect_packet)
    provider = mock.Mock(side_effect=compose_after_replacement)
    monkeypatch.setattr(daily.subprocess, 'run', provider)
    sender = mock.Mock(return_value='gmail-controlled')
    monkeypatch.setattr(thread_tick, 'send_mail', sender)
    validate_activity = mock.Mock(wraps=activity.validate)
    monkeypatch.setattr(activity, 'validate', validate_activity)
    assert daily.maybe_send(NOW)['action'] == 'send'
    provider.assert_called_once()
    assert len(snapshots) == 1 and not snapshots[0].exists()
    monkeypatch.setattr(daily, 'maybe_cleanup', lambda *args: None)  # its own pass, tested in test_daily_standup
    assert daily.maybe_send(NOW)['action'] == 'skip'
    validate_activity.assert_called_once()
    sender.assert_called_once()
    msg = BytesParser(policy=policy.default).parsebytes(sender.call_args.kwargs['raw_message'])
    assert str(msg['Subject']).endswith(value['headline'])
    assert 'вопросов' not in str(msg['Subject'])
    for kind in ('plain','html'):
        body = msg.get_body(preferencelist=(kind,)).get_content()
        assert 'По направлениям' in body and 'Работа — идёт. За сутки: идёт 20.' in body
        assert 'Все работы суток (20) по направлениям — во вложении.' in body
        assert 'Журнал копии кода не читается' in body
    attachment = next(part for part in msg.walk() if part.get_filename()).get_content()
    for checked in value['activity_assessments']:
        for result in checked['results']:
            assert attachment.count(result['takeaway']) == 1
    with outbound.Ledger() as ledger:
        actual = ledger.thread('portfolio')['daily_editions'][-1]
    assert len(actual['composition']['outcomes']) == 5
    assert actual['previous_event_id'] == editions[0]['event_id']
    assert len(actual['composition']['rows']) == 20
    assert '<table' not in actual['html']
    facts = [daily.standup_letter.row_facts(actual['composition'], row) for row in actual['composition']['rows']]
    assert facts[0][2] == 'Проверить иной вариант → Сравнение'
    assert facts[-1][2:] == ['', '']


@pytest.mark.parametrize('bad', ['separate', 'blank', 'placeholder', 'too_long', 'line_break', 'unlinked', 'summary',
                                  'foreign_result', 'foreign_promise', 'foreign_plan'])
def test_response_rejects_unrenderable_or_unlinked_table(runtime, bad):
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory)
    row = value['rows'][0]
    result = value['activity_assessments'][0]['results'][0]
    if bad == 'separate':
        value['daily_results'] = value['rows']
        value['rows'] = []
    elif bad == 'blank':
        result['takeaway'] = ' '
    elif bad == 'placeholder':
        result['takeaway'] = '—'
    elif bad == 'too_long':
        result['takeaway'] = 'я' * 91
    elif bad == 'line_break':
        result['takeaway'] += '\n'
    elif bad == 'summary':
        row['summary'] = 'Переписанная ячейка'
    elif bad == 'unlinked':
        row['result_ids'] = []
    elif bad == 'foreign_result':
        row['result_ids'] = ['2/1']
    elif bad == 'foreign_promise':
        row['outcome_ids'] = ['unknown']
    elif bad == 'foreign_plan':
        row['plan_indexes'] = [0]
    with pytest.raises(ValueError):
        daily.parse_composition(json.dumps(value), [], inventory)


def test_no_actual_work_is_assessed_explicitly_and_cannot_be_fabricated_by_freshness(runtime):
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    for disposition in ('no_change','outside_scope'):
        value = document(inventory, disposition)
        activity.validate(value, inventory)
        value['rows'] = [{'thread': 'alpha', 'task_ids': ['1'], 'work': 'False',
                                   'result_ids': ['1/1'], 'outcome_ids': []}]
        with pytest.raises(ValueError, match='подтверждённ'):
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


def test_prior_result_without_future_action_stays_in_yesterday_column():
    value = letter({'plans':[], 'outcomes':[{'id':'prior','status':'получилось','detail':'Итог закрыт'}],
                    'rows':[{'work':'Законченная проверка','outcome_ids':['prior'],'plan_indexes':[],'state':'done'}],
                    'intro':'', 'headline':'Итог', 'quiet':False, 'questions':[], 'removed':[]})
    body = daily.render_plain(value)
    assert 'сделано 1' in body and 'Законченная проверка' not in body
    assert 'Законченная проверка' in daily.standup_letter.render_attachment(value, '15.12.2026')
    assert daily.standup_letter.render_attachment(value, '15.12.2026').count('✓ Итог закрыт') == 1
    assert daily.standup_letter.row_facts(value, value['rows'][0]) == ['✓ Итог закрыт', '', '', '']


def test_manual_product_check_without_run_receipt_or_root_touch_is_candidate(runtime):
    directory = task(runtime, 1, NOW-timedelta(days=20))
    nested = directory/'product-owner'/'installed'
    nested.mkdir(parents=True)
    proof=nested/'acceptance.json';proof.write_text('{"at":"2026-12-15T07:00:00+00:00","result":"checked"}')
    # An in-place write leaves an existing directory's mtime unchanged.
    stale = (NOW-timedelta(days=20)).timestamp()
    os.utime(nested, (stale, stale))
    os.utime(nested.parent, (stale, stale))
    value = activity.collect(NOW,'UTC')
    assert [row['id'] for row in value['candidates']] == ['1']
    [group] = value['candidates'][0]['product_records']
    assert group == {'directory': str(nested), 'files': [proof.name]}
    assert activity.read_source(Path(group['directory']) / group['files'][0]) == proof.read_bytes()
    # A touch still asks the composer for a decision; freshness proves no work.
    proof.write_text('{}')
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory, 'no_change')
    value['quiet'] = True
    activity.validate(value, inventory)
    assert not value['rows']


def test_direct_evidence_decisions_respect_window_and_exact_address(runtime):
    directory = task(runtime, 1, NOW - timedelta(days=20))

    def put(name, at, **extra):
        path = directory / "evidence" / name / "decision.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"at": at.isoformat(), "owner": "Product owner",
                                    "reason": "Checked restoration.", **extra}))
        return path

    primary = put("restoration", NOW, task=1)
    put("before", NOW - timedelta(days=1, seconds=1))
    put("left-edge", NOW - timedelta(days=1))
    put("future", NOW + timedelta(seconds=1))
    put("foreign-copy", NOW, task=2)
    put("archive/nested", NOW)
    put("test-runtime", NOW)
    put("fixture", NOW, owner=None)
    (primary.parent / "raw.json").write_bytes(b"\xff")
    stale = (NOW - timedelta(days=20)).timestamp()
    os.utime(primary.parent, (stale, stale))
    os.utime(primary.parent.parent, (stale, stale))

    inventory = activity.collect(NOW, "UTC")
    units = activity.assessment_units(inventory)
    direct = [unit for unit in units.values() if "primary_source" in unit]
    assert [unit["primary_source"] for unit in direct] == [str(primary)]
    assert direct[0]["required_sources"] == [str(primary)]
    no_change = document(inventory, "no_change")
    no_change["quiet"] = True
    activity.validate(no_change, inventory)
    with pytest.raises(ValueError, match="Каждый кандидат"):
        no_change["activity_assessments"].pop()
        activity.validate(no_change, inventory)

    primary.write_bytes(b"\xff")
    with pytest.raises(startup_context.InputLimitError, match="decision.json"):
        activity.collect(NOW, "UTC")



def test_goal_and_receipt_share_one_primary_assessment_with_all_checkpoints(runtime):
    directory = task(runtime, 1, NOW-timedelta(days=20))
    proof = directory / "evidence" / "check" / "decision.json"
    proof.parent.mkdir(parents=True)
    proof.write_text(json.dumps({"at": NOW.isoformat(), "owner": "Product owner",
                                 "reason": "Restoration verified."}))
    goal_root = product_goal.root(); goal_root.mkdir()
    (goal_root/'01.json').write_text(json.dumps({'id':'01','thread':'alpha','main_task':1,
        'waiting':{'at':NOW.isoformat(),'src':str(proof)}}))
    receipt = {'outcome':{'checked_at':NOW.isoformat(),'source':str(proof),
        'sha256':activity.source(proof)['sha256']}}
    (runtime[0]/'state'/'alpha.json').write_text(json.dumps({'task_news':{'tasks':{'1':{
        'last_outcome':receipt,'handled_pending':{'event':receipt}}}}}))
    inventory = activity.collect(NOW, 'UTC')
    units = [u for u in activity.assessment_units(inventory).values() if u.get('primary_source') == str(proof)]
    assert len(units) == 1 and len(units[0]['checks']) == 1
    assert len(units[0]['sources']) == 2  # goal context and its primary proof
    activity.validate(document(inventory), inventory)


def test_receipt_goal_race_keeps_both_digests_so_compaction_refuses(runtime, monkeypatch):
    directory = task(runtime, 1)
    proof = directory/'checked.json'; proof.write_text('{"result":"checked"}')
    receipt = {'outcome':{'checked_at':NOW.isoformat(),'source':str(proof),
        'sha256':activity.source(proof)['sha256']}}
    (runtime[0]/'state'/'alpha.json').write_text(json.dumps({'task_news':{'tasks':{'1':{
        'last_outcome':receipt}}}}))
    def raced(*args, snapshot=None):
        proof.write_text('{"result":"changed during collection"}')
        return {'1':[{'id':'1:goal','primary_source':str(proof),'sources':[activity.source(proof)]}]}
    monkeypatch.setattr(activity, 'goal_observations', raced)
    with pytest.raises(ValueError, match='изменился во время сбора'):
        activity.collect(NOW, 'UTC')


def test_current_closed_and_addressed_history_sources_survive_stale_roots(runtime, monkeypatch):
    directory = task(runtime, 1, NOW-timedelta(days=20))
    goal_root = product_goal.root(); goal_root.mkdir()
    proof_dir = directory/'evidence'/'deeper'/'observed'
    proof_dir.mkdir(parents=True)
    original = {'id':'01','thread':'alpha','main_task':1,'correctives':[],
                'waiting':{'at':NOW.isoformat(),'src':str(proof_dir/'first.json')}}
    (proof_dir/'first.json').write_text('{"result":"measurement"}')
    history = goal_root/'history'/'01';history.mkdir(parents=True)
    (history/'01-original.json').write_text(json.dumps(original))
    (goal_root/product_goal.JOURNAL).write_text(json.dumps({
        'at':NOW.isoformat(),'goal':'01','event':'wait','src':str(proof_dir/'first.json')})+'\n')
    # A settled repair's proof uses the goal owner's exact immutable address.
    task(runtime, 2, NOW-timedelta(days=20))
    (history/'corrective-2-1.json').write_text(json.dumps({'task':2,'accepted':{
        'at':NOW.isoformat(),'src':str(proof_dir/'first.json')}}))
    current = {**original, 'state':'closed', 'waiting':None,
               'closed':{'at':NOW.isoformat(),'src':str(proof_dir/'installed.json')},
               'settled_correctives':{'accepted':[2]}}
    (proof_dir/'installed.json').write_text('{"result":"installation"}')
    (goal_root/'01.json').write_text(json.dumps(current))
    # Old recursive archive access must be unnecessary, even with bad bytes.
    (history/'archive').mkdir(); (history/'archive'/'bad.json').write_bytes(b'\xff')
    monkeypatch.setattr(Path,'rglob',lambda *args: pytest.fail('Recursive archive walk'))
    inventory = activity.collect(NOW,'UTC')
    assert {row['id'] for row in inventory['candidates']} == {'1','2'}
    units = activity.assessment_units(inventory)
    assert {str(proof_dir/name) for name in ['first.json','installed.json']} <= {
        ref['source'] for unit in units.values() for ref in unit['sources']}
    value = document(inventory);activity.validate(value,inventory)
    # Root result alone formerly passed and now leaves primary units unassessed.
    value['activity_assessments'] = [row for row in value['activity_assessments'] if row['id'] in {'1','2'}]
    with pytest.raises(ValueError,match='Каждый кандидат'):
        activity.validate(value,inventory)


def test_distinct_takeaways_share_a_cell_and_intermediate_stage_requires_same_row_target(runtime):
    task(runtime,1)
    inventory = activity.collect(NOW,'UTC');value = document(inventory)
    second = copy.deepcopy(value['activity_assessments'][0]['results'][0])
    second['id'] = '1/2'; second['at'] = (NOW-timedelta(hours=1)).isoformat()
    second['takeaway'] = 'Развёртывание проверили. Метрик ещё нет.'
    value['activity_assessments'][0]['results'].append(second)
    with pytest.raises(ValueError,match='Каждый подтверждённый результат'):
        activity.validate(value,inventory)
    row = value['rows'][0]
    row['result_ids'].append('1/2')
    daily.validate_composition(value, [], inventory)
    assert daily.standup_letter.row_facts(value, row)[1].endswith(second['takeaway'])
    assert second['takeaway'] in daily.standup_letter.render_attachment(value, '15.12.2026')
    second.pop('takeaway')
    with pytest.raises(ValueError, match='Самостоятельный исход'):
        daily.validate_composition(value, [], inventory)
    second['stage_of'] = '1/2'
    with pytest.raises(ValueError, match='Этап требует видимый'):
        daily.validate_composition(value, [], inventory)
    second['stage_of'] = '1/1'
    daily.validate_composition(value, [], inventory)
    assert daily.standup_letter.row_facts(value, row)[1] == value['activity_assessments'][0]['results'][0]['takeaway']
    row['result_ids'][1] = '1/1'
    with pytest.raises(ValueError,match='Каждый подтверждённый результат'):
        activity.validate(value,inventory)


def test_prior_outcome_is_visible_unless_it_links_to_a_covering_takeaway(runtime):
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory)
    row = value['rows'][0]
    previous = [{'plans': [{'id': 'prior', 'action': 'Сверить итог'}]}]
    takeaway = value['activity_assessments'][0]['results'][0]['takeaway']
    row['outcome_ids'] = ['prior']
    value['outcomes'] = [{'id': 'prior', 'status': 'получилось', 'detail': takeaway}]
    daily.validate_composition(value, previous, inventory)
    # The promise's own outcome is «Из плана»; an unmatched result is «Сверх плана».
    assert daily.standup_letter.row_facts(value, row)[:2] == [f'✓ {takeaway}', takeaway]
    row['outcome_in_results'] = {'prior': '1/1'}
    daily.validate_composition(value, previous, inventory)
    assert daily.standup_letter.row_facts(value, row)[:2] == [takeaway, '']
    row['outcome_in_results'] = {'prior': 'foreign/1'}
    with pytest.raises(ValueError, match='Совпавшее обещание'):
        daily.validate_composition(value, previous, inventory)


def test_snapshot_survives_replacement_and_refuses_missing_or_altered_bytes(runtime):
    directory = task(runtime, 1)
    snapshot = runtime[0] / 'snapshot'
    snapshot.mkdir()
    inventory = activity.collect(NOW, 'UTC', snapshot=snapshot)
    value = document(inventory)
    proof = directory / 'findings.md'
    ref = next(x for x in activity.assessment_units(inventory)['1']['sources'] if x['source'] == str(proof))
    original = proof.read_bytes()
    replacement = directory / 'replacement.md'
    replacement.write_text('Доработанный отчёт.')
    replacement.replace(proof)
    activity.validate(value, inventory, snapshot=snapshot)
    with pytest.raises(activity.SourceUnavailable):
        activity.validate(value, inventory)

    address = activity.snapshot_address(snapshot, proof, ref['bytes'], ref['sha256'])
    with pytest.raises(startup_context.InputLimitError):
        activity.read_inventory_source(replacement, ref['bytes'], ref['sha256'], snapshot=snapshot)
    for bad_bytes in (original[:-1], b'!' + original[1:]):
        address.write_bytes(bad_bytes)
        with pytest.raises(activity.SourceUnavailable):
            activity.validate(value, inventory, snapshot=snapshot)
    address.unlink()
    with pytest.raises(activity.SourceUnavailable):
        activity.validate(value, inventory, snapshot=snapshot)


def test_goal_source_bytes_and_missing_goal_refuse_instead_of_quiet(runtime):
    task(runtime,1,NOW-timedelta(days=20))
    goal_root=product_goal.root();goal_root.mkdir()
    path=goal_root/'01.json';path.write_bytes(b'\xff')
    with pytest.raises(ValueError):
        activity.collect(NOW,'UTC')
    path.write_text(json.dumps({'id':'01','thread':'alpha','main_task':1,'closed':None}))
    inventory=activity.collect(NOW,'UTC');value=document(inventory)
    path.write_text(path.read_text()+' ')
    with pytest.raises(activity.SourceUnavailable, match="не прочитан.*history"):
        activity.validate(value,inventory)


def test_fresh_goal_source_probe_failure_refuses_without_a_quiet_inventory(runtime, monkeypatch):
    directory=task(runtime,1,NOW-timedelta(days=20))
    goal_root=product_goal.root();goal_root.mkdir()
    proof=directory/'evidence.json';proof.write_text('{}')
    (goal_root/'01.json').write_text(json.dumps({'id':'01','thread':'alpha','main_task':1,
                                               'waiting':{'src':str(proof)}}))
    is_file=Path.is_file
    def failed(path):
        if path==proof:raise PermissionError('source unavailable')
        return is_file(path)
    monkeypatch.setattr(Path,'is_file',failed)
    with pytest.raises(startup_context.InputLimitError,match='Не прочитан источник свежей цели'):
        activity.collect(NOW,'UTC')


def test_edition_projection_snapshots_full_bodies_without_mutating_storage(tmp_path):
    edition={'event_id':'old','at':NOW.isoformat(),'message_id':'receipt',
             'plans':[{'id':'promise'}], 'body':'Full plain','html':'Full HTML',
             'composition':{'plans':[{'id':'promise'}],'activity_assessments':[{'evidence':'я'*57000}],
                            'daily_results':[{'detail':'Distinct conclusion'}]}}
    original=copy.deepcopy(edition)
    projected=daily.edition_context([edition], snapshot=tmp_path)[0]
    assert edition==original
    assert 'body' not in projected and 'html' not in projected
    assert projected['plans']==edition['plans'] and projected['message_id']=='receipt'
    ref=projected['composition_source']
    assert ref['source'].endswith('/0/composition')
    assert 'composition' not in projected
    assert ref['projection_sha256']==startup_context.reference(edition['composition'],'')['projection_sha256']
    assert ref['read_before_decision'] is False
    reads = []
    for field in ('body', 'html'):
        ref = projected[field + '_source']
        full = activity.read_inventory_source(Path(ref['source']), ref['bytes'], ref['sha256'], snapshot=tmp_path)
        assert full == original[field]
        reads.append({'source':ref['source'], 'quote':full})
    daily.verify_edition_sources([projected], snapshot=tmp_path, reads=reads)
    with pytest.raises(ValueError, match='одна цитата'):
        daily.verify_edition_sources([projected], snapshot=tmp_path, reads=reads[:1])
    with pytest.raises(ValueError, match='не совпадает'):
        daily.verify_edition_sources([projected], snapshot=tmp_path, reads=[
            {**reads[0], 'quote':'False quotation'}, reads[1]])
    activity.snapshot_address(tmp_path, Path(ref['source']), ref['bytes'], ref['sha256']).write_bytes(b'changed')
    with pytest.raises(activity.SourceUnavailable, match='снимок'):
        daily.verify_edition_sources([projected], snapshot=tmp_path, reads=reads)


def test_goal_journal_reads_recent_suffix_with_exact_byte_addresses(runtime, monkeypatch):
    root=product_goal.root(); root.mkdir()
    path=root/product_goal.JOURNAL
    boundary=json.dumps({'at':(NOW-timedelta(days=2)).isoformat(),'goal':'01'})+'\n'
    recent=[json.dumps({'at':(NOW-timedelta(hours=i)).isoformat(),'goal':'01','event':'wait',
                        'src':'Связь по контексту'})+'\n' for i in [3,2,1]]
    raw=('Old archive without a needed decision\n'*50000+boundary+''.join(recent)).encode()
    path.write_bytes(raw)
    opened=Path.open; reads=[]
    class Observed:
        def __init__(self, handle): self.handle=handle
        def __enter__(self): return self
        def __exit__(self,*args): self.handle.close()
        def seek(self,*args): return self.handle.seek(*args)
        def read(self,size=-1):
            reads.append(size);return self.handle.read(size)
    def observe(file,*args,**kwargs):
        handle=opened(file,*args,**kwargs)
        return Observed(handle) if file==path else handle
    monkeypatch.setattr(Path,'open',observe)
    rows=list(activity.goal_journal(NOW-timedelta(days=1)))
    assert len(rows)==3 and sum(reads)<70000
    for record,ref in rows:
        assert activity.read_source(Path(ref['source'])).decode().strip()==json.dumps(record)
        assert activity.source(Path(ref['source']))==ref
    monkeypatch.setattr(Path,'open',opened)
    path.write_bytes(raw[:-2]+b'!\n')
    with pytest.raises(ValueError):
        list(activity.goal_journal(NOW-timedelta(days=1)))


def deployment(directory):
    head = 'a' * 40
    backup = directory / 'product-owner' / ('worker-backup-' + head[:7])
    backup.mkdir(parents=True)
    package_dir = backup.parent / ('deployment-' + head[:7])
    package_dir.mkdir()
    bundle = package_dir / 'source.bundle'
    bundle.write_bytes(b'An opaque installation bundle')
    package = {'head': head, 'bundle': bundle.name,
               'bundle_sha256': hashlib.sha256(bundle.read_bytes()).hexdigest(),
               'independent_approval': {'head': head, 'decision': 'approved'}}
    manifest = package_dir / 'package.json'
    manifest.write_text(json.dumps(package))
    return backup, manifest, bundle


def test_installation_provenance_precedes_descent_and_names_alone_do_not_exclude(runtime, monkeypatch):
    directory = task(runtime, 1, NOW-timedelta(days=10))
    backup, manifest, bundle = deployment(directory)
    report = backup / 'checked.json'
    report.write_text('{}')
    iterdir = Path.iterdir
    def denied(path):
        if path == backup:
            raise PermissionError('unreadable directory')
        return iterdir(path)
    monkeypatch.setattr(Path, 'iterdir', denied)
    activity.collect(NOW, 'UTC')  # exact approved package and bundle establish role
    saved = manifest.read_bytes()
    manifest.rename(manifest.with_suffix('.saved'))
    with pytest.raises(PermissionError):
        activity.collect(NOW, 'UTC')  # identical backup name, unknown provenance
    monkeypatch.setattr(Path, 'iterdir', iterdir)
    inventory = activity.collect(NOW, 'UTC')
    records = inventory['candidates'][0]['product_records']
    assert report in {Path(group['directory']) / name for group in records for name in group['files']}
    manifest.write_bytes(saved)
    bundle.write_bytes(b'Changed bundle')
    with pytest.raises(ValueError, match='Изменён установочный пакет'):
        activity.collect(NOW, 'UTC')


@pytest.mark.parametrize('kind', ['working', 'unknown', 'direct_goal', 'receipt'])
def test_working_unknown_and_direct_sources_still_refuse(runtime, monkeypatch, kind):
    directory = task(runtime, 1)
    backup, _, _ = deployment(directory)
    if kind in {'working', 'unknown'}:
        denied_dir = directory/'product-owner'/('checked' if kind == 'working' else 'worker-backup-bbbbbbb')
        denied_dir.mkdir()
        iterdir = Path.iterdir
        def denied(path):
            if path == denied_dir: raise PermissionError('working source inaccessible')
            return iterdir(path)
        monkeypatch.setattr(Path, 'iterdir', denied)
        with pytest.raises(PermissionError): activity.collect(NOW, 'UTC')
        return
    proof = backup/'checked.json'
    proof.write_text('{}')
    if kind == 'direct_goal':
        goals = product_goal.root(); goals.mkdir()
        (goals/'01.json').write_text(json.dumps({'id':'01', 'thread':'alpha', 'main_task':1,
                                                'check': {'src': str(proof)}}))
        is_file = Path.is_file
        def denied_file(path):
            if path == proof: raise PermissionError('primary source inaccessible')
            return is_file(path)
        monkeypatch.setattr(Path, 'is_file', denied_file)
    else:
        state = {'task_news': {'tasks': {'1': {'last_outcome': {'outcome': {
            'checked_at': NOW.isoformat(), 'source': str(proof), 'sha256':activity.source(proof)['sha256']}}}}}}
        (thread_tick.STATE_DIR/'alpha.json').write_text(json.dumps(state))
        opened = Path.open
        def denied_open(path, *args, **kwargs):
            if path == proof: raise PermissionError('primary source inaccessible')
            return opened(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'open', denied_open)
    with pytest.raises(startup_context.InputLimitError): activity.collect(NOW, 'UTC')


def test_verified_positions_preserve_unordered_events_overlap_and_source_replacement(runtime, monkeypatch):
    import task_engine
    directory = task(runtime, 1)
    (directory/'.runner').mkdir()
    path = directory/'.runner/terminal-runs.jsonl'
    def event(key, stamp): return {'event_id':key, 'recorded_at':stamp.isoformat()}
    old = [event('old-'+str(i), NOW-timedelta(days=100)) for i in range(960)]
    recent = [event('left', NOW-timedelta(days=1)), event('inside', NOW-timedelta(hours=2)),
              event('right', NOW), event('future', NOW+timedelta(seconds=1)),
              {'event_id':'late', 'started_at':(NOW-timedelta(days=30)).isoformat(),
               'finished_at':NOW.isoformat()}]
    path.write_text(''.join(json.dumps(row)+'\n' for row in old+recent))
    calls = []
    def public(*args, **kwargs):
        calls.append(args[1]); return task_engine.facts(*args, **kwargs)
    monkeypatch.setattr(task_news, 'engine_facts', public)
    def ids(moment):
        calls.clear()
        inventory = activity.collect(moment, 'UTC')
        return {e['id'] for e in inventory['candidates'][0]['events']}, len(calls)
    assert ids(NOW) == ({'inside','right','late'}, 31)
    assert ids(NOW) == ({'inside','right','late'}, 1)
    # The same late finish is relevant despite an old start and unordered records.
    assert ids(NOW+timedelta(seconds=1)) == ({'inside','right','future','late'}, 1)
    assert ids(NOW+timedelta(days=1)) == ({'future'}, 1)  # adjacent open-left boundary
    assert ids(NOW-timedelta(hours=1)) == ({'left','inside'}, 31)  # earlier window rebuilds
    path.write_text(json.dumps(event('replacement', NOW))+'\n')
    assert ids(NOW) == ({'replacement'}, 1)  # public owner reconciles changed source


def test_refusal_never_commits_partial_positions_and_retry_rechecks(runtime, monkeypatch):
    import task_engine
    directory = task(runtime, 1)
    (directory/'.runner').mkdir()
    path = directory/'.runner/terminal-runs.jsonl'
    monkeypatch.setattr(task_news, 'engine_facts', task_engine.facts)
    path.write_text(json.dumps({'event_id':'first', 'recorded_at':NOW.isoformat()})+'\n')
    activity.collect(NOW, 'UTC')
    checkpoint = thread_tick.STATE_DIR.parent/'daily-activity.json'
    original = checkpoint.read_bytes()
    # A genuine >32-page daily suffix must refuse, preserving the verified state.
    raw = ''.join(json.dumps({'event_id':str(i), 'recorded_at':NOW.isoformat()})+'\n' for i in range(1025))
    path.write_text(raw)
    with pytest.raises(startup_context.InputLimitError): activity.collect(NOW, 'UTC')
    assert checkpoint.read_bytes() == original
    path.write_text('{broken}\n')
    with pytest.raises(ValueError): activity.collect(NOW, 'UTC')
    assert checkpoint.read_bytes() == original
    path.write_text(json.dumps({'event_id':'retry', 'recorded_at':NOW.isoformat()})+'\n')
    assert activity.collect(NOW, 'UTC')['candidates'][0]['events'][0]['id'] == 'retry'
    damaged = json.loads(checkpoint.read_text()); damaged['payload']['positions'] = {}
    checkpoint.write_text(json.dumps(damaged))
    with pytest.raises(ValueError, match='Повреждена позиция'): activity.collect(NOW, 'UTC')


def test_insufficient_work_is_a_named_gap_not_a_refused_edition(runtime):
    """Until 22.12.2026 one unreconciled task refused the whole standup."""
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory, 'insufficient')
    with pytest.raises(ValueError, match='строку пробела'):
        activity.validate(copy.deepcopy(value), inventory)
    value['gap'] = 'Не подтверждена доставка письма по одной работе.'
    activity.validate(value, inventory)
    assert value['insufficient'] == ['1']
    value['activity_assessments'][0]['results'] = [{'id': 'x'}]
    with pytest.raises(ValueError, match='Результат разрешён'):
        activity.validate(value, inventory)
    clean = document(inventory)
    clean['gap'] = 'Лишняя строка.'
    with pytest.raises(ValueError, match='без неподтверждённой'):
        activity.validate(clean, inventory)


def test_carried_task_returns_with_its_own_window(runtime):
    earlier = NOW - timedelta(hours=30)
    task(runtime, 1, stamp=earlier + timedelta(hours=1))
    assert activity.collect(NOW, 'UTC')['candidates'] == []
    since = earlier.isoformat()
    inventory = activity.collect(NOW, 'UTC', carried={'1': since, '404': since})
    [candidate] = inventory['candidates']
    assert candidate['window_start'] == since
    value = document(inventory)
    at = (earlier + timedelta(hours=1)).isoformat()
    value['activity_assessments'][0]['results'][0]['at'] = at
    activity.validate(value, inventory)
    plain = copy.deepcopy(inventory)
    plain['candidates'][0].pop('window_start')
    with pytest.raises(ValueError, match='вне общего окна'):
        activity.validate(value, plain)


def test_carried_task_with_a_silent_source_is_a_gap_again(runtime):
    """Round 2, 22.12.2026: carried work had no honest way to stay unreconciled."""
    earlier = NOW - timedelta(hours=30)
    task(runtime, 1, stamp=earlier + timedelta(hours=1))
    task(runtime, 2)
    inventory = activity.collect(NOW, 'UTC', carried={'1': earlier.isoformat()})
    [carried] = [key for key, unit in activity.assessment_units(inventory).items()
                 if unit.get('window_start')]
    value = document(inventory)
    row = next(row for row in value['activity_assessments'] if row['id'] == carried)
    row['disposition'] = 'insufficient'
    row.pop('results')
    value['rows'] = [line for line in value['rows'] if line['result_ids'] != [carried + '/1']]
    value['gap'] = 'Отчёт работы по доставке письма снова не дочитан; она перенесена повторно.'
    value['carried'] = {'99': earlier.isoformat()}  # the model cannot set it
    activity.validate(value, inventory)
    assert value['insufficient'] == ['1']
    assert value['carried'] == {'1': earlier.isoformat()}
    assert value['rows']  # the other work of the day is still reported


def test_undated_result_is_reported_without_a_window_check(runtime):
    task(runtime, 1)
    inventory = activity.collect(NOW, 'UTC')
    value = document(inventory)
    result = value['activity_assessments'][0]['results'][0]
    result.pop('at')
    with pytest.raises(ValueError, match='подтверждённое время'):
        activity.validate(copy.deepcopy(value), inventory)
    result['undated'] = 'В отчёте нет времени отправки, и Gmail его не хранит.'
    activity.validate(copy.deepcopy(value), inventory)
    result['at'] = (NOW - timedelta(days=5)).isoformat()
    with pytest.raises(ValueError, match='причину вместо at'):
        activity.validate(value, inventory)


def test_origin_is_read_from_the_task_header_only(tmp_path):
    task_md = tmp_path / 'task.md'
    task_md.write_text('---\nid: 7\norigin: "owner_request"\norigin_ref: "telegram:503:88"\n---\n# T\norigin: product_proposal\n')
    assert activity.recorded_origin(task_md) == {'kind': 'owner_request', 'ref': 'telegram:503:88'}
    task_md.write_text('---\nid: 7\n---\n# T\norigin: "owner_request"\n')
    assert activity.recorded_origin(task_md) is None
    assert activity.recorded_origin(tmp_path / 'absent.md') is None


def test_snapshot_source_limit_is_inclusive(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    proof = tmp_path / "report.md"
    limit = activity.MAX_SOURCE_BYTES
    proof.write_bytes(b"a" * limit)
    ref = activity.source(proof, snapshot=snapshot)
    assert "parts" not in ref
    assert len(activity.read_inventory_source(proof, ref["bytes"], ref["sha256"], snapshot=snapshot)) == limit
    with proof.open("ab") as stream:
        stream.write(b"b")
    with pytest.raises(startup_context.InputLimitError, match="2000000"):
        activity.read_source(proof)
    ref = activity.source(proof, snapshot=snapshot)
    assert ref["bytes"] == limit + 1 and len(ref["parts"]) > 2
    assert all(0 < part["bytes"] <= limit for part in ref["parts"])


def test_large_goal_proof_reads_one_snapshot_and_checks_complete_citations(runtime, monkeypatch, capsys):
    directory = task(runtime, 1)
    proof = directory / "coordination.md"
    prefix = b"a" * (activity.SOURCE_PART_BYTES - 1)
    raw = prefix + "абв ".encode() + b"m" * activity.MAX_SOURCE_BYTES + b" tail"
    proof.write_bytes(raw)
    goal_root = product_goal.root()
    goal_root.mkdir()
    goal = {"id": "01", "thread": "alpha", "main_task": 1, "waiting": {"src": str(proof)}}
    (goal_root / "01.json").write_text(json.dumps(goal))
    entry = {"at": NOW.isoformat(), "goal": "01", "task": 1, "src": str(proof)}
    (goal_root / product_goal.JOURNAL).write_text((json.dumps(entry) + "\n") * 2)
    snapshot = runtime[0] / "snapshot"
    snapshot.mkdir()
    with mock.patch.object(activity, "freeze_large_source", wraps=activity.freeze_large_source) as freeze:
        inventory = activity.collect(NOW, "UTC", snapshot=snapshot)
        freeze.assert_called_once()
    unit, = [unit for unit in activity.assessment_units(inventory).values() if "primary_source" in unit]
    assert unit["primary_source"] == str(proof) and unit["task_id"] == "1"
    key, = [key for key, ref in activity.source_references(inventory).items() if ref["source"] == str(proof)]
    ref = activity.source_references(inventory)[key]
    assert ref["sha256"] == hashlib.sha256(raw).hexdigest()
    assert ref["parts"][0]["bytes"] == len(prefix)
    packet = runtime[0] / "packet.json"
    packet.write_text(json.dumps({"daily_activity": inventory}))
    args = ["standup_activity", "--snapshot", str(snapshot), "--packet", str(packet), "--source-id", key]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit):
        activity.main()
    capsys.readouterr()

    # Appending to the original after collection must not alter any composer read.
    with proof.open("ab") as stream:
        stream.write(b"uncollected")
    rebuilt = bytearray()
    for number in range(1, len(ref["parts"]) + 1):
        monkeypatch.setattr(sys, "argv", [*args, "--part", str(number)])
        activity.main()
        answer = json.loads(capsys.readouterr().out)
        assert answer["source"] == str(proof) and answer["part"] == number
        rebuilt.extend(answer["text"].encode())
    assert rebuilt == raw

    citations = [{"source": original["source"],
                  "quote": ("aабв " if original["source"] == str(proof) else
                            activity.read_source(Path(original["source"])).decode().strip())}
                 for original in unit["sources"]]
    part = next(activity.source_parts(ref))
    marker = activity.part_read_marker(snapshot, part)
    marker.unlink()
    with pytest.raises(ValueError, match="Дочитай части"):
        activity.validate_citations(citations, unit, snapshot=snapshot, interval_paths=set())
    marker.touch()
    activity.validate_citations(citations, unit, snapshot=snapshot, interval_paths=set())
    with pytest.raises(startup_context.InputLimitError, match="Не совпадают полные байты"):
        activity.verify_large_citations({**ref, "sha256": "0" * 64}, {"aабв "}, snapshot, require_reads=True)
    false = [*citations, {"source": str(proof), "quote": "uncollected"}]
    with pytest.raises(ValueError, match="Цитата отсутствует"):
        activity.validate_citations(false, unit, snapshot=snapshot, interval_paths=set())
    address = activity.snapshot_address(snapshot, Path(part["source"]), part["bytes"], part["sha256"])
    address.write_bytes(b"b" + prefix[1:])
    with pytest.raises(activity.SourceUnavailable, match="Не совпадают байты"):
        activity.validate_citations(citations, unit, snapshot=snapshot, interval_paths=set())
    address.unlink()
    with pytest.raises(activity.SourceUnavailable, match="Не прочитан снимок"):
        activity.validate_citations(citations, unit, snapshot=snapshot, interval_paths=set())


@pytest.mark.parametrize("appended", [False, True])
def test_large_gmail_id_must_be_whole_across_part_boundaries(runtime, monkeypatch, capsys, appended):
    root, _ = runtime
    snapshot = root / "snapshot"
    snapshot.mkdir()
    directory = task(runtime, 1)
    path = directory / "report.md"
    boundary = activity.SOURCE_PART_BYTES
    original = b"x" * (boundary - 4) + b" receipt-ok " + b"y" * activity.MAX_SOURCE_BYTES
    path.write_bytes(original + (b" late-only" if appended else b""))
    sha = hashlib.sha256(original).hexdigest()
    _, versions = activity.receipt_versions(path, {sha}, snapshot=snapshot)
    ref = versions[sha]
    assert activity.cites_gmail_id_in_parts(ref, snapshot, "receipt-ok")
    assert not activity.cites_gmail_id_in_parts(ref, snapshot, "receipt")
    assert not activity.cites_gmail_id_in_parts(ref, snapshot, "ok")
    assert not activity.cites_gmail_id_in_parts(ref, snapshot, "late-only")

    packet = root / "packet.json"
    catalogue = startup_context.compact_records([{**ref, "id": "0"}])
    packet.write_text(json.dumps({"daily_activity": {"source_catalog": catalogue}}))
    argv = ["standup_activity", "--snapshot", str(snapshot), "--packet", str(packet),
            "--gmail-receipt", str(directory), ref["source"], str(ref["bytes"]), ref["sha256"], "receipt-ok"]
    monkeypatch.setattr(sys, "argv", argv)
    with mock.patch.object(activity, "gmail_receipt", return_value={"receipt": "checked"}) as receipt:
        activity.main()
        receipt.assert_called_once_with("receipt-ok")
    assert json.loads(capsys.readouterr().out) == {"receipt": "checked"}
