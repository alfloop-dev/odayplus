from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from agy_session import command_exit_receipt, stream_command

SESSION = Path(__file__).with_name("agy_session.py")
FAKE_CLI = r'''
import json, os, select, subprocess, sys, time
from pathlib import Path
scenario = os.environ['SCENARIO']
conversation = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
def emit(event, **data):
 print(json.dumps({'event': event, **data}), flush=True)
message = json.loads(sys.stdin.readline())
assert message['event'] == 'user'
assert '--input-format' in sys.argv and '--output-format' in sys.argv
assert '--print=' in sys.argv
emit('init', conversation_id=conversation)
if scenario == 'missing':
 sys.exit(0)
if scenario == 'dead_cli_retained_pipes':
 descendant = subprocess.Popen([sys.executable, '-c',
  'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(45)'])
 Path(os.environ['ORCH_RUNNER_STATUS_PATH'] + '.descendant').write_text(str(descendant.pid))
 sys.exit(17)
emit('step_update', step_update={'conversation_id': conversation, 'step_index': 2,
 'step_type': 'tool', 'tool_name': 'run_command', 'state': 'ACTIVE'})
if scenario == 'signal':
 time.sleep(60)
if scenario == 'pending':
 for _ in range(3):
  emit('result', result={'status': 'SUCCESS'})
  if not sys.stdin.readline(): break
 sys.exit(0)
start = time.monotonic()
duration = 6.1 if scenario == 'long' else .05
code = 7 if scenario in ('nonzero', 'native_nonzero') else (1 if scenario == 'duration_minutes_nonzero' else 0)
p = subprocess.Popen([sys.executable, '-c', 'import time,sys; time.sleep(float(sys.argv[1])); sys.exit(int(sys.argv[2]))', str(duration), str(code)])
while p.poll() is None:
 if select.select([sys.stdin], [], [], .01)[0]:
  # EOF before the command completes is the original lifecycle defect.
  p.terminate(); p.wait(); sys.exit(90)
p.wait()
header = Path(os.environ['ANTIGRAVITY_HOME']) / '.gemini/antigravity-cli/brain' / conversation / '.system_generated/steps/2/output.txt'
header.parent.mkdir(parents=True, exist_ok=True)
if scenario in ('native_short', 'native_nonzero'):
 header.write_text('Command exited with code %s.\n\nCommand output:\nSECRET_OUTPUT\n' % code)
elif scenario in ('duration_short', 'duration_minutes_nonzero'):
 prefix = '24s' if scenario == 'duration_short' else '1m19s'
 header.write_text('Duration: %s\nCommand exited with code %s.\n\nCommand output:\nSECRET_OUTPUT\n' % (prefix, code))
elif scenario == 'duration_negative':
 header.write_text('Duration: 24s\nCommand exited with code -9.\n\nCommand output:\nSECRET_OUTPUT\n')
elif scenario == 'duration_malformed':
 header.write_text('Duration: soon\nCommand exited with code 0.\n\nCommand output:\nSECRET_OUTPUT\n')
elif scenario == 'duration_duplicate':
 header.write_text('Duration: 24s\nDuration: 25s\nCommand exited with code 0.\n\nCommand output:\nSECRET_OUTPUT\n')
elif scenario == 'duration_intervening':
 header.write_text('Duration: 24s\nExtra: line\nCommand exited with code 0.\n\nCommand output:\nSECRET_OUTPUT\n')
elif scenario == 'duration_quoted':
 header.write_text('Command output:\nDuration: 24s\nCommand exited with code 0.\nSECRET_OUTPUT\n')
elif scenario == 'duration_cancel':
 header.write_text('Duration: 24s\nCommand was cancelled.\n\nCommand output:\nSECRET_OUTPUT\n')
elif scenario == 'duration_missing_exit':
 header.write_text('Duration: 24s\n\nCommand output:\nSECRET_OUTPUT\n')
elif scenario == 'malformed_header':
 header.write_text('Command exited with code nope.\n\nCommand output:\nSECRET_OUTPUT\n')
elif scenario == 'quoted_header':
 header.write_text('Command output:\nCommand exited with code 0.\nThe command exited with code 0.\nSECRET_OUTPUT\n')
elif scenario != 'unknown':
 header.write_text('\nThe command exited with code %s.\nOutput:\nSECRET_OUTPUT\n' % code)
emit('step_update', step_update={'conversation_id': conversation, 'step_index': 2,
 'step_type': 'tool', 'tool_name': 'run_command', 'state': 'CANCELLED' if scenario in ('cancel', 'duration_cancel') else 'DONE',
 'duration_seconds': time.monotonic()-start,
 'tool_info': {'output': 'Command exited with code 0.\nSECRET_OUTPUT' if scenario in ('quoted_header', 'duration_quoted')
  else 'terminating 1 background task(s) on exit'}})
if scenario == 'stderr_cancel':
 print('terminating 1 background task(s) on exit', file=sys.stderr, flush=True)
emit('result', result={'status': 'SUCCESS'})
assert sys.stdin.read() == ''
'''


