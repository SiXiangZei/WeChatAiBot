# -*- coding: utf-8 -*-
"""微信自动回复：监听独立窗口，调用 Cursor 生成回复，再后台发回对应窗口。

配置：同目录 config.ini
  python wechat_bot.py watch
  python wechat_bot.py send 会话名 回复内容
  python wechat_bot.py bubbles
"""
import configparser
import hashlib
import json
import os
import sys
import time
import ctypes
import urllib.request
import base64
import datetime
import re

import win32gui
import win32con

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from standalone_hotgate import AccessibilityGate
import comtypes.client
from comtypes.gen import UIAutomationClient as UIA

CONFIG_PATH = os.path.join(HERE, 'config.ini')
DATA_DIR = os.path.join(HERE, 'data')
STATE_PATH = os.path.join(DATA_DIR, 'watch_at_state.json')
LOG_PATH = os.path.join(DATA_DIR, 'watch_at.log')
AGENT_PATH = os.path.join(DATA_DIR, 'cursor_agent.json')

user32 = ctypes.windll.user32
OBJID_CLIENT = ctypes.c_int32(0xFFFFFFFC).value


def log(msg):
    line = time.strftime('%Y-%m-%d %H:%M:%S') + ' ' + msg
    print(line, flush=True)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def _parse_hm(text, default):
    try:
        hh, mm = text.strip().split(':')
        return int(hh), int(mm)
    except Exception:
        return default



def _split_names(raw):
    out = []
    for chunk in (raw or '').replace('，', ',').split(','):
        name = chunk.strip()
        if name and name not in out:
            out.append(name)
    return out


def load_config():
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(CONFIG_PATH, encoding='utf-8')
    chat = cp.get('chat', 'name', fallback='').strip()
    raw_names = cp.get('mention', 'at_name', fallback='')
    names = [n.strip() for n in raw_names.split(',') if n.strip()]
    if not names:
        names = []
    try:
        interval = cp.getint('schedule', 'interval_seconds', fallback=15)
    except Exception:
        interval = 15
    if interval < 3:
        interval = 3
    start = _parse_hm(cp.get('schedule', 'work_start', fallback='09:00'), (9, 0))
    end = _parse_hm(cp.get('schedule', 'work_end', fallback='18:00'), (18, 0))
    cursor_base = cp.get('cursor', 'api_base', fallback='https://api.cursor.com').strip().rstrip('/')
    cursor_key = cp.get('cursor', 'api_key', fallback='').strip()
    cursor_model = cp.get('cursor', 'model', fallback='').strip()
    try:
        cursor_timeout = cp.getint('cursor', 'timeout_seconds', fallback=180)
    except Exception:
        cursor_timeout = 180
    try:
        cursor_poll = cp.getint('cursor', 'poll_seconds', fallback=3)
    except Exception:
        cursor_poll = 3
    prefix = cp.get('reply', 'prefix', fallback='【自动回复】').strip()
    groups = _split_names(cp.get('sessions', 'group', fallback='') if cp.has_section('sessions') else '')
    privates = _split_names(cp.get('sessions', 'private', fallback='') if cp.has_section('sessions') else '')
    sessions = []
    for name in groups:
        sessions.append({'name': name, 'kind': 'group'})
    for name in privates:
        if any(s['name'] == name for s in sessions):
            continue
        sessions.append({'name': name, 'kind': 'private'})
    if not sessions and chat:
        sessions.append({'name': chat, 'kind': 'group'})
    return {
        'chat': chat,
        'sessions': sessions,
        'names': names,
        'needles': mention_needles(names),
        'interval': interval,
        'start': start,
        'end': end,
        'cursor_base': cursor_base,
        'cursor_key': cursor_key,
        'cursor_model': cursor_model,
        'cursor_timeout': cursor_timeout,
        'cursor_poll': cursor_poll,
        'prefix': prefix,
    }


