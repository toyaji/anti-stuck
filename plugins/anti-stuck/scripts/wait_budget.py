#!/usr/bin/env python3
"""Wait budget — waits on the same external job add up, and past the budget the next wait is denied.

tlimit caps one call; this caps the sum, so chaining short poll loops cannot turn into an hour of silent waiting.
- PreToolUse(Bash): a wait (sleep, a loop that sleeps or queries status, `aws ... wait`) or a status query
  (get-run, list-jobs, describe-*, gh run view, ... status) is charged to a target: the ARN, URL or run id in the
  command, otherwise its normalized shape. A wait is denied when the target's waits this turn plus this call's
  expected wait pass wait_target_minutes, or the turn's waits pass wait_turn_minutes; a denied target (or turn) stays
  spent until the next user message. Over budget, one status query per target still runs so the report can give the
  current state
- PostToolUse(Bash): adds the call's real duration (duration_ms; a command that only sleeps a little before other
  work is charged only its sleeps)
- UserPromptSubmit: a new user message starts a fresh budget
State: $ANTI_STUCK_HOME/state/wait-budget/<session>.json. Reporting after long calls stays with report_long_calls.py.
"""
import fcntl, glob, hashlib, json, os, re, sys, time

HOME = os.environ.get('ANTI_STUCK_HOME') or os.path.expanduser('~/.anti-stuck')
STATE_DIR = os.path.join(HOME, 'state', 'wait-budget')
MAX_AGE = 24 * 3600
STALE_PENDING = 900  # a call whose PostToolUse never came (killed, failed) is charged its time up to the next call


def option(name, default):
    v = os.environ.get(f'CLAUDE_PLUGIN_OPTION_{name.upper()}')
    return default if v in (None, '') else v


TARGET_SECS = int(float(option('wait_target_minutes', 10)) * 60)
TURN_SECS = int(float(option('wait_turn_minutes', 15)) * 60)

UNQUOTE = re.compile(r"'[^']*'|\"[^\"]*\"")
HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n.*?\n\s*\1\s*(\n|$)", re.S)
SLEEP = re.compile(r'(?:^|[\s;&|(])sleep\s+(\d+(?:\.\d+)?)')
LOOP = re.compile(r'\bdo\b')
STATUS = re.compile(r'\b(get-run|get-job|list-jobs|list-runs|list-executions|describe-[a-z][\w-]*|get-[\w-]*status)\b'
                    r'|\bgh\s+(run\s+(view|list)|pr\s+checks)\b|(?<!git )(?<!but )\bstatus\b')
AWS_WAIT = re.compile(r'\baws\b[^\n;&|]*\swait\s+\S')
ASSIGN = re.compile(r'(?:^|[\s;&|(])([A-Za-z_]\w*)=("[^"\n]*"|\'[^\'\n]*\'|[^\s;&|()]+)')
TARGET_IDS = [re.compile(p) for p in (r'arn:aws[\w-]*:[^\s\'"\\;|&)]+', r'https?://[^\s\'"\\;|&)]+',
                                      r'\bgh\s+run\s+\w+\s+(\d+)', r'--run-id[= ]+([^\s\'";|&)]+)')]


def unwrap_tlimit(cmd):
    """Body of `tlimit <secs> '<body>' <key>` as rewritten by enforce_tlimit."""
    import shlex
    if '/tlimit' not in cmd.split('\n', 1)[0]:
        return cmd
    try:
        parts = shlex.split(cmd)
        return parts[2] if len(parts) >= 3 else cmd
    except ValueError:
        return cmd