def launch(tmp_path: Path, scenario: str) -> tuple[subprocess.Popen, Path]:
    fake = tmp_path / 'fake.py'
    fake.write_text(FAKE_CLI)
    marker = tmp_path / 'runner.json'
    env = {**os.environ, 'SCENARIO': scenario, 'ANTIGRAVITY_HOME': str(tmp_path / 'agy'),
           'ORCH_RUNNER_STATUS_PATH': str(marker)}
    child = subprocess.Popen([sys.executable, str(SESSION), '--', sys.executable, str(fake),
                              '--model', 'unchanged', '--print-timeout', '2h', '--prompt', 'SECRET_PROMPT'],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return child, Path(str(marker) + '.agy.json')


@pytest.mark.parametrize('scenario,expected,status', [
    ('short', 0, 'completed'), ('long', 0, 'completed'),
    ('nonzero', 0, 'completed'),  # The receipt preserves command exit 7; it is never reported as command success.
    ('native_short', 0, 'completed'), ('native_nonzero', 0, 'completed'),
    ('duration_short', 0, 'completed'), ('duration_minutes_nonzero', 0, 'completed'),
    ('duration_negative', 0, 'completed'),
    ('cancel', 75, 'interrupted'), ('stderr_cancel', 75, 'interrupted'),
    ('unknown', 75, 'interrupted'), ('malformed_header', 75, 'interrupted'),
    ('quoted_header', 75, 'interrupted'), ('missing', 75, 'failed'), ('pending', 75, 'interrupted'),
    ('duration_malformed', 75, 'interrupted'), ('duration_duplicate', 75, 'interrupted'),
    ('duration_intervening', 75, 'interrupted'), ('duration_quoted', 75, 'interrupted'),
    ('duration_cancel', 75, 'interrupted'), ('duration_missing_exit', 75, 'interrupted'),
])
def test_stream_waits_for_terminal_command(tmp_path, scenario, expected, status):
    child, marker = launch(tmp_path, scenario)
    stdout, stderr = child.communicate(timeout=20)
    assert child.returncode == expected, (stdout, stderr)
    receipt = json.loads(marker.read_text())
    assert receipt['status'] == status
    assert 'SECRET_PROMPT' not in marker.read_text()
    assert 'SECRET_OUTPUT' not in marker.read_text()
    expected_codes = {
        'short': 0, 'long': 0, 'native_short': 0, 'duration_short': 0,
        'nonzero': 7, 'native_nonzero': 7,
        'duration_minutes_nonzero': 1,
        'duration_negative': -9,
    }
    if scenario in expected_codes:
        assert receipt['tools'][0]['exit_code'] == expected_codes[scenario]
        assert receipt['tools'][0]['state'] == 'DONE'
    if scenario in {
        'unknown', 'malformed_header', 'quoted_header',
        'duration_malformed', 'duration_duplicate', 'duration_intervening',
        'duration_quoted', 'duration_missing_exit',
    }:
        assert receipt['tools'][0]['exit_code'] is None
        assert receipt['reason'] == 'command_exit_unknown'
    if scenario == 'duration_cancel':
        assert receipt['tools'][0]['exit_code'] is None
        assert receipt['reason'] == 'tool_cancelled'
    if scenario == 'long':
        assert receipt['duration_seconds'] >= 6
        assert receipt['tools'][0]['duration_seconds'] >= 6


def test_command_exit_receipt_bounds_and_signed_codes(tmp_path, monkeypatch):
    conversation = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
    monkeypatch.setenv('ANTIGRAVITY_HOME', str(tmp_path))
    steps = tmp_path / '.gemini/antigravity-cli/brain' / conversation / '.system_generated/steps'

    def write_step(index: int, text: str) -> None:
        output = steps / str(index) / 'output.txt'
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding='utf-8')

    write_step(1, '  Command exited with code -9.\n\nCommand output:\n')
    write_step(2, '\nThe command exited with code -15.\nOutput:\n')
    write_step(3, (' ' * 240) + 'Command exited with code 0.\n')
    assert command_exit_receipt(conversation, 1) == -9
    assert command_exit_receipt(conversation, 2) == -15
    assert command_exit_receipt(conversation, 3) is None
    assert command_exit_receipt('not-a-uuid', 1) is None