def mention_needles(names):
    needles = []
    for name in names:
        variants = {
            name,
            name.replace('（', '(').replace('）', ')'),
            name.replace('(', '（').replace(')', '）'),
        }
        for v in variants:
            needle = v if v.startswith('@') else '@' + v
            if needle not in needles:
                needles.append(needle)
    needles.sort(key=len, reverse=True)
    return needles


def load_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def find_hwnd():
    found = []

    def cb(h, _):
        try:
            if win32gui.GetWindowText(h) == '微信' and 'Qt515' in win32gui.GetClassName(h):
                found.append(h)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    visible = [h for h in found if win32gui.IsWindowVisible(h)]
    if visible:
        return visible[0]
    return found[0] if found else None


def find_detached_hwnd(session_name):
    """Independent chat window: the window title is the session name."""
    if not session_name or session_name == '微信':
        return None
    found = []

    def cb(h, _):
        try:
            cls = win32gui.GetClassName(h)
            if win32gui.GetWindowText(h) == session_name and 'Qt515' in cls and 'QWindowIcon' in cls:
                found.append(h)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    visible = [h for h in found if win32gui.IsWindowVisible(h)]
    if visible:
        return visible[0]
    return None


def get_uia():
    return comtypes.client.CreateObject(
        '{ff48dba4-60ef-4201-aa87-54103eef594e}', interface=UIA.IUIAutomation
    )


def aid(root, uia, a):
    return root.FindFirst(
        UIA.TreeScope_Descendants,
        uia.CreatePropertyCondition(UIA.UIA_AutomationIdPropertyId, a),
    )


def title_of(root, uia):
    field = aid(root, uia, 'chat_input_field')
    try:
        return field.CurrentName if field else None
    except Exception:
        return None


def read_bubbles(hwnd):
    AccessibilityGate._hot_activate_accessibility(hwnd, verify=True, max_candidates=8)
    user32.SendMessageW(hwnd, 0x003D, 0, OBJID_CLIENT)
    time.sleep(0.15)
    uia = get_uia()
    root = uia.ElementFromHandle(hwnd)
    title = title_of(root, uia)
    arr = root.FindAll(
        UIA.TreeScope_Descendants,
        uia.CreatePropertyCondition(
            UIA.UIA_AutomationIdPropertyId,
            'chat_message_list.qt_scrollarea_viewport.chat_bubble_item_view',
        ),
    )
    texts = []
    for i in range(arr.Length):
        el = arr.GetElement(i)
        try:
            texts.append(el.CurrentName or '')
        except Exception:
            texts.append('')
    return title, texts




def _element_rect(el):
    try:
        r = el.CurrentBoundingRectangle
        return r.left, r.top, r.right, r.bottom
    except Exception:
        return None


def read_timeline(hwnd):
    """Visible chat list in top-to-bottom order, including time separators."""
    AccessibilityGate._hot_activate_accessibility(hwnd, verify=True, max_candidates=8)
    user32.SendMessageW(hwnd, 0x003D, 0, OBJID_CLIENT)
    time.sleep(0.15)
    uia = get_uia()
    root = uia.ElementFromHandle(hwnd)
    title = title_of(root, uia)
    list_box = None
    msg_list = aid(root, uia, 'chat_message_list')
    if msg_list:
        list_box = _element_rect(msg_list)
    arr = root.FindAll(UIA.TreeScope_Descendants, uia.CreateTrueCondition())
    rows = []
    for i in range(arr.Length):
        el = arr.GetElement(i)
        try:
            control_type = el.CurrentControlType
        except Exception:
            continue
        if control_type != 50007:
            continue
        box = _element_rect(el)
        if list_box and box:
            if box[3] < list_box[1] or box[1] > list_box[3]:
                continue
        try:
            name = el.CurrentName or ''
        except Exception:
            name = ''
        try:
            auto = el.CurrentAutomationId or ''
        except Exception:
            auto = ''
        kind = 'b' if 'chat_bubble_item_view' in auto else 'm'
        top = box[1] if box else 0
        rows.append((top, kind, name))
    rows.sort(key=lambda row: row[0])
    items = [[kind, name] for _top, kind, name in rows]
    return title, items


