"""Exercise the real review shell runner with inert external commands."""
import json
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/usr/bin/env bash\nset -eu\n' + body)
    path.chmod(0o755)


@pytest.mark.parametrize('dirty,refresh_rc,agent_rc,finish_rc,expected', [
    (True, 0, 0, 0, ['git', 'recover']),
    (False, 2, 0, 0, ['git', 'refresh']),
    (False, 0, 7, 0, ['git', 'refresh', 'prepare', 'agent', 'status']),
    (False, 0, 0, 1, ['git', 'refresh', 'prepare', 'agent', 'recheck', 'status', 'finish', 'git']),
    (False, 0, 0, 0, ['git', 'refresh', 'prepare', 'agent', 'recheck', 'status', 'finish', 'commit', 'git']),
])
def test_runner_stops_before_deployment_on_failure(tmp_path, dirty, refresh_rc, agent_rc, finish_rc, expected):
    _run_runner(tmp_path, dirty, refresh_rc, agent_rc, finish_rc, 0, expected)


@pytest.mark.parametrize('recheck_rc,expected', [
    # 2026-10-07: problems found after every question was answered left the
    # week unpublished; now they are follow-up questions for one more pass.
    (3, ['git', 'refresh', 'prepare', 'agent', 'recheck', 'agent', 'status', 'finish', 'commit', 'git']),
    (1, ['git', 'refresh', 'prepare', 'agent', 'recheck', 'status', 'finish', 'commit', 'git']),
])
def test_follow_up_questions_get_one_more_agent_pass(tmp_path, recheck_rc, expected):
    _run_runner(tmp_path, False, 0, 0, 0, recheck_rc, expected)


def test_leftovers_of_a_blocked_review_do_not_stop_the_next_one(tmp_path):
    # 2026-12-02, 12-09 and 12-16 all quit at once over what 11-26 left behind.
    _run_runner(tmp_path, True, 0, 0, 0, 0,
                ['git', 'recover', 'refresh', 'prepare', 'agent', 'recheck', 'status', 'finish', 'commit', 'git'],
                recover_rc=0)


def _repo(tmp_path):
    def git(*args):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args],
                              cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    git('init', '-q')
    git('config', 'user.name', 't')
    git('config', 'user.email', 't@example.com')
    (tmp_path / 'data/events').mkdir(parents=True)
    for name in ('data/events/active.json', 'data/sources.json', 'data/venues.json', 'app.txt'):
        (tmp_path / name).write_text('[]')
    git('add', '.')
    git('commit', '-qm', 'start')
    return git


def _recover(tmp_path):
    return subprocess.run(['bash', str(ROOT / 'automation/commit_pipeline.sh'), '--recover'],
                          env={**os.environ, 'BLD_REPO_DIR': str(tmp_path)}, capture_output=True, text=True)


def test_recover_commits_pipeline_files_locally(tmp_path):
    git = _repo(tmp_path)
    (tmp_path / 'data/events/active.json').write_text('[1]')
    (tmp_path / 'data/events/rejected.json').write_text('[]')
    result = _recover(tmp_path)      # no remote exists, so a push would fail
    assert result.returncode == 0, result.stdout + result.stderr
    assert git('status', '--porcelain') == ''


@pytest.mark.parametrize('name', ['data/sources.json', 'app.txt', 'notes.md'])
def test_recover_leaves_a_persons_work_alone(tmp_path, name):
    git = _repo(tmp_path)
    (tmp_path / 'data/events/active.json').write_text('[1]')
    (tmp_path / name).write_text('mine')
    before = git('status', '--porcelain')
    result = _recover(tmp_path)
    assert result.returncode == 3 and name in result.stdout
    assert git('status', '--porcelain') == before


def _run_runner(tmp_path, dirty, refresh_rc, agent_rc, finish_rc, recheck_rc, expected, recover_rc=3):
    trace = tmp_path / 'calls'
    _executable(tmp_path / 'bin/git', 'echo git >> "$TRACE"\nif [[ "$DIRTY" == 1 ]]; then echo " M user-file"; fi\n')
    _executable(tmp_path / 'automation/refresh.sh', 'echo refresh >> "$TRACE"\nexit "$REFRESH_RC"\n')
    _executable(tmp_path / 'automation/commit_pipeline.sh', '''
if [[ "$1" == --recover ]]; then echo recover >> "$TRACE"; exit "$RECOVER_RC"; fi
echo commit >> "$TRACE"
''')
    _executable(tmp_path / '.venv/bin/python', '''
if [[ "$1" == -c ]]; then exit 1; fi
echo "$2" >> "$TRACE"
if [[ "$2" == finish ]]; then exit "$FINISH_RC"; fi
if [[ "$2" == recheck ]]; then exit "$RECHECK_RC"; fi
''')
    _executable(tmp_path / 'bin/claude', 'echo agent >> "$TRACE"\nexit "$AGENT_RC"\n')
    (tmp_path / 'automation/agent_prompt.md').write_text('Test review')
    env = {**os.environ, 'BLD_REPO_DIR': str(tmp_path), 'TRACE': str(trace),
           'PATH': f'{tmp_path / "bin"}:{os.environ["PATH"]}', 'DIRTY': str(int(dirty)),
           'REFRESH_RC': str(refresh_rc), 'AGENT_RC': str(agent_rc), 'FINISH_RC': str(finish_rc),
           'RECHECK_RC': str(recheck_rc), 'RECOVER_RC': str(recover_rc),
           'BLD_SKIP_REFRESH': '0'}
    result = subprocess.run(['bash', str(ROOT / 'automation/claude_review.sh')],
                            env=env, capture_output=True, text=True, timeout=20)
    assert trace.read_text().splitlines() == expected, result.stderr
    assert (result.returncode == 0) == ('commit' in expected)
    log = [json.loads(line) for line in (tmp_path / 'automation/logs/review-latest.jsonl').read_text().splitlines()]
    assert log[-1]['kind'] == 'exit'
    assert int(log[-1]['text']) == result.returncode