def test_command_exit_receipt_duration_prefix_rules(tmp_path, monkeypatch):
    conversation = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
    monkeypatch.setenv('ANTIGRAVITY_HOME', str(tmp_path))
    steps = tmp_path / '.gemini/antigravity-cli/brain' / conversation / '.system_generated/steps'

    def write_step(index: int, text: str) -> None:
        output = steps / str(index) / 'output.txt'
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding='utf-8')

    positives = [
        ('Duration: 0s\nCommand exited with code 0.\n\nCommand output:\n', 0),
        ('Duration: 24s\nCommand exited with code 0.\n\nCommand output:\n', 0),
        ('Duration: 1m19s\nCommand exited with code 1.\n\nCommand output:\n', 1),
        ('Duration: 1h2m3s\nCommand exited with code 7.\n\nCommand output:\n', 7),
        ('Duration: 500ms\nCommand exited with code 0.\n', 0),
        ('Duration: 1.25s\nCommand exited with code 0.\n', 0),
        ('Duration: 24s\r\nCommand exited with code -9.\r\n\r\nCommand output:\n', -9),
        ('Duration: 1m19s\nThe command exited with code -15.\nOutput:\n', -15),
    ]
    negatives = [
        'Duration:\nCommand exited with code 0.\n',
        'Duration: \nCommand exited with code 0.\n',
        'Duration: nope\nCommand exited with code 0.\n',
        'Duration: 24\nCommand exited with code 0.\n',
        'Duration: -24s\nCommand exited with code 0.\n',
        'Duration: 24s extra\nCommand exited with code 0.\n',
        'Duration: 1s2m\nCommand exited with code 0.\n',
        'Duration: 1m2m\nCommand exited with code 0.\n',
        'Duration: 24s Command exited with code 0.\n',
        'duration: 24s\nCommand exited with code 0.\n',
        'Duration: 24s\nDuration: 25s\nCommand exited with code 0.\n',
        'Duration: 24s\n\nCommand exited with code 0.\n',
        'Duration: 24s\nStatus: done\nCommand exited with code 0.\n',
        'Command output:\nDuration: 24s\nCommand exited with code 0.\n',
        'Duration: 24s\nCommand output:\nCommand exited with code 0.\n',
        'Duration: 24s\nCommand was cancelled.\n',
        'Duration: 24s\n',
        'Duration: 24s\nCommand exited with code nope.\n',
        (' ' * 240) + 'Duration: 24s\nCommand exited with code 0.\n',
    ]

    for idx, (text, expected_code) in enumerate(positives, start=1):
        write_step(idx, text)
        assert command_exit_receipt(conversation, idx) == expected_code

    for offset, text in enumerate(negatives, start=100):
        write_step(offset, text)
        assert command_exit_receipt(conversation, offset) is None

    assert command_exit_receipt(conversation, 999) is None


def test_signal_cancels_session_and_preserves_receipt(tmp_path):
    child, marker = launch(tmp_path, 'signal')
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if marker.exists() and json.loads(marker.read_text()).get('tools'):
            break
        time.sleep(.02)
    else:
        child.kill()
        pytest.fail('session did not start its command')
    child.send_signal(signal.SIGTERM)
    child.communicate(timeout=15)
    assert child.returncode == 143
    receipt = json.loads(marker.read_text())
    assert receipt['status'] == 'interrupted'
    assert receipt['signal'] == signal.SIGTERM
    assert receipt['tools'][0]['exit_code'] is None


def test_stream_preserves_original_options_without_shell_interpolation():
    command, prompt = stream_command(['agy', '--model', 'model space', '--print-timeout', '2h',
                                      '--prompt', 'literal $(not-a-command)'])
    assert command[:5] == ['agy', '--model', 'model space', '--print-timeout', '2h']
    assert prompt == 'literal $(not-a-command)'
    assert command[-5:] == ['--print=', '--input-format', 'stream-json', '--output-format', 'stream-json']
    with pytest.raises(ValueError):
        stream_command(['agy', '--prompt', 'a', '--input-format', 'text'])


def test_cli_death_with_retained_pipes_is_bounded(tmp_path):
    started = time.monotonic()
    child, marker = launch(tmp_path, 'dead_cli_retained_pipes')
    try:
        stdout, stderr = child.communicate(timeout=15)
    finally:
        if child.poll() is None:
            child.send_signal(signal.SIGTERM)
            child.communicate(timeout=15)
    assert child.returncode == 17, (stdout, stderr)
    receipt = json.loads(marker.read_text())
    assert receipt['cli_exit_code'] == 17
    assert receipt['status'] == 'interrupted'
    assert receipt['reason'] == 'cli_exit_timeout'
    assert receipt['result_status'] is None
    assert time.monotonic() - started < 15
    pid = int((tmp_path / 'runner.json.descendant').read_text())
    stat = Path(f'/proc/{pid}/stat')
    assert not stat.exists() or stat.read_text().split(') ', 1)[1][0] == 'Z'


def test_native_cli_startup_failure_has_real_nonzero_exit(tmp_path):
    marker = tmp_path / 'startup.json'
    result = subprocess.run(
        [sys.executable, str(SESSION), '--', str(tmp_path / 'missing-agy'), '--prompt', 'fixture'],
        env={**os.environ, 'ORCH_RUNNER_STATUS_PATH': str(marker)},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 75
    assert 'FileNotFoundError' in result.stderr
    assert not Path(str(marker) + '.agy.json').exists()