def appended_tail(prev, cur):
    """New items are the bottom suffix after the longest suffix-of-prev == prefix-of-cur overlap.

    Returns (tail, aligned). aligned is False when the two snapshots do not overlap,
    so the caller should not treat the whole visible list as new.
    """
    if prev is None:
        return [], False
    prev = [list(x) for x in prev]
    cur = [list(x) for x in cur]
    max_k = min(len(prev), len(cur))
    for k in range(max_k, 0, -1):
        if prev[len(prev) - k:] == cur[:k]:
            return cur[k:], True
    if prev == cur:
        return [], True
    return [], False


_TIME_RE = re.compile(
    r'^(?:(?P<rel>昨天|前天)|(?P<week>星期[一二三四五六日天]))?\s*(?P<h>\d{1,2}):(?P<m>\d{2})$'
)
_MD_RE = re.compile(
    r'^(?:(?P<y>\d{4})年)?(?P<mo>\d{1,2})月(?P<d>\d{1,2})日\s*(?P<h>\d{1,2}):(?P<m>\d{2})$'
)
_WEEK = {
    '星期一': 0, '星期二': 1, '星期三': 2, '星期四': 3,
    '星期五': 4, '星期六': 5, '星期日': 6, '星期天': 6,
}


def parse_mark_time(text, now=None):
    now = now or datetime.datetime.now()
    s = (text or '').strip()
    m = _MD_RE.match(s)
    if m:
        year = int(m.group('y') or now.year)
        try:
            return datetime.datetime(year, int(m.group('mo')), int(m.group('d')), int(m.group('h')), int(m.group('m')))
        except ValueError:
            return None
    m = _TIME_RE.match(s)
    if not m:
        return None
    try:
        base = now.replace(hour=int(m.group('h')), minute=int(m.group('m')), second=0, microsecond=0)
    except ValueError:
        return None
    if m.group('rel') == '昨天':
        base -= datetime.timedelta(days=1)
    elif m.group('rel') == '前天':
        base -= datetime.timedelta(days=2)
    elif m.group('week'):
        target = _WEEK.get(m.group('week'))
        if target is None:
            return None
        delta = (now.weekday() - target) % 7
        if delta == 0:
            delta = 7
        base -= datetime.timedelta(days=delta)
    return base


def newer_by_time(items, last_scan):
    """If snapshots do not overlap, take bubbles after a time label later than the previous scan."""
    if not last_scan:
        return []
    scan_dt = datetime.datetime.fromtimestamp(float(last_scan))
    start = None
    for i, item in enumerate(items):
        kind, text = item[0], item[1]
        if kind != 'm':
            continue
        dt = parse_mark_time(text, scan_dt)
        if dt and dt > scan_dt:
            start = i
            break
    if start is None:
        return []
    return items[start + 1:]


def is_at(text, needles):
    return any(n in text for n in needles)


def strip_at(text, needles):
    out = text or ''
    for n in needles:
        out = out.replace(n, ' ')
    return out


def has_question(text, needles):
    body = strip_at(text, needles)
    for ch in ['\u2005', '\u200b', '\xa0', '@', ' ', '\t', '\r', '\n', '，', ',', '。', '.', '、', '!', '！', '?', '？', ':', '：', ';', '；', '（', '）', '(', ')']:
        body = body.replace(ch, '')
    return len(body) >= 1


def fingerprint(text):
    return hashlib.sha1(text.encode('utf-8')).hexdigest()