def loop_count(code):
    m = re.search(r'\bseq\s+(\d+)(?:\s+(\d+))?(?:\s+(\d+))?', code)
    if m:
        a, b, c = (int(x) if x else None for x in m.groups())
        if c is not None:
            return max(1, (c - a) // max(1, b) + 1)
        return max(1, b - a + 1) if b is not None else max(1, a)
    m = re.search(r'\{(\d+)\.\.(\d+)\}', code)
    if m:
        return max(1, int(m.group(2)) - int(m.group(1)) + 1)
    m = re.search(r'-(?:lt|le)\s+(\d+)', code)
    return int(m.group(1)) if m else 1


def classify(cmd):
    """None for a call that does not wait, else {kind, deniable, expect, cap, key, what}."""
    body = re.sub(r'^\s*#\s*(eta|tlimit):[^\n]*\n', '', unwrap_tlimit(cmd))
    code = UNQUOTE.sub("''", HEREDOC.sub('\n', body))
    sleeps = sum(float(s) for s in SLEEP.findall(code))
    loop, status, aws_wait = bool(LOOP.search(code)), bool(STATUS.search(code)), bool(AWS_WAIT.search(code))
    if not (sleeps or status or aws_wait):
        return None
    if aws_wait or (loop and (sleeps or status)):
        kind, cap = 'wait', None
        seconds_bound = re.search(r'SECONDS\b[^\n;]*-(?:lt|le)\s+(\d+)', code)
        expect = int(seconds_bound.group(1)) if seconds_bound else int(sleeps * loop_count(code)) if loop else 0
    elif sleeps:
        kind, cap, expect = 'wait', (None if status else sleeps), int(sleeps)
    else:
        kind, cap, expect = 'poll', None, 0
    deniable = kind == 'wait' and (cap is None or sleeps >= 10)

    spelled = HEREDOC.sub('\n', body)
    for name, value in {m.group(1): m.group(2).strip('\'"') for m in ASSIGN.finditer(spelled)}.items():
        spelled = re.sub(r'\$\{?' + name + r'\}?(?!\w)', lambda _: value, spelled)
    for rx in TARGET_IDS:
        m = rx.search(spelled)
        if m:
            ident = m.group(m.lastindex or 0)
            return dict(kind=kind, deniable=deniable, expect=expect, cap=cap, key='id:' + ident, what=ident[:120])
    shape = re.sub(r'\s+', ' ', re.sub(r'\d+(\.\d+)?', 'N', code)).strip()
    return dict(kind=kind, deniable=deniable, expect=expect, cap=cap,
                key='shape:' + hashlib.sha1(shape.encode()).hexdigest()[:16], what=shape[:120])


class State:
    def __init__(self, session):
        self.path = os.path.join(STATE_DIR, re.sub(r'[^\w.-]', '_', session or 'default') + '.json')

    def __enter__(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.f = open(self.path, 'a+')
        fcntl.flock(self.f, fcntl.LOCK_EX)
        self.f.seek(0)
        try:
            self.d = json.load(self.f)
        except ValueError:
            self.d = {}
        self.d.setdefault('turn', 0.0)
        self.d.setdefault('targets', {})
        self.d.setdefault('pending', {})
        return self

    def __exit__(self, *exc):
        self.f.seek(0)
        self.f.truncate()
        json.dump(self.d, self.f, indent=1)
        self.f.close()

    def charge(self, entry, secs):
        if entry.get('cap') is not None:
            secs = min(secs, entry['cap'])
        t = self.d['targets'].setdefault(entry['key'], {'secs': 0.0, 'what': entry['what'], 'checks': 0})
        t['secs'] += secs
        t['last'] = secs
        self.d['turn'] += secs

    def settle_stale(self, now):
        for tid, p in list(self.d['pending'].items()):
            self.charge(p, min(now - p['start'], STALE_PENDING))
            del self.d['pending'][tid]


def mins(s):
    return f'{s / 60:.1f} min'


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
          "permissionDecision": "deny", "permissionDecisionReason": reason}}))


def call_id(d, cmd):
    return d.get('tool_use_id') or hashlib.sha1(unwrap_tlimit(cmd).encode()).hexdigest()


def pre(d):
    cmd = (d.get('tool_input') or {}).get('command', '')
    entry = classify(cmd)
    with State(d.get('session_id')) as st:
        now = time.time()
        st.settle_stale(now)
        if not entry:
            return
        t = st.d['targets'].get(entry['key'], {'secs': 0.0, 'checks': 0})
        expect = max(entry['expect'], t.get('last', 0)) if entry['kind'] == 'wait' else 0
        target_over = t.get('spent') or t['secs'] + expect > TARGET_SECS
        turn_over = st.d.get('spent') or st.d['turn'] + expect > TURN_SECS
        if target_over or turn_over:
            if entry['kind'] == 'poll' and t.get('checks', 0) == 0:
                st.d['targets'].setdefault(entry['key'], {'secs': 0.0, 'what': entry['what'], 'checks': 0})['checks'] = 1
            elif entry['deniable'] or entry['kind'] == 'poll':
                if target_over:
                    st.d['targets'].setdefault(entry['key'], {'secs': 0.0, 'what': entry['what'], 'checks': 0})['spent'] = True
                else:
                    st.d['spent'] = True
                which = (f"{mins(t['secs'])} on this target (limit {mins(TARGET_SECS)})" if target_over else
                         f"{mins(st.d['turn'])} this turn across all targets (limit {mins(TURN_SECS)})")
                deny(f"[anti-stuck: wait budget] You have already waited {which}; target: {entry['what']}. "
                     "Do not wait or poll again. Tell the user now: the current status, the expected remaining time, "
                     "and ask whether to keep waiting — then end your turn. Their next message starts a fresh budget.")
                return
        st.d['pending'][call_id(d, cmd)] = {**entry, 'start': now}


def post(d):
    cmd = (d.get('tool_input') or {}).get('command', '')
    with State(d.get('session_id')) as st:
        now = time.time()
        entry = st.d['pending'].pop(call_id(d, cmd), None)
        if entry is None:
            entry = classify(cmd)
            if not entry:
                return
            entry['start'] = now
        dur = d.get('duration_ms')
        st.charge(entry, dur / 1000 if isinstance(dur, (int, float)) else now - entry['start'])


def reset(d):
    with State(d.get('session_id')) as st:
        st.d = {'turn': 0.0, 'targets': {}, 'pending': {}}
    now = time.time()
    for p in glob.glob(os.path.join(STATE_DIR, '*.json')):
        try:
            if now - os.path.getmtime(p) > MAX_AGE:
                os.remove(p)
        except OSError:
            pass


def main():
    try:
        d = json.load(sys.stdin)
    except ValueError:
        return
    ev = d.get('hook_event_name')
    if ev == 'UserPromptSubmit':
        reset(d)
    elif d.get('tool_name') == 'Bash' and ev == 'PreToolUse':
        pre(d)
    elif d.get('tool_name') == 'Bash' and ev == 'PostToolUse':
        post(d)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:  # the budget only adds denials; when it breaks, tlimit still bounds each call
        print(f'anti-stuck wait budget skipped: {e}', file=sys.stderr)
