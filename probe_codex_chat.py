#!/usr/bin/env python3
"""Opt-in native legacy/paginated chat roundtrip against a loopback model stub."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from unittest import TestCase

from codex_safety import display_index_id, recovery_bytes
from export_codex_summary_source import collect_rows

REPO = Path(__file__).resolve().parent
CODEX = shutil.which('codex')
assert CODEX, 'Codex must be installed'
scratch = tempfile.TemporaryDirectory(prefix='codex-chat-native-')
ROOT = Path(scratch.name)
(ROOT / 'work').mkdir()
requests = []
abort_seen = threading.Event()
abort_release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{"data":[]}')

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        requests.append(request)
        users = [item for item in request.get('input', []) if item.get('role') == 'user']
        last_user = ''.join(part.get('text', '') for part in users[-1].get('content', [])) if users else ''
        if last_user == 'PROBE_ABORT':
            abort_seen.set()
            abort_release.wait(timeout=15)
        stripped = any(item.get('type') == 'reasoning' and not item.get('encrypted_content')
                       for item in request.get('input', []))
        if last_user == 'PROBE_FAIL' or stripped:
            data = b'{"error":{"type":"invalid_request_error","message":"Fictional failed-turn control"}}'
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        number = len(requests)
        text = 'ANSWER_' + last_user if last_user.startswith('V3_') else 'LOCAL_REPLY: PROBE_ONE PROBE_TWO PROBE_THREE'
        if last_user.startswith('PLAN_IMAGE'):
            text = '<proposed_plan>\n# IMAGE_PLAN\n</proposed_plan>'
        elif last_user == 'PLAN_TAIL':
            text = 'Introduction\n<proposed_plan>\n# TAIL_PLAN\n</proposed_plan>'
        elif last_user == 'REVIEW_TARGET':
            text = 'REVIEW_RESULT'
        item = {'id': f'msg_local_{number}', 'type': 'message', 'role': 'assistant',
                'status': 'completed', 'phase': 'final_answer',
                'content': [{'type': 'output_text', 'text': text, 'annotations': []}]}
        events = [
            {'type': 'response.created', 'response': {'id': f'resp_{number}', 'status': 'in_progress', 'output': []}},
            {'type': 'response.output_item.added', 'output_index': 0, 'item': dict(item, status='in_progress', content=[])},
            {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'item_id': item['id'], 'delta': text},
            {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
            {'type': 'response.completed', 'response': {'id': f'resp_{number}', 'status': 'completed', 'output': [item],
                'usage': {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120}}},
        ]
        if last_user.startswith('# AGENTS.md instructions for example'):
            reasoning = {'id': f'rs_{number}', 'type': 'reasoning', 'encrypted_content': 'fictional', 'summary': []}
            events.insert(-1, {'type': 'response.output_item.done', 'output_index': 1, 'item': reasoning})
            events[-1]['response']['output'].append(reasoning)
        if request['input'][-1]['type'] == 'compaction_trigger':
            checkpoint = {'type': 'compaction', 'id': f'cmp_{number}', 'encrypted_content': f'opaque_{number}'}
            events[1:4] = [{'type': 'response.output_item.done', 'output_index': 0, 'item': checkpoint}]
            events[-1]['response']['output'] = [checkpoint]
        elif last_user in ('PROBE_TOOL', 'PROBE_TOOL_COLD') and request['input'][-1]['type'] != 'function_call_output':
            call = {'type': 'function_call', 'name': 'exec_command', 'id': f'fc_{number}',
                    'call_id': f'call_{number}', 'arguments': json.dumps({'cmd': 'printf NATIVE_42', 'login': False})}
            events[1:4] = [
                {'type': 'response.output_item.added', 'output_index': 0, 'item': dict(call, arguments='')},
                {'type': 'response.output_item.done', 'output_index': 0, 'item': call},
            ]
            events[-1]['response']['output'] = [call]
        data = ''.join('data: ' + json.dumps(event) + '\n\n' for event in events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass  # The interrupted-turn control deliberately closes its response.


server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()


def setup(label, *, remote=False):
    base = ROOT / label
    base.mkdir()
    home = base / 'home'
    home.mkdir()
    store = base / 'codex'
    store.mkdir()
    (store / 'config.toml').write_text(f'''model = "gpt-6.1-sol"
{'model_reasoning_effort = "low"' if remote else ''}
{'developer_instructions = "V3_DEVELOPER"' if remote else ''}
model_provider = "local-probe"
model_auto_compact_token_limit = 1000000
web_search = "disabled"
[features]
apps = false
plugins = false
[model_providers.local-probe]
name = "Local probe"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
{'capabilities = { remote_compaction = "v2" }' if remote else ''}
[analytics]
enabled = false
''')
    return store


def environment(store):
    return {'PATH': os.environ['PATH'], 'HOME': str(store.parent / 'home'),
            'CODEX_HOME': str(store), 'LANG': 'C.UTF-8', 'RUST_LOG': 'warn',
            'HTTP_PROXY': 'http://127.0.0.1:9', 'HTTPS_PROXY': 'http://127.0.0.1:9',
            'ALL_PROXY': 'http://127.0.0.1:9', 'NO_PROXY': '127.0.0.1,localhost'}


class Client:
    def __init__(self, store):
        env = environment(store)
        self.log = (store.parent / 'stderr').open('a')
        self.proc = subprocess.Popen([CODEX, 'app-server', '--stdio'], env=env,
            cwd=ROOT / 'work', text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log)
        self.queue = queue.Queue()
        self.pending = []
        self.number = 0
        def reader():
            for line in self.proc.stdout:
                self.queue.put(json.loads(line))
        threading.Thread(target=reader, daemon=True).start()
        self.rpc('initialize', {'clientInfo': {'name': 'native_chat_probe', 'version': '1'},
                                'capabilities': {'experimentalApi': True}})
        self.send({'method': 'initialized'})

    def send(self, value):
        self.proc.stdin.write(json.dumps(value) + '\n')
        self.proc.stdin.flush()

    def rpc(self, method, params):
        self.number += 1
        self.send({'id': self.number, 'method': method, 'params': params})
        while True:
            value = self.queue.get(timeout=30)
            if value.get('id') == self.number:
                assert 'error' not in value, value
                return value['result']
            self.pending.append(value)

    def wait(self, method):
        while True:
            for i, value in enumerate(self.pending):
                if value.get('method') == method:
                    return self.pending.pop(i)
            value = self.queue.get(timeout=30)
            self.pending.append(value)

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=15)
        self.log.close()


def profile(source, label, *args, script='chat_codex_session.py'):
    output = ROOT / label
    result = subprocess.run([sys.executable, str(REPO / script), str(source),
                             '--output-root', str(output), '--show-summary', *args],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    manifest = json.loads(next((output / 'manifests').rglob('*.manifest.json')).read_text())
    report = json.loads(Path(manifest['artifacts']['report']).read_text())
    assert not report['warnings']
    return Path(manifest['artifacts']['compacted_copy'])


def chat(view, ids=False):
    result = []
    for turn in view['thread']['turns']:
        for item in turn['items']:
            if item['type'] in ('userMessage', 'agentMessage', 'contextCompaction', 'plan',
                                'enteredReviewMode', 'exitedReviewMode'):
                value = item.get('text', item.get('content', item.get('review')))
                result.append((item['type'], value, item.get('id') if ids else None))
    return result


def read_view(store, sid):
    client = Client(store)
    try:
        client.rpc('thread/resume', {'threadId': sid, 'model': 'gpt-6.1-sol',
            'modelProvider': 'local-probe', 'cwd': str(ROOT / 'work'),
            'approvalPolicy': 'never', 'sandbox': 'read-only', 'excludeTurns': True})
        return client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
    finally:
        client.close()


def reset_display_index(store, sid):
    database = store / 'thread_history_1.sqlite'
    if not database.exists():
        return
    with sqlite3.connect(database) as db:
        db.execute('BEGIN IMMEDIATE')
        tables = ('thread_items', 'thread_realtime_items', 'thread_turns', 'thread_history_projection_state')
        others = {table: db.execute(f'SELECT * FROM {table} WHERE thread_id != ?', (sid,)).fetchall() for table in tables}
        for table in tables:
            db.execute(f'DELETE FROM {table} WHERE thread_id = ?', (sid,))
        for table in tables:
            assert db.execute(f'SELECT * FROM {table} WHERE thread_id != ?', (sid,)).fetchall() == others[table]


def check_resume_input(mode, source, sid):
    """Compare a model switch and tool round trip against the untouched thread."""
    store = setup(mode + '-switch')
    path = store / 'sessions' / source.name
    path.parent.mkdir()
    shutil.copyfile(source, path)
    client = Client(store)
    model = 'gpt-6.3-astra'
    try:
        client.rpc('thread/resume', {'threadId': sid, 'model': model, 'modelProvider': 'local-probe',
            'cwd': str(ROOT / 'work'), 'approvalPolicy': 'never', 'sandbox': 'read-only'})
        for text in ('PROBE_TOOL', '# AGENTS.md instructions for example\n<INSTRUCTIONS>Fictional paste</INSTRUCTIONS>'):
            client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': text}],
                'collaborationMode': {'mode': 'plan', 'settings': {
                    'model': model, 'reasoning_effort': 'medium', 'developer_instructions': None}}})
            assert client.wait('turn/completed')['params']['turn']['status'] == 'completed'
        view = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
    finally:
        client.close()
    for label, candidate in [('original', path), ('span', profile(path, mode + '-span', '--keep-current-span')),
                             ('default', profile(path, mode + '-default'))]:
        target = setup(mode + '-resume-' + label)
        dest = target / 'sessions' / path.name
        dest.parent.mkdir()
        shutil.copyfile(candidate, dest)
        assert chat(read_view(target, sid)) == chat(view), (mode, label, 'display changed')
        before = len(requests)
        subprocess.run([CODEX, '-m', model, '-a', 'never', 'exec', '-s', 'read-only', 'resume', sid,
            '--skip-git-repo-check', '--json', 'PROBE_TOOL'], env=environment(target), cwd=ROOT / 'work',
            capture_output=True, check=True, timeout=30)
        assert len(requests) == before + 2 and 'NATIVE_42' in requests[-1]['input'][-1]['output']
        wire = json.loads(json.dumps(requests[before]['input']).replace(str(target.parent), 'STUB_HOME'))
        for item in wire:
            if item.get('type') == 'message':
                item.pop('id', None)
        if label == 'original':
            baseline = wire
            assert any(item.get('type') == 'function_call_output' for item in baseline)
            assert any(item.get('type') == 'reasoning' for item in baseline)
        expected = baseline if label != 'default' else [item for item in baseline
                   if item['type'] not in ('function_call', 'function_call_output')]
        print(mode, label, candidate.stat().st_size, 'file bytes,', len(json.dumps(wire)), 'input bytes', flush=True)
        assert wire == expected, (mode, label, 'resumed input changed')


def check_recovery(store, sid, neighbor, label):
    manifest = json.loads(next((ROOT / label / 'manifests').rglob('*.manifest.json')).read_text())
    policy = manifest['policy']
    target = Path(manifest['source']['path'])
    work = ((sid, label + '_NEW_WORK'), (neighbor, label + '_OTHER_WORK'))
    client = Client(store)
    try:
        for thread, text in work:
            client.rpc('thread/resume', {'threadId': thread, 'model': 'gpt-6.1-sol', 'modelProvider': 'local-probe',
                'cwd': str(ROOT / 'work'), 'approvalPolicy': 'never', 'sandbox': 'read-only'})
            client.rpc('turn/start', {'threadId': thread, 'input': [{'type': 'text', 'text': text}]})
            assert client.wait('turn/completed')['params']['turn']['status'] == 'completed'
            if thread == sid and label == 'leaf':
                sent = json.dumps(requests[-1]['input'])
                assert 'RETAINED_0' in sent and 'LATER_0' not in sent and 'LATER_1' in sent
    finally:
        client.close()
    expected = [chat(read_view(store, t), ids=True) for t in (sid, neighbor)]
    recovered = recovery_bytes(manifest)
    assert work[0][1].encode() in recovered and work[1][1].encode() not in recovered
    target.write_bytes(recovered)
    if policy['display_index_reset_required_after_swap']:
        reset_display_index(store, policy['display_index_id'])
    for (thread, marker), before in zip(work, expected):
        restored = read_view(store, thread)
        assert chat(restored, ids=True) == before
        if thread == sid and label == 'leaf':
            assert any(item['type'] == 'commandExecution' for turn in restored['thread']['turns'][-4:]
                       for item in turn['items']), 'restored tool missing from display'
        subprocess.run([CODEX, '-a', 'never', 'exec', '-s', 'read-only', 'resume', thread,
                        '--skip-git-repo-check', '--json', 'PROBE_TOOL'], env=environment(store),
                       cwd=ROOT / 'work', capture_output=True, check=True, timeout=30)
        assert marker in json.dumps(requests[-1]['input'])
    print(label, 'PASS: recovery preserves later work in both threads', flush=True)


def check_linked_history(store, sid, neighbor):
    client = Client(store)
    try:
        client.rpc('thread/resume', {'threadId': sid, 'model': 'gpt-6.1-sol', 'modelProvider': 'local-probe',
            'cwd': str(ROOT / 'work'), 'approvalPolicy': 'never', 'sandbox': 'read-only'})
        for index in range(2):
            view = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
            last = view['thread']['turns'][-1]['id']
            client.rpc('thread/revert', {'threadId': sid, 'beforeTurnId': last})
            for text in (f'RETAINED_{index}', 'PROBE_TOOL', f'LATER_{index}'):
                client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': text}]})
                assert client.wait('turn/completed')['params']['turn']['status'] == 'completed'
        view = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
    finally:
        client.close()
    leaf = Path(view['thread']['path'])
    parents = {p: p.read_bytes() for p in (store / 'sessions').rglob(f'*{sid}*.jsonl') if p != leaf}
    assert len(parents) == 2
    refuses = TestCase().assertRaisesRegex
    summary = ROOT / 'linked.md'
    summary.write_text('## Week of Apr 1, 2026\n\nMust not import.')
    for path in [*parents, leaf]:
        with refuses(SystemExit, 'referenced|linked'):
            collect_rows(path)
        result = subprocess.run([sys.executable, str(REPO / 'chat_codex_v3.py'), str(path),
            '--summary-file', str(summary), '--dry-run-only'], env=environment(store), capture_output=True, text=True)
        assert result.returncode and ('referenced' in result.stderr or 'linked' in result.stderr), result.stderr
    for i, path in enumerate(parents):
        outcome = subprocess.run([sys.executable, str(REPO / 'chat_codex_session.py'), str(path),
            '--output-root', str(ROOT / f'parent-{i}')], env=environment(store), capture_output=True, text=True)
        assert outcome.returncode and 'referenced' in outcome.stderr, 'accepted a linked parent'
    candidate = profile(leaf, 'leaf')
    original = leaf.read_bytes()
    with refuses(SystemExit, 'detached'):
        display_index_id(candidate)
    assert json.loads(candidate.read_bytes().splitlines()[0]) == json.loads(original.splitlines()[0])
    assert candidate.stat().st_size < len(original)
    manifest = json.loads(next((ROOT / 'leaf/manifests').rglob('*.manifest.json')).read_text())
    display_id = manifest['policy']['display_index_id']
    assert display_id == leaf.stem.split('_')[-1] != sid
    shutil.copyfile(candidate, leaf)
    reset_display_index(store, display_id)
    assert chat(read_view(store, sid), ids=True) == chat(view, ids=True)
    check_recovery(store, sid, neighbor, 'leaf')
    assert all(p.read_bytes() == before for p, before in parents.items())

    # Break only the disposable store, after the positive recovery check.
    stale = leaf.with_name('rollout-stale-' + leaf.name)
    shutil.copyfile(leaf, stale)
    with refuses(SystemExit, 'Not the current file'):
        display_index_id(stale)
    stale.unlink()
    base = json.loads(original.splitlines()[0])['payload']['history_base']
    parent = next(p for p in parents if p.stem.endswith(base['thread_id']))
    parent.write_bytes(parents[parent][:base['end_byte_offset'] - 1])
    with refuses(SystemExit, 'incomplete'):
        display_index_id(leaf)
    parent.write_bytes(parents[parent])

    reset_display_index(store, sid)
    shutil.copyfile(candidate, leaf)
    assert recovery_bytes(manifest) == original, 'staging recovery should not require a display cache'
    with refuses(SystemExit, 'Display index changed'):
        recovery_bytes(dict(manifest, policy=dict(manifest['policy'], display_index_id=sid)))
    with leaf.open('ab') as output:
        output.write(original.splitlines(keepends=True)[-1])
    with refuses(SystemExit, 'overlap'):
        recovery_bytes(manifest)
    outcome = subprocess.run([sys.executable, str(REPO / 'chat_codex_session.py'), str(leaf),
        '--output-root', str(ROOT / 'missing-base')], env=environment(store), capture_output=True, text=True)
    assert outcome.returncode and 'incomplete' in outcome.stderr
    print('paginated PASS: current file only; both older links and display intact', flush=True)


def model_records(path):
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    start = max(i for i, row in enumerate(rows) if row.get('type') == 'compacted')
    return [rows[start]['payload']] + [row['payload'] for row in rows[start + 1:] if row.get('type') == 'response_item']


def check_native_display(mode):
    prefix = mode + '-display-'
    store = setup(prefix + 'source')
    image = ROOT / (prefix + 'pixel.png')
    image.write_bytes(base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='))
    plan = {'mode': 'plan', 'settings': {'model': 'gpt-6.3-astra', 'reasoning_effort': 'high',
                                         'developer_instructions': None}}
    with closing(Client(store)) as client:
        sid = client.rpc('thread/start', {'historyMode': mode, 'cwd': str(ROOT / 'work'),
                         'approvalPolicy': 'never', 'sandbox': 'read-only'})['thread']['id']
        # Keep the review first after the summary: its entry marker precedes its task_started.
        for text in ('REPLACE_ME', 'REVIEW_TARGET', 'PLAN_IMAGE', 'PLAN_TAIL'):
            if text == 'REVIEW_TARGET':
                client.rpc('review/start', {'threadId': sid, 'delivery': 'inline',
                           'target': {'type': 'custom', 'instructions': text}})
            else:
                parts = [{'type': 'text', 'text': text}]
                if text == 'PLAN_IMAGE':
                    parts.append({'type': 'localImage', 'path': str(image)})
                client.rpc('turn/start', {'threadId': sid, 'input': parts, 'collaborationMode': plan})
            assert client.wait('turn/completed')['params']['turn']['status'] == 'completed'
        source = Path(client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})['thread']['path'])

    # Only the first exchange is summarized. The plan-only reply is old, the other is protected.
    rows = list(map(json.loads, source.read_text().splitlines()))
    for row in rows:
        row['timestamp'] = '2026-04-01' + row['timestamp'][10:]
        if row['payload'].get('type') == 'task_complete':
            break
    source.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    summary = ROOT / (prefix + 'summary.md')
    summary.write_text('## Week of Apr 1, 2026\n\nDISPLAY_SUMMARY')
    ordinary = profile(source, prefix + 'ordinary')
    rebuilt = profile(source, prefix + 'v3', '--summary-file', str(summary), script='chat_codex_v3.py')

    def resume(label, path):
        cold = setup(prefix + label)
        (cold / 'sessions').mkdir()
        shutil.copyfile(path, cold / 'sessions' / source.name)
        with closing(Client(cold)) as client:
            client.rpc('thread/resume', {'threadId': sid})
            view = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
            client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': 'CHECK_DISPLAY'}]})
            assert client.wait('turn/completed')['params']['turn']['status'] == 'completed'
            messages = [(i['role'], i['content']) for i in requests[-1]['input']
                        if i.get('role') in ('user', 'assistant')
                        and not i['content'][0].get('text', '').startswith('<environment_context>')]
            return chat(view, ids=mode == 'paginated'), messages

    original, messages = resume('control', source)
    assert [v.strip() for k, v, _ in original if k == 'plan'] == ['# IMAGE_PLAN', '# TAIL_PLAN']
    assert [(k, v) for k, v, _ in original if k.endswith('ReviewMode')] == [
        ('enteredReviewMode', 'REVIEW_TARGET'), ('exitedReviewMode', 'REVIEW_RESULT')]
    assert any(p['type'] == 'localImage' and p['path'] == str(image)
               for k, v, _ in original if k == 'userMessage' for p in v)
    assert any(p['type'] == 'input_image' for _, parts in messages for p in parts)
    wire = json.dumps(messages)
    assert all(marker in wire for marker in ('IMAGE_PLAN', 'TAIL_PLAN', '<user_action>', 'REVIEW_RESULT'))
    cleaned, retained = resume('cleaned', ordinary)
    assert cleaned == original, (mode, 'cleanup display', cleaned)
    assert retained == messages, (mode, 'cleanup model input')
    displayed, renewed = resume('rebuilt', rebuilt)
    assert displayed[1:] == original[2:], (mode, 'v3 display', displayed)
    assert renewed[1:] == messages[2:], (mode, 'v3 retained model input')
    print(mode, 'PASS: image, plans and inline review after cleanup and v3', flush=True)


def check_v3_reconstruction(mode):
    prefix = mode + '-v3-'
    paginated = mode == 'paginated'
    work = ROOT / (prefix + 'work')
    work.mkdir()
    (work / 'AGENTS.md').write_text('V3_OLD_WORKSPACE')
    settings = {'model': 'gpt-6.3-astra', 'modelProvider': 'local-probe', 'cwd': str(work),
                'approvalPolicy': 'never', 'sandbox': 'read-only'}

    plan = {'mode': 'plan', 'settings': {'model': settings['model'], 'reasoning_effort': 'high',
                                         'developer_instructions': None}}

    def turn(client, text=None, **options):
        before = len(requests)
        if text is None:
            client.rpc('thread/compact/start', {'threadId': sid})
        else:
            client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': text}], **options})
        completed = client.wait('turn/completed')['params']['turn']
        assert completed['status'] == 'completed', completed
        request = requests[before]
        if text is None:
            assert request['input'][-1]['type'] == 'compaction_trigger'
        if text in ('PROBE_TOOL', 'PROBE_TOOL_COLD'):
            assert len(requests) == before + 2 and 'NATIVE_42' in requests[-1]['input'][-1]['output']
        return request

    old = [f'V3_OLD_{i:02d}' for i in range(1, 22)] + ['V3_REPLACED']
    source_store = setup(prefix + 'source', remote=True)
    with closing(Client(source_store)) as client:
        sid = client.rpc('thread/start', dict(settings, historyMode=mode))['thread']['id']
        for prompt in (*old, None, 'V3_BEFORE', None):
            turn(client, prompt)
        original_checkpoint = f'opaque_{len(requests)}'
        turn(client, 'V3_AFTER', collaborationMode=plan)
        view = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
        source = Path(view['thread']['path'])
        original_chat = chat(view, ids=paginated)

    # Give each old native exchange its own date for the full-window extension test.
    rows = [json.loads(line) for line in source.read_text().splitlines()]
    assert rows[0]['payload'].get('history_mode', 'legacy') == mode
    assert sum(row['type'] == 'compacted' for row in rows) == 2
    day = 1
    days = iter((*range(1, 23), 22, 23, 23, 23))
    for row in rows[1:]:
        if row['payload'].get('type') == 'task_started':
            day = next(days)
        row['timestamp'] = f'2026-04-{day:02d}' + row['timestamp'][10:]
    source.write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def import_blocks(path, stage, blocks):
        summary = ROOT / (prefix + stage + '.md')
        summary.write_text('\n\n'.join(blocks))
        return profile(path, prefix + stage, '--summary-file', str(summary), script='chat_codex_v3.py')

    weeks = ['## Period of Apr 1-21, 2026\n\nFIRST_DOSSIER', '## Week of Apr 22, 2026\n\nSECOND_DOSSIER']
    candidate = import_blocks(source, 'import', weeks)
    rebuilt = list(map(json.loads, candidate.read_text().splitlines()))
    assert rebuilt[0]['payload'].get('history_mode', 'legacy') == mode
    if paginated:
        assert rebuilt[-1]['ordinal'] >= rows[-1]['ordinal']
    snapshots = [row for row in rows if row['payload'].get('type') == 'thread_settings_applied'
                 and row['payload']['thread_id'] == sid]
    saved, = [row for row in rebuilt if row['payload'].get('type') == 'thread_settings_applied']
    assert dict(saved, ordinal=None) == dict(snapshots[-1], ordinal=None)
    (work / 'AGENTS.md').write_text('V3_WORKSPACE')
    dialogue = [('user', '[Codex]\n\n' + week) for week in weeks] + [
        ('user', 'V3_BEFORE'), ('assistant', 'ANSWER_V3_BEFORE'),
        ('user', 'V3_AFTER'), ('assistant', 'ANSWER_V3_AFTER')]
    with_tool = dialogue + [('user', 'PROBE_TOOL')]
    completed = with_tool + [('assistant', 'LOCAL_REPLY: PROBE_ONE PROBE_TWO PROBE_THREE')]

    def bare_resume(client):
        # The home defaults to Sol/low; only the saved thread should supply Astra/high/Plan.
        result = client.rpc('thread/resume', {'threadId': sid})
        actual = result['model'], result['reasoningEffort'], result['collaborationMode']['mode']
        assert actual == (settings['model'], 'high', 'plan'), ('v3 resume settings', actual)

    def check_display(client, expected):
        view = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
        assert view['thread']['turns'][0]['startedAt'] is not None, 'summary missing start time'
        displayed = chat(view, ids=paginated)
        visible = [('user', value[0]['text']) if kind == 'userMessage' else ('assistant', value)
                   for kind, value, _ in displayed if kind != 'contextCompaction']
        assert visible == expected, (mode, 'v3 display', visible)
        return displayed

    def check_messages(request, expected):
        messages = [(item['role'], part['text']) for item in request['input'] if item.get('role') in ('user', 'assistant')
                    for part in item['content'] if not part['text'].startswith(('# AGENTS.md', '<environment_context>'))]
        assert messages == expected, (mode, 'v3 model dialogue', messages)

    def check_input(request, expected, checkpoints, workspace='V3_WORKSPACE'):
        items = request['input']
        if items[-1]['type'] != 'compaction_trigger':
            actual = request['model'], request['reasoning']['effort']
            assert actual == (settings['model'], 'high'), ('v3 request settings', actual)
        check_messages(request, expected)
        assert [i['encrypted_content'] for i in items if i['type'] == 'compaction'] == checkpoints
        wire = json.dumps(items)
        for marker in (workspace, '# AGENTS.md instructions for ', 'V3_DEVELOPER', '<environment_context>',
                       '<collaboration_mode># Plan Mode'):
            assert wire.count(marker) == 1, (marker, wire.count(marker))
        tools, = [item['tools'] for item in items if item['type'] == 'additional_tools']
        assert any(tool['name'] == 'spawn_agent' for group in tools for tool in group.get('tools', []))

    def fresh_copy(stage, candidate):
        store = setup(prefix + stage, remote=True)
        path = store / 'sessions' / source.name
        path.parent.mkdir()
        shutil.copyfile(candidate, path)
        return store, path

    # Cross the old 20k replay cutoff with real native summary turns, then
    # extend the history without losing the oldest block on screen or in context.
    prior = [f'## Week of Apr {i}, 2026\n\nMEMORY_{i:02d}\n' + 'fictional ' * 800 for i in range(1, 22)]
    first = import_blocks(source, 'prior', prior)
    extended = import_blocks(first, 'extended', weeks[1:])
    extension, extended_path = fresh_copy('extension', extended)
    expected = [('user', '[Codex]\n\n' + block.rstrip()) for block in prior] + dialogue[1:]
    with closing(Client(extension)) as client:
        bare_resume(client)
        check_display(client, expected)
        check_input(turn(client, 'V3_EXTEND'), expected + [('user', 'V3_EXTEND')], [])
        turn(client, 'V3_SWITCH', collaborationMode={'mode': 'default', 'settings': {
            'model': settings['model'], 'reasoning_effort': 'medium', 'developer_instructions': None}})
        turn(client, 'V3_KEEP')

    trimmed = profile(extended_path, prefix + 'ordinary')
    assert sum(r['payload'].get('type') == 'thread_settings_applied'
               for r in map(json.loads, trimmed.read_text().splitlines())) == 1
    renewed = import_blocks(trimmed, 'renewed', ['## Week of Apr 23, 2026\n\nTHIRD_DOSSIER'])
    refreshed, _ = fresh_copy('refreshed', renewed)
    with closing(Client(refreshed)) as client:
        result = client.rpc('thread/resume', {'threadId': sid})
        actual = result['reasoningEffort'], result['collaborationMode']['mode']
        assert actual == ('medium', 'default'), ('settings after cleanup and renewal', actual)
        assert turn(client, 'V3_CHECK')['reasoning']['effort'] == 'medium'

    store, path = fresh_copy('reconstructed', candidate)
    with closing(Client(store)) as client:
        bare_resume(client)
        imported = check_display(client, dialogue)
        assert imported[len(weeks):] == original_chat[2 * len(old):]
        check_input(turn(client, 'PROBE_TOOL'), with_tool, [])
        check_input(turn(client), completed, [])
        opaque = f'opaque_{len(requests)}'
        compacted_chat = check_display(client, completed)

    cleaned = profile(path, prefix + 'post-compact')
    assert model_records(cleaned) == model_records(path)
    cold, _ = fresh_copy('cold', cleaned)
    with closing(Client(cold)) as client:
        bare_resume(client)
        assert check_display(client, completed) == compacted_chat
        # The small fixture's user text carries over; assistant replies no longer do.
        carried = [pair for pair in with_tool if pair[0] == 'user']
        check_input(turn(client, 'PROBE_TOOL_COLD'), carried + [('user', 'PROBE_TOOL_COLD')], [opaque])

    # Undo on a separate continuation, before the next compaction closes recovery.
    manifest = json.loads(next((ROOT / (prefix + 'import') / 'manifests').rglob('*.manifest.json')).read_text())
    policy = manifest['policy']

    def install(data):
        source.write_bytes(data)
        if paginated:
            assert policy['display_index_reset_required_after_swap'] and policy['display_index_id'] == sid
            reset_display_index(source_store, policy['display_index_id'])

    (work / 'AGENTS.md').write_text('V3_OLD_WORKSPACE')
    install(candidate.read_bytes())
    new = [('user', 'V3_NEW'), ('assistant', 'ANSWER_V3_NEW'),
           ('user', 'V3_NEXT'), ('assistant', 'ANSWER_V3_NEXT')]
    with closing(Client(source_store)) as client:
        bare_resume(client)
        assert check_display(client, dialogue) == imported
        client.rpc('thread/shellCommand', {'threadId': sid, 'command': 'echo V3_SHELL'})
        assert client.wait('turn/completed')['params']['turn']['status'] == 'completed'
        request = turn(client, 'V3_NEW', collaborationMode=dict(plan, mode='default'))
        shell, = [part['text'] for item in request['input'] if item.get('role') == 'user'
                  for part in item['content'] if part['text'].startswith('<user_shell_command>')]
        assert 'V3_SHELL' in shell
        turn(client, 'V3_NEXT')
        appended = check_display(client, dialogue + new)[len(imported):]
    install(recovery_bytes(manifest))
    with closing(Client(source_store)) as client:
        resumed = client.rpc('thread/resume', {'threadId': sid})
        assert resumed['collaborationMode']['mode'] == 'default'
        restored = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
        assert chat(restored, ids=paginated) == original_chat + appended
        if paginated:
            assert any(item.get('source') == 'userShell' and item['aggregatedOutput'].strip() == 'V3_SHELL'
                       for t in restored['thread']['turns'] for item in t['items'])
        original = [('user', text) for text in old] + [('user', 'V3_BEFORE'), *dialogue[-2:]]
        request = turn(client, 'V3_VERIFY')
        check_input(request, original + [('user', shell)] + new + [('user', 'V3_VERIFY')],
                    [original_checkpoint], 'V3_OLD_WORKSPACE')
        wire = json.dumps(request['input'])
        assert wire.count('<collaboration_mode># Collaboration Mode: Default') == 1
        assert wire.index('# Plan Mode') < wire.index('# Collaboration Mode: Default')
    print(mode, 'PASS: v3 dialogue, display, settings, setup, tools, remote compaction, cold resume and recovery', flush=True)


try:
    print(subprocess.check_output([CODEX, '--version'], text=True).strip(), flush=True)
    for mode in ('legacy', 'paginated'):
        store = setup(mode)
        client = Client(store)
        try:
            response = client.rpc('thread/start', {'model': 'gpt-6.1-sol', 'modelProvider': 'local-probe',
                'cwd': str(ROOT / 'work'), 'approvalPolicy': 'never', 'sandbox': 'read-only', 'historyMode': mode})
            sid = response['thread']['id']
            for text in ('{"agent_id":"PROBE_ONE"}', '# AGENTS.md instructions for PROBE_TWO'):
                client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': text}]})
                client.wait('turn/completed')
            abort_seen.clear()
            abort_release.clear()
            interrupted = client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': 'PROBE_ABORT'}]})
            assert abort_seen.wait(timeout=15)
            try:
                client.rpc('turn/interrupt', {'threadId': sid, 'turnId': interrupted['turn']['id']})
                client.wait('turn/completed')
            finally:
                abort_release.set()
            client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': 'PROBE_FAIL'}]})
            client.wait('turn/completed')
            client.rpc('thread/compact/start', {'threadId': sid})
            client.wait('turn/completed')
            client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': 'PROBE_THREE'}]})
            client.wait('turn/completed')
            client.rpc('thread/compact/start', {'threadId': sid})
            client.wait('turn/completed')
            client.rpc('turn/start', {'threadId': sid, 'input': [{'type': 'text', 'text': 'PROBE_FOUR'}]})
            client.wait('turn/completed')
            view = client.rpc('thread/read', {'threadId': sid, 'includeTurns': True})
            (store.parent / 'view.json').write_text(json.dumps(view))
            other = client.rpc('thread/start', {'model': 'gpt-6.1-sol', 'modelProvider': 'local-probe',
                'cwd': str(ROOT / 'work'), 'approvalPolicy': 'never', 'sandbox': 'read-only', 'historyMode': mode})
            client.rpc('turn/start', {'threadId': other['thread']['id'], 'input': [{'type': 'text', 'text': 'UNRELATED'}]})
            client.wait('turn/completed')
            other_view = client.rpc('thread/read', {'threadId': other['thread']['id'], 'includeTurns': True})
            print(mode, sid, 'turns=', len(view['thread']['turns']), 'requests=', len(requests), flush=True)
        finally:
            client.close()
        paths = list((store / 'sessions').rglob(f'*{sid}.jsonl'))
        assert len(paths) == 1
        rows = [json.loads(line) for line in paths[0].read_bytes().splitlines()]
        print(mode, 'native_mode=', rows[0]['payload'].get('history_mode'),
              'compactions=', sum(row.get('type') == 'compacted' for row in rows), flush=True)
        original_model = model_records(paths[0])
        check_resume_input(mode, paths[0], sid)
        candidate = profile(paths[0], mode + '-cleaned')
        repeat = profile(candidate, mode + '-repeated')
        assert candidate.read_bytes() == repeat.read_bytes(), 'cleanup is not idempotent'
        assert model_records(candidate) == original_model, 'active checkpoint/model records changed'

        check_native_display(mode)
        check_v3_reconstruction(mode)
        if mode == 'legacy':  # Historical summaries without native turn wrappers.
            extension_source = ROOT / 'extension-source.jsonl'
            old_marker, new_marker = 'OLD_AUTHORED_MEMORY', 'NEW_AUTHORED_MEMORY'
            old_summaries = [{'type': 'response_item', 'timestamp': rows[0]['timestamp'], 'payload': {
                'type': 'message', 'role': 'user', 'content': [{'type': 'input_text',
                'text': f'[Aster]\n\n##  Week of Apr {i + 1}, 2026\n\n{old_marker}_{i:02d}\n' + 'fictional ' * 800}]}}
                for i in range(21)]
            # Keep the final native turn on a different UTC day from the summary.
            from datetime import date, timedelta
            heading_day = date.fromisoformat(rows[0]['timestamp'][:10])
            tomorrow = (heading_day + timedelta(days=1)).isoformat()
            last = max(i for i, row in enumerate(rows) if row['payload'].get('type') == 'task_started')
            tail = [dict(row, timestamp=tomorrow + row['timestamp'][10:]) for row in rows[last:]]
            extension_rows = [rows[0], *old_summaries, *rows[1:last], *tail]
            extension_source.write_text(''.join(json.dumps(row) + '\n' for row in extension_rows))
            new_summary = ROOT / 'extension-summary.md'
            new_summary.write_text(f'## Week of {heading_day:%b} {heading_day.day}, {heading_day.year}\n\n{new_marker}\n')
            extension_output = ROOT / 'extension-output'
            subprocess.run([sys.executable, str(REPO / 'chat_codex_v3.py'), str(extension_source),
                '--summary-file', str(new_summary), '--speaker-name', 'Aster', '--output-root', str(extension_output)],
                env=environment(store), capture_output=True, text=True, check=True, timeout=30)
            extension_manifest = json.loads(next((extension_output / 'manifests').rglob('*.manifest.json')).read_text())
            extension_store = setup('legacy-extension')
            extension_path = extension_store / 'sessions' / paths[0].name
            extension_path.parent.mkdir()
            shutil.copyfile(extension_manifest['artifacts']['compacted_copy'], extension_path)
            assert new_marker in json.dumps(chat(read_view(extension_store, sid))), 'v3 summary missing from display'
            extension = subprocess.run([CODEX, '-a', 'never', 'exec', '-s', 'read-only',
                'resume', sid, '--skip-git-repo-check', '--json', 'EXTENSION_PROBE'],
                env=environment(extension_store), cwd=ROOT / 'work', capture_output=True, text=True, timeout=30)
            assert extension.returncode == 0, extension.stderr
            assert all(marker in json.dumps(requests[-1]['input']) for marker in (
                *(f'{old_marker}_{i:02d}' for i in range(21)), new_marker))
            print(mode, 'PASS: v3 extension loads both prior and new authored memory', flush=True)

        cold = setup(mode + '-cold')
        restored = cold / 'sessions' / paths[0].name
        restored.parent.mkdir()
        shutil.copyfile(candidate, restored)
        actual = chat(read_view(cold, sid), ids=mode == 'paginated')
        expected = chat(view, ids=mode == 'paginated')
        assert sum(item[0] == 'userMessage' for item in expected) == 6
        assert sum(item[0] == 'agentMessage' for item in expected) == 4
        assert actual == expected, (mode, 'expected', expected, 'actual', actual)

        # This store already indexed the original before the file is replaced.
        shutil.copyfile(candidate, paths[0])
        if mode == 'paginated':
            try:
                read_view(store, sid)
            except AssertionError as error:
                assert 'durable rollout shrank' in str(error), error
            else:
                assert 'durable rollout shrank' in (store.parent / 'stderr').read_text(), 'stale-index negative control did not trigger'
            reset_display_index(store, sid)
        cached_view = read_view(store, sid)
        assert chat(cached_view, ids=mode == 'paginated') == chat(view, ids=mode == 'paginated')
        if mode == 'paginated':
            assert [(turn['id'], turn['status']) for turn in cached_view['thread']['turns']] == [
                (turn['id'], turn['status']) for turn in view['thread']['turns']]
        assert chat(read_view(store, other['thread']['id']), ids=mode == 'paginated') == chat(other_view, ids=mode == 'paginated')
        check_recovery(store, sid, other['thread']['id'], mode + '-cleaned')
        if mode == 'paginated':
            check_linked_history(store, sid, other['thread']['id'])
        result = subprocess.run([CODEX, '-a', 'never', 'exec', '-s', 'read-only',
            'resume', sid, '--skip-git-repo-check', '--json', 'PROBE_HEADLESS'],
            env=environment(cold), cwd=ROOT / 'work', capture_output=True, text=True, timeout=30)
        assert result.returncode == 0 and 'LOCAL_REPLY' in result.stdout, result.stderr
        assert 'PROBE_HEADLESS' in json.dumps(requests[-1]['input'])
        assert any(item.get('role') == 'user' and any(part.get('text') == 'PROBE_FOUR'
                   for part in item.get('content', [])) for item in requests[-1]['input'])
        print(mode, 'PASS: native compaction, abort, repeat, model context, fresh/cached UI, other thread, headless', flush=True)
finally:
    server.shutdown()
    server.server_close()
    scratch.cleanup()