def _cursor_http(cfg, method, path, payload=None):
    key = cfg.get('cursor_key') or ''
    base = (cfg.get('cursor_base') or 'https://api.cursor.com').rstrip('/')
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(base + path, data=data, method=method)
    token = base64.b64encode((key + ':').encode('utf-8')).decode('ascii')
    req.add_header('Authorization', 'Basic ' + token)
    req.add_header('Content-Type', 'application/json')
    req.add_header('User-Agent', 'Mozilla/5.0')
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read().decode('utf-8', 'replace')
    except Exception as e:
        if hasattr(e, 'code'):
            err = e.read().decode('utf-8', 'replace') if hasattr(e, 'read') else ''
            return e.code, err
        return None, type(e).__name__ + ' ' + str(e)[:300]



def _agent_map():
    data = load_json(AGENT_PATH, {})
    if not isinstance(data, dict):
        return {}
    agents = data.get('agents')
    if isinstance(agents, dict):
        return dict(agents)
    return {}


def load_agent_id(session_name):
    return (_agent_map().get(session_name) or '').strip()


def save_agent_id(session_name, agent_id):
    if not session_name or not agent_id:
        return
    agents = _agent_map()
    agents[session_name] = agent_id
    save_json(AGENT_PATH, {'agents': agents})


def _parse_json(body):
    try:
        return json.loads(body)
    except Exception:
        return None


def _poll_cursor_run(cfg, agent_id, run_id, prefix):
    deadline = time.time() + int(cfg.get('cursor_timeout') or 180)
    poll = max(2, int(cfg.get('cursor_poll') or 3))
    while time.time() < deadline:
        st, b = _cursor_http(cfg, 'GET', '/v1/agents/%s/runs/%s' % (agent_id, run_id))
        info = _parse_json(b)
        if not isinstance(info, dict):
            log('cursor poll bad body http=%s' % st)
            return None
        run_status = info.get('status')
        if run_status in ('FINISHED', 'ERROR', 'CANCELLED', 'EXPIRED'):
            result = info.get('result')
            log('cursor run %s' % run_status)
            if run_status != 'FINISHED' or not isinstance(result, str) or not result.strip():
                return None
            reply = result.strip()
            for ch in ('\r', '\n', '\u2028', '\u2029'):
                reply = reply.replace(ch, '')
            reply = reply.strip()
            if not reply.startswith(prefix):
                reply = prefix + reply
            return reply
        time.sleep(poll)
    log('cursor timeout')
    return None


def cursor_reply(cfg, mention_text, session_name, kind='group'):
    key = cfg.get('cursor_key') or ''
    if not key:
        log('NO_CURSOR_KEY')
        return None
    prefix = cfg.get('prefix') or '【自动回复】'
    if kind == 'private':
        prompt = (
            '你在微信一对一聊天里回复对方刚发来的消息。结合你和对方之前的对话来回答下面这条当前消息。'
            '需要查资料时可以调用工具上网查。不要修改文件，不要写代码。'
            '只输出要发回的回复正文，使用中文，正常回复即可。'
            '回复最前面必须是' + prefix + '，前缀和正文必须写在同一行，中间不要换行。'
            '不要在回复里写@。\n\n'
            '当前消息：\n' + (mention_text or '')
        )
    else:
        prompt = (
            '你在微信群里回复别人对你的艾特。结合你和对方之前的对话来回答下面这条当前艾特。'
            '不需要记住群里别人之间互相说的话。'
            '需要查资料时可以调用工具上网查。不要修改文件，不要写代码。'
            '只输出要发回群里的回复正文，使用中文，正常回复即可。'
            '回复最前面必须是' + prefix + '，前缀和正文必须写在同一行，中间不要换行。'
            '不要在回复里写@。\n\n'
            '当前艾特：\n' + (mention_text or '')
        )
    payload = {'prompt': {'text': prompt}}
    model = cfg.get('cursor_model') or ''
    if model:
        payload['model'] = {'id': model}

    agent_id = load_agent_id(session_name)
    run_id = None
    if agent_id:
        for attempt in range(6):
            status, body = _cursor_http(cfg, 'POST', '/v1/agents/%s/runs' % agent_id, payload)
            log('cursor followup status %s agent=%s' % (status, agent_id))
            if status == 409:
                time.sleep(3)
                continue
            data = _parse_json(body)
            if status in (200, 201, 202) and isinstance(data, dict):
                run = data.get('run') or {}
                run_id = run.get('id')
                if run_id:
                    break
            if status in (404, 410):
                log('cursor agent gone, create new')
                agent_id = ''
                break
            log('cursor followup failed %s' % (body or '')[:300])
            return None
        if agent_id and not run_id:
            log('cursor followup busy or missing run')
            return None

    if not run_id:
        status, body = _cursor_http(cfg, 'POST', '/v1/agents', payload)
        log('cursor create status %s' % status)
        data = _parse_json(body)
        if not isinstance(data, dict):
            log('cursor create bad body %s' % (body or '')[:300])
            return None
        agent = data.get('agent') or {}
        run = data.get('run') or {}
        agent_id = agent.get('id')
        run_id = run.get('id') or agent.get('latestRunId')
        if not agent_id or not run_id:
            log('cursor create missing id %s' % (body or '')[:300])
            return None
        save_agent_id(session_name, agent_id)
        log('cursor agent saved %s' % agent_id)

    return _poll_cursor_run(cfg, agent_id, run_id, prefix)


