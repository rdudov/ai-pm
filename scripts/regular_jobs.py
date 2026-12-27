"""Bounded daily reading of configured systemd jobs; no incident state owner.

Private installation regular_jobs entries provide id, title, unit and journal_argv.
The argv must read JSON journal history including the last successful run. No
commands or host addresses are invented here. An entry may name
`findings_exit_status`: exit codes with which the job finished its whole run
and reported what it found (a check that exits 1 when it has remarks). systemd
records such a run as failed; here it counts as a completed run. Delivery history supplies the
cutoff for recovered incidents; ongoing incidents remain visible every day.
An optional preservation_report entry binds a producer's atomic report to the
latest native service attempt. The journal still supplies earlier episodes.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

import product_memory
import startup_context

MAX_BYTES = 4_000_000
MAX_SOURCES = 16
SOURCE_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired)
READ_ERRORS = (*SOURCE_ERRORS, AttributeError, OverflowError)


def terminal_events(rows: list[dict], config: dict, moment: datetime) -> list:
    unit = config['unit']
    findings = {f"{unit}: Main process exited, code=exited, status={code}/"
                for code in config.get('findings_exit_status', [])}
    reported = False
    events = []
    for row in sorted(rows, key=lambda row: int(row['__REALTIME_TIMESTAMP'])):
        at = datetime.fromtimestamp(int(row['__REALTIME_TIMESTAMP']) / 1_000_000, timezone.utc)
        if at > moment:
            continue
        message = row.get('MESSAGE', '')
        # Native unit terminal records, not a classifier of exception prose.
        if any(message.startswith(prefix) for prefix in findings):
            reported = True
            continue
        if reported and message == f"{unit}: Failed with result 'exit-code'.":
            message = f'{unit}: Deactivated successfully.'
        reported = False
        if message.startswith(f"{unit}: Failed with result ") or message.startswith(f'Failed to start {unit} '):
            events.append((at, False))
        elif message == f'{unit}: Deactivated successfully.' or message.startswith(f'Finished {unit} '):
            events.append((at, True))
    return events


def summarize_events(events: list, config: dict, moment: datetime) -> dict:
    failure_since = last_failure = last_success = None
    episodes = []
    for at, succeeded in sorted(events, key=lambda event: event[0]):
        if succeeded:
            if failure_since is not None:
                episodes.append({'since': failure_since.isoformat(), 'until': at.isoformat(),
                                 'last_failure': last_failure.isoformat()})
                failure_since = last_failure = None
            last_success = at
        else:
            if failure_since is None:
                failure_since = at
            last_failure = at
    if failure_since is not None:
        episodes.append({'since': failure_since.isoformat(), 'until': None,
                         'last_failure': last_failure.isoformat()})
    return {'id': config['id'], 'title': config['title'], 'source': config['source'],
            'state': 'failed' if failure_since else ('ok' if last_success else 'unknown'),
            'last_success': last_success.isoformat() if last_success else None,
            'episodes': episodes, 'observed_at': moment.isoformat()}


def summarize(rows: list[dict], config: dict, moment: datetime) -> dict:
    return summarize_events(terminal_events(rows, config, moment), config, moment)


def read_command(argv: list[str], limit: int = MAX_BYTES) -> bytes:
    with tempfile.TemporaryFile() as output:
        run = subprocess.run(argv, stdout=output, stderr=subprocess.DEVNULL, timeout=30, check=False)
        if run.returncode or output.tell() > limit:
            raise ValueError('source unavailable or oversized')
        output.seek(0)
        return output.read()


def native_time(value: str) -> datetime | None:
    if not value:
        return None
    if not value.startswith('@'):
        raise ValueError('native timestamp must be Unix time')
    return datetime.fromtimestamp(int(value[1:]), timezone.utc)


def report_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timedelta(0):
        raise ValueError('report timestamp must be UTC')
    return parsed


def string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def read_preservation_report(config: dict, settings: dict, moment: datetime) -> dict:
    report = json.loads(read_command(settings['file_argv']))
    hosts = settings['hosts']
    if (not isinstance(report, dict) or type(report.get('schema_version')) is not int or report['schema_version'] != 1
            or report['unit'] != config['unit'] or report['hosts'] != hosts
            or not isinstance(report['boot_id'], str) or not report['boot_id']
            or not string_list(report['errors'])):
        raise ValueError('preservation report identity or schema mismatch')
    started = report_time(report['started_at'])
    if not moment - timedelta(days=settings['max_age_days']) <= started <= moment:
        raise ValueError('preservation report is stale or in the future')
    if type(report['started_monotonic_us']) is not int or report['started_monotonic_us'] <= 0:
        raise ValueError('invalid report start')
    servers = report['servers']
    if not isinstance(servers, list):
        raise ValueError('preservation servers must be an array')
    result_hosts = []
    failures, findings = [], []
    finding_count = repository_count = 0
    failed = bool(report['errors'])
    for server in servers:
        if not isinstance(server, dict) or not string_list(server.get('errors')):
            raise ValueError('invalid preservation server')
        result_hosts.append(server['host'])
        rows = server['repositories']
        error = server.get('error')
        if (not isinstance(rows, list) or (not rows and not error)
                or (error is not None and (not isinstance(error, str) or not error))):
            raise ValueError('missing preservation repository results')
        if error:
            failed = True
            failures.append(error)
        failed |= bool(server['errors'])
        paths = set()
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get('path'), str)
                    or not row['path'].startswith('/') or row['path'] in paths
                    or not string_list(row.get('findings')) or not string_list(row.get('errors'))):
                raise ValueError('invalid preservation repository result')
            paths.add(row['path'])
            repository_count += 1
            finding_count += len(row['findings'])
            failed |= bool(row['errors'])
            if row['errors']:
                failures.extend(row['findings'][:1] or row['errors'][:1])
            findings.extend(row['findings'])
    if result_hosts != hosts[:len(result_hosts)]:
        raise ValueError('unexpected or duplicate preservation server')
    state = report['state']
    if state == 'running':
        if any(key in report for key in ('finished_at', 'finished_monotonic_us', 'exit_status')):
            raise ValueError('running preservation report has terminal fields')
    elif state in ('complete', 'failed'):
        finished = report_time(report['finished_at'])
        status = report['exit_status']
        if (not started <= finished <= moment or type(report['finished_monotonic_us']) is not int
                or report['finished_monotonic_us'] < report['started_monotonic_us']
                or type(status) is not int
                or (state == 'complete' and (failed or result_hosts != hosts or status != 0))
                or (state == 'failed' and (not failed or status != 2))):
            raise ValueError('unfinished or inconsistent preservation result')
    else:
        raise ValueError('unknown preservation report state')
    report['summary'] = {
        'started_at': report['started_at'], 'finished_at': report.get('finished_at'),
        'repositories': repository_count, 'findings': finding_count, 'state': state,
        'reasons': [' '.join(reason.split())[:180]
                    for reason in list(dict.fromkeys(report['errors'] + failures + findings))[:4]],
    }
    return report


def preservation_state(events: list, config: dict, settings: dict, moment: datetime) -> dict:
    # Read the file first. The later native sample disqualifies a report from
    # a previous invocation even if the new unit never wrote a byte.
    report = None
    try:
        report = read_preservation_report(config, settings, moment)
    except READ_ERRORS:
        pass
    try:
        native = dict(line.split('=', 1) for line in
                      read_command(settings['unit_argv'], 8192).decode().splitlines() if line)
        if native['Id'] != config['unit'] or not native['BootID']:
            raise ValueError('native unit identity mismatch')
        active = native['ActiveState']
        result = native['Result']
        code = int(native['ExecMainCode'])
        status = int(native['ExecMainStatus'])
        started = native_time(native['ExecMainStartTimestamp'])
        changed = native_time(native['StateChangeTimestamp'])
        start_us = int(native['ExecMainStartTimestampMonotonic'])
        end_us = int(native['ExecMainExitTimestampMonotonic'])
        if (started and started > moment) or (changed and changed > moment):
            raise ValueError('native unit evidence is newer than the edition')
        matches = bool(report and report['boot_id'] == native['BootID'] and start_us > 0
                       and started and started <= report_time(report['started_at'])
                       and start_us <= report['started_monotonic_us'])
        # A terminal file must fit within the main process on this boot. A
        # running file from an earlier process cannot satisfy the lower bound.
        terminal = (matches and report['state'] != 'running' and active in ('failed', 'inactive')
                    and report['finished_monotonic_us'] <= end_us and changed
                    and report_time(report['finished_at']) < changed + timedelta(seconds=1)
                    and code == 1 and status == report['exit_status']
                    and result == ('success' if report['exit_status'] == 0 else 'exit-code'))
    except READ_ERRORS:
        terminal = matches = False
        active = started = changed = None

    note = 'актуальный отчёт проверки недоступен или не подтверждён'
    if changed and (terminal or active == 'failed'):
        # Keep older episodes and any newer journal evidence. Native start and
        # transition times delimit the terminal records for this invocation.
        boundary = changed + timedelta(seconds=1)
        events = [event for event in events if not (started and started <= event[0] < boundary)]
        at = report_time(report['finished_at']) if terminal else changed
        events.append((at, bool(terminal and report['state'] == 'complete')))
        if not terminal:
            note = ('не удалось записать полный отчёт проверки' if result == 'exit-code' and code == 1 and status == 3
                    else f'последний запуск завершился сбоем ({result}, код {status}), полного отчёта нет')
    state = summarize_events(events, config, moment)
    if matches and (terminal or report['state'] == 'running'):
        state['report'] = report['summary']
    elif report is not None:
        state['last_saved_report'] = report['summary']
    if terminal and state['state'] == 'failed' and report['state'] == 'failed':
        note = next(iter(report['summary']['reasons']), 'проверка не была завершена')
    if not terminal and state['state'] == 'ok':
        state['state'] = 'unknown'
    if active in ('activating', 'deactivating', 'active', 'reloading'):
        state['state'] = 'running'
    if state['state'] in ('failed', 'unknown'):
        state['reason'] = note
    return state


def collect(moment: datetime) -> list[dict]:
    sources = product_memory.installation().get('regular_jobs', [])
    if not isinstance(sources, list) or len(sources) > MAX_SOURCES:
        raise ValueError('regular_jobs must be a bounded list')
    result = []
    for config in sources:
        # Configuration errors must be fixed by the installer, never look healthy.
        for key in ('id', 'title', 'unit', 'source'):
            if not isinstance(config.get(key), str) or not config[key]:
                raise ValueError(f'regular_jobs requires {key}')
        argv = config.get('journal_argv')
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
            raise ValueError('regular_jobs requires journal_argv')
        settings = config.get('preservation_report')
        if settings is not None and (
                not isinstance(settings, dict)
                or any(not settings.get(key) or not string_list(settings[key])
                       for key in ('file_argv', 'unit_argv', 'hosts'))
                or len(set(settings['hosts'])) != len(settings['hosts'])
                or type(settings.get('max_age_days')) is not int or not 1 <= settings['max_age_days'] <= 30
                or config.get('findings_exit_status')):
            raise ValueError('invalid preservation_report configuration')
        try:
            events = terminal_events(
                [json.loads(line) for line in read_command(argv).decode().splitlines() if line.strip()],
                config, moment)
        except READ_ERRORS:
            events = []
        result.append(preservation_state(events, config, settings, moment) if settings is not None
                      else summarize_events(events, config, moment))
    startup_context.require_size(startup_context.render(result), 20_000, 'regular jobs')
    return result


def required_news(jobs: list[dict], previous_at: str | None) -> list[str]:
    cutoff = datetime.fromisoformat(previous_at) if previous_at else None
    facts = []
    for job in jobs:
        if job['state'] == 'unknown':
            facts.append(f"{job['title']}: состояние неизвестно, "
                         + job.get('reason', 'журнал недоступен'))
        now = datetime.fromisoformat(job['observed_at'])
        for episode in job['episodes']:
            start = datetime.fromisoformat(episode['since'])
            end = datetime.fromisoformat(episode['until']) if episode['until'] else None
            last = datetime.fromisoformat(episode.get('last_failure', episode['since']))
            if end and cutoff and end <= cutoff:
                continue
            if last - start > timedelta(days=1):
                if end:
                    status = {'failed': 'восстановлено; новый сбой', 'ok': 'теперь работает'}.get(
                        job['state'], 'восстановлено')
                else:
                    status = 'серия продолжается, восстановления пока не видно'
                    if reason := job.get('reason'):
                        status += f' ({reason})'
                dates = f'{start:%d.%m.%Y}–{last:%d.%m.%Y}'
                facts.append(f"{job['title']}: повторные отказы {dates}; {status}")
            elif end is None and (now - start > timedelta(days=1) or job.get('reason')):
                reason = job.get('reason')
                details = f' ({reason})' if reason else ''
                facts.append(f"{job['title']}: запуск {last:%d.%m.%Y} завершился сбоем{details}; "
                             "длительность не установлена")
    # Multiple jobs share a news row, preserving every mandatory fact. If even
    # three bounded rows cannot hold them, composition refuses instead of hiding.
    groups = []
    for fact in facts:
        if groups and len(groups[-1] + '; ' + fact) <= 300:
            groups[-1] += '; ' + fact
        else:
            groups.append(fact)
    return groups