@pytest.mark.parametrize('failed,suspect', [(False, False), (True, False), (False, True)])
def test_review_pipeline_never_publishes(monkeypatch, tmp_path, failed, suspect):
    import run_pipeline as pipeline

    published = tmp_path / 'published.json'
    published.write_text('[{"id":"last-good"}]')
    monkeypatch.setattr(pipeline, 'PUBLIC_EVENTS_JSON', published)
    monkeypatch.setattr(pipeline.sys, 'argv', ['run_pipeline.py', '--no-publish'])
    monkeypatch.setattr(pipeline, 'run_scrapers', lambda **kw: [
        {'source_id': 'test', 'ok': not failed, 'stderr_tail': 'failure' if failed else ''}])
    monkeypatch.setattr(pipeline, 'load_scrape_health', lambda: {
        'test': {'status': 'structure_missing' if suspect else 'ok'}})
    ingests = []
    monkeypatch.setattr(pipeline, 'ingest_scraped', lambda **kw: ingests.append(kw) or {})
    monkeypatch.setattr(pipeline, 'archive_past_events', lambda: [])
    monkeypatch.setattr(pipeline, 'publish_guarded', lambda **kw: pytest.fail('review must not publish'))
    assert pipeline.main() == int(failed or suspect)
    assert ingests == [{'quarantine_new': True}]
    assert published.read_text() == '[{"id":"last-good"}]'


def test_refresh_review_mode_never_commits_or_checks_published_links(tmp_path):
    trace = tmp_path / 'calls'
    _executable(tmp_path / 'bin/git', 'echo "git $*" >> "$TRACE"\n')
    _executable(tmp_path / '.venv/bin/pip', 'exit 0\n')
    _executable(tmp_path / '.venv/bin/python', 'echo "python $*" >> "$TRACE"\n')
    _executable(tmp_path / 'automation/commit_pipeline.sh', 'echo commit >> "$TRACE"\n')
    env = {**os.environ, 'BLD_REPO_DIR': str(tmp_path), 'TRACE': str(trace),
           'PATH': f'{tmp_path / "bin"}:{os.environ["PATH"]}'}
    result = subprocess.run(['bash', str(ROOT / 'automation/refresh.sh'), '--review'],
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert trace.read_text().splitlines() == [
        'git status --porcelain', 'git ls-remote --quiet --exit-code origin HEAD',
        'git pull --rebase --quiet', 'python scripts/run_pipeline.py --no-publish']


@pytest.mark.parametrize('down_for,limit,pulled', [(2, '1800', True), (99, '60', False)])
def test_refresh_waits_for_the_network_instead_of_failing_at_once(tmp_path, down_for, limit, pulled):
    # 2026-11-18: the laptop woke at noon, the timer fired before Wi-Fi was up,
    # git could not resolve github.com, and the week went unpublished.
    trace = tmp_path / 'calls'
    _executable(tmp_path / 'bin/git', '''
if [[ "$1" == ls-remote ]]; then
  n=$(grep -c ls-remote "$TRACE" || true)
  echo ls-remote >> "$TRACE"
  [[ "$n" -ge "$DOWN_FOR" ]]
  exit
fi
[[ "$1" == pull ]] && echo pull >> "$TRACE"
exit 0
''')
    _executable(tmp_path / 'bin/sleep', 'exit 0\n')
    _executable(tmp_path / '.venv/bin/pip', 'exit 0\n')
    _executable(tmp_path / '.venv/bin/python', 'exit 0\n')
    env = {**os.environ, 'BLD_REPO_DIR': str(tmp_path), 'TRACE': str(trace), 'DOWN_FOR': str(down_for),
           'BLD_NETWORK_WAIT_SECS': limit, 'PATH': f'{tmp_path / "bin"}:{os.environ["PATH"]}'}
    result = subprocess.run(['bash', str(ROOT / 'automation/refresh.sh'), '--review'],
                            env=env, capture_output=True, text=True, timeout=20)
    assert ('pull' in trace.read_text().splitlines()) is pulled
    assert (result.returncode == 0) is pulled, result.stdout + result.stderr