def in_work_hours(cfg, now=None):
    now = now or time.localtime()
    mins = now.tm_hour * 60 + now.tm_min
    start = cfg['start'][0] * 60 + cfg['start'][1]
    end = cfg['end'][0] * 60 + cfg['end'][1]
    return start <= mins < end


def is_own_reply(text, prefix):
    body = (text or '').lstrip()
    prefixes = []
    for p in ((prefix or '【自动回复】').strip(), '【自动回复】'):
        if p and p not in prefixes:
            prefixes.append(p)
    return any(body.startswith(p) for p in prefixes)


def has_private_text(text):
    body = text or ''
    for ch in ['\u2005', '\u200b', '\xa0', ' ', '\t', '\r', '\n']:
        body = body.replace(ch, '')
    if not body:
        return False
    if body in ('动画表情',):
        return False
    return True


def private_media_kind(text):
    """Return 图片/视频/文件 for a media bubble, else None.

    Observed bubbles:
      图片
      视频 下载0:22
      文件 | config.goos | 114B | 微信电脑版
    A normal sentence that merely mentions 文件 is not a file bubble.
    """
    body = text or ''
    for ch in ['\u2005', '\u200b', '\xa0']:
        body = body.replace(ch, '')
    body = body.replace('\r', '\n').strip()
    if not body:
        return None
    first = body.split('\n', 1)[0].strip()
    compact = ''.join(body.split())
    if compact in ('图片', '[图片]'):
        return '图片'
    if re.match(r'^\[?视频\]?(?:\s*下载|\s*\d{1,2}:\d{2}|\s*$)', first):
        return '视频'
    if first in ('文件', '[文件]') or re.match(r'^\[?文件\]?\s*\|', first):
        return '文件'
    return None


def ensure_chat_states(state):
    if not isinstance(state, dict):
        state = {}
    chats = state.get('chats')
    if isinstance(chats, dict):
        return {'chats': chats}
    return {'chats': {}}


