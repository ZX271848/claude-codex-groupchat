"""In-memory, per-worker projection of displayable events. No tool output or prompts."""
import re
import threading
import time


LIMIT = 48
TEXT_LIMIT = 1600


def clipped(value, limit=TEXT_LIMIT):
    if not isinstance(value, str):
        return ''
    return value[:limit] + ('…' if len(value) > limit else '')


def filename(path):
    if not isinstance(path, str) or '://' in path:
        return ''
    return clipped(re.split(r'[/\\]', path.rstrip('/\\'))[-1].strip(), 80)


def program(command):
    """Only show a program name. No arguments, environment assignments or shell text."""
    if not isinstance(command, str):
        return ''
    part = command.strip()[:500]
    wrapper = re.match(r"""^(?:/[\w./-]+/)?(?:ba|z|da)?sh\s+-[il]*c\s+['"]?""", part)
    if wrapper:
        part = part[wrapper.end():]
    match = re.match(r'^(?:[\w./-]+/)?([a-zA-Z0-9_][\w.+-]{0,40})(?:\s|$)', part)
    return match[1] if match else ''


def describe(name, args):
    args = args if isinstance(args, dict) else {}
    if name in ('Bash', 'PowerShell', 'run_command', 'commandExecution'):
        actions = args.get('commandActions')
        if isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict):
            action = actions[0]
            label = {'read': '读取文件', 'listFiles': '查看目录', 'search': '搜索文件'}.get(action.get('type'))
            if label:
                return label, filename(action.get('path') or action.get('name'))
        return '运行命令', program(args.get('command') or args.get('CommandLine'))
    if name == 'fileChange':
        changes = [filename(c.get('path')) for c in args.get('changes') or [] if isinstance(c, dict)]
        return '修改文件', '、'.join(changes[:3]) + (f' 等 {len(changes)} 个文件' if len(changes) > 3 else '')
    for label, names in (
        ('读取文件', ('Read', 'read_file', 'view_file', 'view_file_outline')),
        ('查看目录', ('LS', 'list_dir', 'list_directory')),
        ('搜索文件', ('Grep', 'Glob', 'grep_search', 'find_by_name', 'search_in_files')),
        ('写入文件', ('Write', 'write_to_file')),
        ('修改文件', ('Edit', 'MultiEdit', 'NotebookEdit', 'edit_file', 'replace_file_content', 'multi_replace_file_content')),
        ('删除文件', ('delete_file',)), ('查看图片', ('imageView',)),
    ):
        if name in names:
            path = next((args[k] for k in ('file_path', 'notebook_path', 'path', 'TargetFile', 'AbsolutePath',
                                           'Path', 'DirectoryPath', 'SearchPath') if args.get(k)), None)
            return label, filename(path)
    labels = {'WebSearch': '搜索网页', 'webSearch': '搜索网页', 'search_web': '搜索网页',
              'WebFetch': '读取网页', 'read_url_content': '读取网页', 'imageGeneration': '生成图片',
              'contextCompaction': '整理上下文', 'sleep': '等待', 'Agent': '调用子代理',
              'Task': '调用子代理', 'subAgentActivity': '子代理工作', 'collabAgentToolCall': '协调子代理',
              'TodoWrite': '更新计划', 'TaskCreate': '创建任务', 'TaskUpdate': '更新任务'}
    if name in labels:
        return labels[name], ''
    tool = args.get('tool') if name in ('dynamicToolCall', 'mcpToolCall') else name
    return '调用工具', tool if isinstance(tool, str) and re.fullmatch(r'[\w.:-]{1,90}', tool) else ''


class Activity:
    """One bounded timeline. Pending calls are matched by native ID, including parallel calls."""

    def __init__(self):
        self.lock = threading.RLock()
        self.rows = []
        self.start_time = None
        self.state = 'idle'

    def begin(self, quiet=False):
        with self.lock:
            self.rows = []
            self.start_time = time.monotonic()
            self.state = 'running'
            self.quiet = quiet
            self.omitted = 0
            self.claude_message = 0
            self.claude_blocks = {}
            self.phase('加载聊天记录' if quiet else '等待模型响应')

    def _append(self, kind, label, detail='', key=None, state='running'):
        now = time.monotonic()
        row = dict(kind=kind, label=label, detail=clipped(detail), key=key, state=state,
                   at=time.strftime('%H:%M:%S'), start=now, end=None if state == 'running' else now)
        if len(self.rows) >= LIMIT:
            index = next((i for i, r in enumerate(self.rows) if r['end'] is not None), 0)
            self.rows.pop(index)
            self.omitted += 1
        self.rows.append(row)
        return row

    def _end_phases(self):
        for r in self.rows:
            if r['end'] is None and r['kind'] != 'tool':
                r.update(end=time.monotonic(), state='done')

    def phase(self, label):
        with self.lock:
            if self.state != 'running' or (self.quiet and self.rows):
                return
            if self.rows and self.rows[-1]['label'] == label and self.rows[-1]['end'] is None:
                return
            self._end_phases()
            self._append('phase', label)

    def summary(self, key, text='', *, append=False, done=False):
        with self.lock:
            if self.state != 'running' or self.quiet:
                return
            row = self._find('summary', key)
            if not row:
                self._end_phases()
                row = self._append('summary', '思考中', key=key)
            if isinstance(text, str) and text:
                row['detail'] = clipped((row['detail'] if append else '') + text)
            if done:
                row.update(state='done', end=time.monotonic())

    def note(self, label, text):
        with self.lock:
            if self.start_time is None or self.quiet or not isinstance(text, str) or not text.strip():
                return
            if self.rows and self.rows[-1]['label'] == label and self.rows[-1]['detail'] == clipped(text):
                return
            self._append('note', label, text, state='done')

    def _find(self, kind, key):
        return next((r for r in reversed(self.rows) if r['kind'] == kind and r['key'] == key), None)

    def tool(self, key, name=None, args=None, *, status='running', duration=None):
        with self.lock:
            if self.state != 'running' or self.quiet:
                return
            row = self._find('tool', key)
            if not row and not name:
                return
            label, detail = describe(name, args)
            if not row:
                self._end_phases()
                row = self._append('tool', label, detail, key)
            elif row['end'] is not None:
                return
            elif name:
                if label != '调用工具' or row['label'] == '调用工具':
                    row['label'] = label
                if detail:
                    row['detail'] = detail
            if status != 'running':
                row.update(end=time.monotonic(), state=status)
                if isinstance(duration, (int, float)) and 0 <= duration < 10**8:
                    row['start'] = row['end'] - duration

    def finish(self, state):
        with self.lock:
            if self.state != 'running':
                return
            self.state = state
            self.end_time = time.monotonic()
            for r in self.rows:
                if r['end'] is None:
                    outcome = 'unknown' if r['kind'] == 'tool' else 'done'
                    r.update(end=self.end_time, state='stopped' if state == 'stopped' else outcome)
            self.claude_blocks.clear()

    def observe(self, provider, event, payload=None):
        """A missing or unexpected display field must never stop the transport."""
        with self.lock:
            if self.state != 'running' or self.quiet:
                return
            try:
                if provider == 'gpt':
                    self._gpt(event, payload)
                elif provider == 'claude':
                    self._claude(event, payload)
                elif provider == 'gemini':
                    self._gemini(event)
            except (TypeError, ValueError, KeyError, AttributeError, IndexError):
                return

    def _gpt(self, method, p):
        if method == 'turn/plan/updated':
            active = next((s['step'] for s in p['plan'] if s.get('status') == 'inProgress'), None)
            if active:
                self.note('当前计划', active)
            return
        if method == 'item/reasoning/summaryTextDelta':
            key = p['itemId']
            row = self._find('summary', key)
            index = p.get('summaryIndex', 0)
            separator = '\n\n' if row and row.get('index', 0) != index and row['detail'] else ''
            self.summary(key, separator + p['delta'], append=True)
            self._find('summary', key)['index'] = index
            return
        if method not in ('item/started', 'item/completed'):
            return
        item = p['item']
        kind, key = item.get('type'), item.get('id')
        done = method == 'item/completed'
        if kind == 'reasoning':
            parts = item.get('summary') or []
            text = parts if isinstance(parts, str) else '\n\n'.join(t for t in parts if isinstance(t, str))
            self.summary(key, text, done=done)
        elif kind == 'agentMessage' and not done:
            self.phase('正在撰写回答' if item.get('phase') == 'final_answer' else '正在生成文字')
        elif kind == 'plan' and done:
            self.note('工作计划', item.get('text'))
        elif kind in ('commandExecution', 'fileChange', 'mcpToolCall', 'dynamicToolCall',
                      'collabAgentToolCall', 'webSearch', 'imageView', 'imageGeneration', 'contextCompaction', 'sleep'):
            status = 'running'
            if done:
                result = item.get('result')
                failed = (item.get('status') in ('failed', 'declined', 'error') or item.get('exitCode') not in (0, None)
                          or item.get('success') is False or item.get('error')
                          or (isinstance(result, dict) and result.get('isError')))
                status = 'failed' if failed else 'done'
            ms = item.get('durationMs')
            self.tool(key, kind, item, status=status, duration=ms/1000 if isinstance(ms, (int, float)) else None)

    def _claude(self, ev, model):
        if ev.get('parent_tool_use_id') or ev.get('isReplay'):
            return
        if ev.get('type') in ('assistant', 'user'):
            blocks = ev.get('message', {}).get('content')
            if not isinstance(blocks, list):
                return
            for block in blocks:
                if block.get('type') == 'tool_use' and ev['type'] == 'assistant':
                    self.tool(block['id'], block.get('name'), block.get('input'))
                elif block.get('type') == 'tool_result' and ev['type'] == 'user':
                    self.tool(block['tool_use_id'], status='failed' if block.get('is_error') else 'done')
            return
        if ev.get('type') != 'stream_event':
            return
        e = ev['event']
        index = e.get('index', 0)
        if e['type'] == 'message_start':
            self.claude_message += 1
            self.claude_blocks.clear()
            self.claude_model = (e.get('message') or {}).get('model') or model
        elif e['type'] == 'content_block_start':
            block = e['content_block']
            kind = block.get('type')
            if kind == 'tool_use':
                self.tool(block['id'], block.get('name'), block.get('input'))
            elif kind == 'text':
                self.phase('正在生成文字')
            elif kind in ('thinking', 'redacted_thinking'):
                key = (self.claude_message, index)
                # Only the supported Claude families' provider summaries can supply text.
                known = re.match(r'^claude-(?:(?:fable|opus|sonnet)-5|haiku-4-5)(?:-|$)',
                                 getattr(self, 'claude_model', model) or '')
                self.claude_blocks[index] = (key, kind == 'thinking' and bool(known))
                self.summary(key)
        elif index in self.claude_blocks:
            key, readable = self.claude_blocks[index]
            delta = e.get('delta') or {}
            if e['type'] == 'content_block_delta' and readable and delta.get('type') == 'thinking_delta':
                self.summary(key, delta.get('thinking'), append=True)
            elif e['type'] == 'content_block_stop':
                self.summary(key, done=True)
                del self.claude_blocks[index]

    def _gemini(self, step):
        kind, state = step.get('step_type'), step.get('state')
        if kind == 'tool':
            info = step.get('tool_info') or {}
            name = step.get('tool_name') or info.get('name')
            status = ('failed' if state == 'ERROR' or info.get('error') else
                      'done' if state == 'DONE' else 'running')
            self.tool(step['step_index'], name, info.get('parameters'), status=status,
                      duration=step.get('duration_seconds'))
        elif kind in ('thinking', 'reasoning'):
            self.summary(step['step_index'], done=state in ('DONE', 'ERROR'))
        elif kind == 'agent_response' and step.get('text_delta'):
            self.phase('正在生成文字')
        elif kind == 'checkpoint' and state == 'ACTIVE':
            self.phase('保存检查点')

    def snapshot(self, *, compact=False):
        with self.lock:
            if self.start_time is None:
                return None
            now = time.monotonic() if self.state == 'running' else self.end_time
            active = [r for r in self.rows if r['end'] is None]
            current = next((r for r in reversed(active) if r['kind'] == 'tool'), active[-1] if active else None)
            label = current['label'] if current else '等待模型响应'
            if self.state != 'running':
                label = {'done': '已完成', 'failed': '未完成', 'stopped': '已停止'}[self.state]
            result = dict(state=self.state, label=label, elapsed=int(now - self.start_time))
            if compact:
                return result
            result.update(detail=current['detail'] if current and current['kind'] == 'tool' else '',
                          parallel=sum(r['kind'] == 'tool' for r in active), omitted=self.omitted, steps=[])
            for r in self.rows:
                step = {k: r[k] for k in ('kind', 'label', 'detail', 'at', 'state')}
                if r['kind'] == 'summary':
                    step['label'] = '思考摘要' if r['detail'] else '思考'
                step['seconds'] = round((r['end'] if r['end'] is not None else now) - r['start'], 1)
                result['steps'].append(step)
            return result