def tick(state, cfg):
    state = ensure_chat_states(state)
    chats = state['chats']
    sessions = cfg.get('sessions') or []
    if not sessions:
        log('no sessions configured')
        return state
    for sess in sessions:
        name = sess.get('name') or ''
        kind = sess.get('kind') or 'group'
        if not name:
            continue
        hwnd = find_detached_hwnd(name)
        if not hwnd:
            log('no independent window title=%s' % name)
            continue
        _input_name, items = read_timeline(hwnd)
        cs = chats.get(name) if isinstance(chats.get(name), dict) else {}
        priming = not cs.get('primed')
        has_snapshot = isinstance(cs.get('last_items'), list)
        prev = cs.get('last_items') if has_snapshot else None
        bubble_n = sum(1 for item in items if item and item[0] == 'b')
        if not items and isinstance(prev, list) and prev:
            log('empty timeline, keep previous snapshot %s' % name)
            continue
        tail, aligned = appended_tail(prev, items)
        baseline = priming or not has_snapshot
        if baseline:
            new_items = []
        elif aligned:
            new_items = tail
        else:
            new_items = newer_by_time(items, cs.get('last_scan'))
            if not new_items:
                log('resync %s no overlap timeline=%d' % (name, len(items)))
        new_hits = []
        for item in new_items:
            if not item or item[0] != 'b':
                continue
            text = item[1] or ''
            if not text:
                continue
            if kind == 'group':
                if not is_at(text, cfg['needles']) or not has_question(text, cfg['needles']):
                    continue
            else:
                if is_own_reply(text, cfg.get('prefix')):
                    continue
                if not has_private_text(text):
                    continue
            new_hits.append(text)
        chats[name] = {
            'primed': True,
            'last_items': items,
            'last_scan': time.time(),
            'kind': kind,
            'last_n': bubble_n,
        }
        if baseline:
            log('primed %s kind=%s bubbles=%d' % (name, kind, bubble_n))
            continue
        for text in new_hits:
            log('HIT %s %s %s' % (kind, name, text[:200].replace('\n', ' | ')))
            media = private_media_kind(text) if kind == 'private' else None
            if media:
                prefix = (cfg.get('prefix') or '【自动回复】').strip()
                reply = prefix + '不支持图片，视频，文件'
                log('media unsupported %s, skip cursor' % media)
            else:
                reply = cursor_reply(cfg, text, name, kind)
            if not reply:
                log('cursor reply empty, skip send')
                continue
            log('cursor reply %s' % reply[:200].replace('\n', ' | '))
            code = send(name, reply, hwnd)
            log('send code=%s' % code)
        if not new_hits:
            log('ok %s kind=%s bubbles=%d iconic=%s' % (
                name, kind, bubble_n, win32gui.IsIconic(hwnd)))
    state['chats'] = chats
    return state


def watch_loop():
    cfg = load_config()
    sess_desc = ','.join('%s:%s' % (s.get('kind'), s.get('name')) for s in (cfg.get('sessions') or []))
    log('watch start interval=%ss sessions=%s at=%s hours=%02d:%02d-%02d:%02d' % (
        cfg['interval'], sess_desc, ','.join(cfg['names']),
        cfg['start'][0], cfg['start'][1], cfg['end'][0], cfg['end'][1]))
    last_off_log = 0
    while True:
        cfg = load_config()
        if not in_work_hours(cfg):
            if time.time() - last_off_log > 600:
                log('off hours, sleeping (work %02d:%02d-%02d:%02d local)' % (
                    cfg['start'][0], cfg['start'][1], cfg['end'][0], cfg['end'][1]))
                last_off_log = time.time()
            time.sleep(cfg['interval'])
            continue
        state = load_json(STATE_PATH, {})
        try:
            state = tick(state, cfg)
            save_json(STATE_PATH, state)
        except Exception as e:
            log('tick error %s' % e)
        time.sleep(cfg['interval'])


def uia_value(el):
    try:
        return el.GetCurrentPattern(UIA.UIA_ValuePatternId).QueryInterface(
            UIA.IUIAutomationValuePattern
        ).CurrentValue or ''
    except Exception:
        return ''


def set_value(el, text):
    el.GetCurrentPattern(UIA.UIA_ValuePatternId).QueryInterface(
        UIA.IUIAutomationValuePattern
    ).SetValue(text)


def ensure_tree(hwnd, tries=5):
    for i in range(tries):
        AccessibilityGate._hot_activate_accessibility(hwnd, verify=True, max_candidates=8)
        user32.SendMessageW(hwnd, 0x003D, 0, OBJID_CLIENT)
        time.sleep(0.2)
        uia = get_uia()
        root = uia.ElementFromHandle(hwnd)
        try:
            n = root.FindAll(UIA.TreeScope_Descendants, uia.CreateTrueCondition()).Length
        except Exception:
            n = 0
        if n > 10:
            return uia, root
    uia = get_uia()
    return uia, uia.ElementFromHandle(hwnd)


def find_send_button(root, uia):
    arr = root.FindAll(UIA.TreeScope_Descendants, uia.CreateTrueCondition())
    outline = None
    any_send = None
    for i in range(arr.Length):
        el = arr.GetElement(i)
        try:
            if (el.CurrentName or '') != '发送':
                continue
            any_send = el
            if 'Outline' in (el.CurrentClassName or ''):
                outline = el
                break
        except Exception:
            pass
    return outline or any_send


def submit(hwnd, uia, root, inp):
    send_btn = find_send_button(root, uia)
    if send_btn is not None:
        try:
            send_btn.GetCurrentPattern(UIA.UIA_InvokePatternId).QueryInterface(
                UIA.IUIAutomationInvokePattern
            ).Invoke()
        except Exception:
            pass
        time.sleep(0.35)
        root = uia.ElementFromHandle(hwnd)
        inp = aid(root, uia, 'chat_input_field')
    if uia_value(inp):
        user32.PostMessageW(hwnd, win32con.WM_KEYDOWN, win32con.VK_RETURN, 0)
        user32.PostMessageW(hwnd, win32con.WM_KEYUP, win32con.VK_RETURN, 0)
        time.sleep(0.45)
        root = uia.ElementFromHandle(hwnd)
    return root


def verify_sent(root, uia, needle):
    arr = root.FindAll(
        UIA.TreeScope_Descendants,
        uia.CreatePropertyCondition(
            UIA.UIA_AutomationIdPropertyId,
            'chat_message_list.qt_scrollarea_viewport.chat_bubble_item_view',
        ),
    )
    for i in range(arr.Length):
        el = arr.GetElement(i)
        try:
            n = el.CurrentName or ''
            if needle in n:
                return True
        except Exception:
            pass
    return False


def send(target, msg, hwnd=None):
    if hwnd is None:
        hwnd = find_detached_hwnd(target)
    if not hwnd:
        print('RESULT FAIL no independent window', target)
        return 2
    try:
        wtitle = win32gui.GetWindowText(hwnd)
    except Exception:
        wtitle = ''
    print('window', wtitle)
    if wtitle != target:
        print('ABORT window title', wtitle, 'need', target)
        return 4
    uia, root = ensure_tree(hwnd)
    inp = aid(root, uia, 'chat_input_field')
    if not inp:
        print('RESULT FAIL no input')
        return 3
    set_value(inp, '')
    time.sleep(0.08)
    set_value(inp, msg)
    root = submit(hwnd, uia, root, inp)
    ok = verify_sent(root, uia, msg[:40])
    print('RESULT', 'OK' if ok else 'FAIL', msg)
    print('NO_SHOWWINDOW')
    return 0 if ok else 1


def dump_bubbles():
    hwnd = find_hwnd()
    if not hwnd:
        print('NO_HWND')
        return 2
    title, texts = read_bubbles(hwnd)
    print('title', title)
    print('bubbles', len(texts))
    for i, name in enumerate(texts[-25:]):
        print('---', i)
        print(repr(name[:500]))
    return 0


def main(argv):
    if len(argv) < 2 or argv[1] in ('-h', '--help'):
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == 'watch':
        watch_loop()
        return 0
    if cmd == 'bubbles':
        return dump_bubbles()
    if cmd == 'send':
        if len(argv) < 4:
            print('usage: python wechat_bot.py send <会话名> <回复内容>')
            return 2
        return send(argv[2], ' '.join(argv[3:]))
    print(__doc__)
    return 2


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
