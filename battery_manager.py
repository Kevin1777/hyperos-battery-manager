"""HyperOS application battery settings through the system's visible UI."""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'data'
PLAN = DATA / 'battery-plan.json'
COMPONENT = 'com.miui.securitycenter/com.miui.powercenter.legacypowerrank.PowerDetailActivity'
TITLES = ['无限制', '智能限制后台运行（推荐）', '后台运行超过10分钟后关闭', '禁止后台运行']
SHORT = ['无限制', '智能限制', '后台超过10分钟关闭', '禁止后台运行']


class DeviceLockedError(RuntimeError):
    pass


def blue_tick_score(image):
    pixels = image.convert('RGB').tobytes()
    return sum(1 for r,g,b in zip(pixels[0::3],pixels[1::3],pixels[2::3])
               if b > 150 and g > 75 and b > r + 65 and b > g + 25 and r < 150)


class BatteryDevice:
    def __init__(self, serial=None):
        adb = shutil.which('adb')
        if not adb:
            raise RuntimeError('未找到 adb，请检查 platform-tools。')
        self.prefix = [adb]
        if not serial:
            devices = subprocess.check_output([adb, 'devices'], text=True)
            ids = re.findall(r'^(\S+)\s+device$', devices, re.M)
            if len(ids) != 1:
                raise RuntimeError('请连接并授权一台手机，或使用 --serial 指定设备。')
            serial = ids[0]
        self.serial = serial
        self.prefix += ['-s', serial]
        self.uid_cache = {}

    def run(self, *args, binary=False, timeout=35):
        p = subprocess.run(self.prefix + list(map(str, args)), capture_output=True,
                           timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if p.returncode:
            raise RuntimeError(p.stderr.decode('utf-8', 'replace').strip() or 'ADB 执行失败')
        return p.stdout if binary else p.stdout.decode('utf-8', 'replace')

    def uid(self, pkg, user):
        if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', pkg):
            raise ValueError('包名格式无效')
        if user not in self.uid_cache:
            text = self.run('shell', 'cmd', 'package', 'list', 'packages', '-U', '--user', user)
            self.uid_cache[user] = dict((p, int(u)) for p, u in
                                       re.findall(r'package:(\S+) uid:(\d+)', text))
        if pkg not in self.uid_cache[user]:
            raise RuntimeError(f'用户 {user} 没有安装 {pkg}')
        return self.uid_cache[user][pkg]

    def list_apps(self):
        text = self.run('shell', 'cmd', 'package', 'list', 'packages', '-3', '-U', '--user', 0)
        packages = re.findall(r'^package:(\S+) uid:(\d+)\s*$', text, re.M)
        if not packages:
            raise RuntimeError('未读取到应用列表，请检查设备连接与 ADB 授权。')
        self.uid_cache[0] = dict((p, int(uid)) for p, uid in packages)
        return [{'name':pkg, 'package':pkg, 'user':0, 'tier':1,
                 'reason':'尚未分类。默认建议智能限制，可按用途调整。',
                 'leave_unchanged':False} for pkg in sorted(self.uid_cache[0])]

    def open(self, pkg, user=0):
        self.last_name = None
        uid = self.uid(pkg, user)
        # A main-user activity receives UserId for the selected profile.
        # Extras and profile behavior were checked against this device's APK.
        out = self.run('shell', 'am', 'start', '-W', '-f', '0x14000000', '-n', COMPONENT,
                       '--es', 'package_name', pkg, '--ei', 'uid', uid,
                       '--ei', 'UserId', user, '--ez', 'showMenus', 'false')
        if 'Error' in out or 'Exception' in out:
            raise RuntimeError(out.strip())
        time.sleep(0.6)

    def state(self):
        self.run('shell', 'rm', '-f', '/data/local/tmp/codex-battery-ui.xml')
        self.run('shell', 'uiautomator', 'dump', '--compressed', '/data/local/tmp/codex-battery-ui.xml', timeout=15)
        text = self.run('shell', 'cat', '/data/local/tmp/codex-battery-ui.xml')
        root = ET.fromstring(text[text.index('<?xml'):])
        nodes = list(root.iter('node'))
        header = next((n.get('text') for n in nodes
                       if n.get('resource-id') == 'com.miui.securitycenter:id/title'), '')
        self.last_name = header
        options = {}
        for n in nodes:
            if n.get('class') != 'android.widget.RadioButton':
                continue
            label = n.get('content-desc', '').strip()
            for tier, title in enumerate(TITLES):
                if label.startswith(title):
                    coords = tuple(map(int, re.findall(r'\d+', n.get('bounds', ''))))
                    if len(coords) == 4:
                        options[tier] = (coords, n.get('checked') == 'true')
        if not all(t in options for t in (0, 1)):
            raise RuntimeError('当前页面未识别到省电选项，可能是该应用无此入口、页面未加载或屏幕锁定。')
        checked = [tier for tier, (_, flag) in options.items() if flag]
        # This HyperOS version exposes checked=false for every option.
        # Read the visible blue tick when accessibility omits the selection.
        if len(checked) != 1:
            png = self.run('exec-out', 'screencap', '-p', binary=True)
            im = Image.open(io.BytesIO(png)).convert('RGB')
            scores = {}
            for tier, (bounds, _) in options.items():
                x1, y1, x2, y2 = bounds
                crop = im.crop((max(x1, int(im.width * .85)), y1, min(x2, im.width), min(y2, im.height)))
                scores[tier] = blue_tick_score(crop)
            checked = [t for t, count in scores.items() if count >= 20]
        if len(checked) != 1:
            raise RuntimeError('无法可靠读取当前档位，已停止。手机需使用可识别的系统配色。')
        return {'tier': checked[0], 'name': header, 'options': options}

    def read(self, pkg, user=0):
        policy = self.run('shell', 'dumpsys', 'window', 'policy')
        if re.search(r'\bshowing=true\b', policy) and re.search(r'\binputRestricted=true\b', policy):
            raise DeviceLockedError('手机已锁屏，核验暂停，解锁后可继续。')
        self.open(pkg, user)
        return self.state()

    def set(self, pkg, user, tier, before=None):
        if tier not in (0, 1, 2):
            raise RuntimeError('批量设置仅支持前三档。')
        if user != 0:
            raise RuntimeError('分身的独立写入行为尚未验证，暂不批量写入。')
        state = before if before is not None else self.read(pkg, user)
        if tier == state['tier']:
            return state
        if tier not in state['options']:
            raise RuntimeError('该应用未提供目标档位')
        bounds = state['options'][tier][0]
        self.run('shell', 'input', 'tap', (bounds[0]+bounds[2])//2, (bounds[1]+bounds[3])//2)
        time.sleep(.5)
        # Re-enter so a transient tick cannot be mistaken for a saved setting.
        self.run('shell', 'input', 'keyevent', '4')
        actual = self.read(pkg, user)
        if actual['tier'] != tier:
            raise RuntimeError(f'重新打开后仍是{SHORT[actual["tier"]]}，未验证成功')
        return actual


def append_log(path, data):
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(data, ensure_ascii=False) + '\n')
        f.flush()


def apply_rows(device, rows, report=print, stop=None, on_result=None):
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    log = ROOT / 'data/logs' / ('changes-' + stamp + '.jsonl')
    log.parent.mkdir(parents=True, exist_ok=True)
    request = {'serial': device.serial, 'apps': rows, 'log': str(log)}
    request_path = log.with_name('request-' + stamp + '.json')
    request_path.write_text(json.dumps(request, ensure_ascii=False, indent=2), encoding='utf-8')
    (log.parent / 'last-request.json').write_text(json.dumps(request, ensure_ascii=False, indent=2), encoding='utf-8')
    results = []
    def save_summary():
        done = {(r['package'], r['user']) for r in results}
        pending = [r for r in rows if (r['package'], int(r.get('user', 0))) not in done]
        summary = {'log': str(log), 'request': str(request_path), 'results': results, 'pending': pending,
                   'verified': sum(r['status'] == 'verified' for r in results),
                   'failed': sum(r['status'] == 'failed' for r in results)}
        log.with_suffix('.summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
        return summary
    for i, row in enumerate(rows, 1):
        if stop and stop.is_set():
            report('已停止。已完成的更改保留，可从记录恢复。')
            break
        pkg, user, tier = row['package'], int(row.get('user', 0)), int(row['tier'])
        report(f'{i}/{len(rows)}　{row["name"]} → {SHORT[tier]}')
        record = {'time': dt.datetime.now().isoformat(), 'serial': device.serial,
                  'package': pkg, 'user': user, 'name': row['name'],
                  'after': tier, 'status': 'started'}
        append_log(log, record)
        for attempt in (1, 2):
            try:
                if tier not in (0, 1, 2):
                    raise RuntimeError('批量设置仅支持前三档。')
                state = device.read(pkg, user)
                if 'before' not in record:
                    record['name'] = state['name'] or row['name']
                    record['before'] = state['tier']
                    append_log(log, {**record, 'status': 'before'})
                device.set(pkg, user, tier, before=state)
                result = {**record, 'status': 'verified', 'attempts': attempt}
                append_log(log, result)
                results.append(result)
                report(f'已重新打开验证　{row["name"]}　{SHORT[tier]}')
                break
            except DeviceLockedError as e:
                item = {**record, 'status':'blocked', 'error':str(e)}
                append_log(log, item)
                if on_result:
                    on_result(item)
                save_summary()
                report(str(e)+' 批次记录保存于 '+str(log))
                return log
            except Exception as e:
                if attempt == 1 and not (stop and stop.is_set()):
                    report(f'重试一次　{row["name"]}　{e}')
                    continue
                result = {**record, 'status': 'failed', 'attempts': attempt, 'error': str(e)}
                append_log(log, result)
                results.append(result)
                report(f'跳过并继续　{row["name"]}　{e}')
                break
        if on_result:
            on_result(results[-1])
        save_summary()
    summary = save_summary()
    report(f'本批已验证 {summary["verified"]} 项，失败 {summary["failed"]} 项，未处理 {len(summary["pending"])} 项。')
    for item in results:
        if item['status'] == 'failed':
            report(f'未完成　{item["name"]}　{item["error"]}')
    report('记录保存于 ' + str(log))
    return log


def restore_rows(path, serial):
    records = [json.loads(l) for l in Path(path).read_text(encoding='utf-8').splitlines() if l.strip()]
    originals = {}
    for r in records:
        if r['serial'] != serial:
            raise RuntimeError('恢复记录属于另一台设备')
        if 'before' not in r:
            continue
        key = (r['package'], int(r['user']))
        if key not in originals:
            if r['before'] == 3:
                raise RuntimeError('原值含禁止后台运行，需要在系统页面手动确认恢复。')
            originals[key] = {**r, 'tier': r['before']}
    return list(reversed(list(originals.values())))


def remaining_request(path, serial=None):
    request = json.loads(Path(path).read_text(encoding='utf-8'))
    if serial and request.get('serial') and request['serial'] != serial:
        raise RuntimeError('续跑记录属于另一台设备。')
    verified = set(request.get('previously_verified', []))
    verified_keys = set()
    if request.get('log') and Path(request['log']).exists():
        for line in Path(request['log']).read_text(encoding='utf-8').splitlines():
            item = json.loads(line)
            if item['status'] == 'verified':
                verified_keys.add((item['package'], int(item['user']), int(item['after'])))
    return [r for r in request['apps'] if r['package'] not in verified
            and (r['package'], int(r.get('user', 0)), int(r['tier'])) not in verified_keys]


def audit_rows(device, rows, report=print, stop=None, on_result=None):
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    log = ROOT/'data/logs'/('reads-'+stamp+'.jsonl')
    log.parent.mkdir(parents=True, exist_ok=True)
    report('只读核验开始，共 '+str(len(rows))+' 项。')
    good = bad = 0
    for i, row in enumerate(rows, 1):
        if stop and stop.is_set():
            break
        report(f'{i}/{len(rows)}　读取 {row["name"]}')
        record = {'time':dt.datetime.now().isoformat(), 'serial':device.serial,
                  'package':row['package'], 'user':int(row['user']), 'name':row['name']}
        append_log(log, {**record, 'status':'started'})
        result = None
        for attempt in (1, 2):
            try:
                if record['user'] != 0:
                    raise RuntimeError('分身的独立读取尚未验证，不能用主应用的档位代替。')
                state = device.read(record['package'], record['user'])
                result = {**record, 'time':dt.datetime.now().isoformat(),
                          'name':state['name'] or row['name'], 'status':'read', 'tier':state['tier']}
                good += 1
                report('已读取　'+result['name']+'　'+SHORT[state['tier']])
                break
            except DeviceLockedError as e:
                result = {**record, 'time':dt.datetime.now().isoformat(), 'status':'blocked', 'error':str(e)}
                report(str(e))
                break
            except Exception as e:
                if attempt == 1 and record['user'] == 0 and not (stop and stop.is_set()):
                    report('重试读取　'+row['name']+'　'+str(e))
                    continue
                result = {**record, 'time':dt.datetime.now().isoformat(), 'status':'failed',
                          'name':(getattr(device, 'last_name', None) if record['user'] == 0 else None) or row['name'], 'error':str(e)}
                bad += 1
                report('核验跳过　'+row['name']+'　'+str(e))
                break
        append_log(log, result)
        if on_result:
            on_result(result)
        if result['status'] == 'blocked':
            break
    report(f'只读核验结束，读取成功 {good} 项，未确认 {bad} 项，未处理 {len(rows)-good-bad} 项。记录保存于 {log}')
    return log


def failed_observation(item):
    error = item.get('error', '')
    if '分身的独立' in error:
        result = '分身独立核验未支持'
    elif '未识别到系统省电策略页面' in error or '当前页面未识别到省电选项' in error:
        result = '未识别到档位'
    else:
        result = '读取或验证失败'
    return {**item, 'tier':None, 'result':result}


def load_observations(serial=None):
    observations = {}
    last_request = ROOT / 'data/logs' / 'last-request.json'
    if serial is None and last_request.exists():
        serial = json.loads(last_request.read_text(encoding='utf-8')).get('serial')
    sources = list((ROOT / 'data/logs').glob('changes-*.jsonl'))
    sources += list((ROOT / 'data/logs').glob('reads-*.jsonl'))
    cache = ROOT / 'data/logs' / 'observed-state.json'
    records = []
    if cache.exists():
        records.extend(json.loads(cache.read_text(encoding='utf-8')))
    for path in sources:
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    for item in sorted(records, key=lambda r:r.get('time', '')):
        if serial and item.get('serial') != serial:
            continue
        key = (item['package'], int(item['user']))
        status = item['status']
        if status == 'verified':
            observations[key] = {**item, 'tier': item['after'], 'result': '已验证'}
        elif status == 'read':
            observations[key] = {**item, 'result': '已读取'}
        elif status == 'failed':
            observations[key] = failed_observation(item)
        elif status == 'before':
            observations[key] = {**item, 'tier': None, 'result': '修改未验证'}
        elif status == 'blocked':
            observations[key] = {**item, 'tier': None, 'result': '等待解锁核验'}
    return observations


def row_sort_key(row, observations, column):
    observed = observations.get((row['package'], int(row['user'])), {})
    name = (row['name'].casefold(), row['package'], int(row['user']))
    if column == 'tier':
        return (row['tier'], *name)
    if column == 'actual':
        tier = observed.get('tier')
        return (-1 if tier is None else tier, *name)
    if column == 'result':
        rank = {'读取或验证失败': 0, '未识别到档位':0, '分身独立核验未支持':0,
                '等待解锁核验': 1, '修改未验证': 2, '未读取': 3, '已读取': 4, '已验证': 5}
        return (rank.get(observed.get('result', '未读取'), 2), *name)
    if column == 'note':
        return (row['reason'], *name)
    return name


def gui(check=False, resume_request=None, serial=None):
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
    saved = json.loads(PLAN.read_text(encoding='utf-8')) if PLAN.exists() else {'apps':[]}
    rows = saved['apps']
    catalog_serial = saved.get('serial')
    if check and not rows:
        rows = [{'name':name, 'package':'org.example.'+suffix, 'user':0, 'tier':tier,
                 'reason':'界面自检示例', 'leave_unchanged':False}
                for name,suffix,tier in [('示例聊天','chat',0),('示例导航','maps',0),('示例笔记','notes',1)]]
    window = tk.Tk()
    if check:
        window.withdraw()
    window.title('HyperOS 应用省电管理')
    window.geometry('1280x800')
    status = tk.StringVar(value='连接并解锁手机后，先点击“加载手机应用”。读取档位后会补全应用名称。')
    search = tk.StringVar()
    target = tk.StringVar(value=SHORT[2])
    stop = threading.Event()
    events = queue.Queue()
    busy = False
    observations = load_observations(serial or catalog_serial)
    sort_column, sort_reverse = 'actual', False
    counts = tk.StringVar()
    bar = ttk.Frame(window, padding=12)
    bar.pack(fill='x')
    ttk.Label(bar, text='搜索').pack(side='left')
    ttk.Entry(bar, textvariable=search, width=28).pack(side='left', padx=8)
    ttk.Label(bar, text='设置为').pack(side='left', padx=(14,5))
    ttk.Combobox(bar, textvariable=target, values=SHORT[:3], state='readonly', width=22).pack(side='left')
    ttk.Label(bar, textvariable=counts).pack(side='right')
    ttk.Label(window, text='点击表头切换升序／降序。已确认档位来自上次读取或验证记录，可用“读取所选现状”更新。', padding=(12,0,12,8)).pack(fill='x')
    table_frame = ttk.Frame(window)
    table_frame.pack(fill='both', expand=True, padx=12)
    table = ttk.Treeview(table_frame, columns=('name','tier','actual','result','note'), show='headings', selectmode='extended')
    headers = {'name':'应用', 'tier':'建议档位', 'actual':'已确认档位', 'result':'检查结果', 'note':'说明'}
    for col, width in [('name',180),('tier',185),('actual',185),('result',130),('note',480)]:
        table.column(col,width=width, minwidth=100, stretch=(col=='note'))
    vertical = ttk.Scrollbar(table_frame, orient='vertical', command=table.yview)
    horizontal = ttk.Scrollbar(table_frame, orient='horizontal', command=table.xview)
    table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    table.grid(row=0, column=0, sticky='nsew')
    vertical.grid(row=0, column=1, sticky='ns')
    horizontal.grid(row=1, column=0, sticky='ew')
    table_frame.rowconfigure(0, weight=1)
    table_frame.columnconfigure(0, weight=1)
    def values(r):
        item = observations.get((r['package'], int(r['user'])), {})
        tier = item.get('tier')
        actual = SHORT[tier] if tier is not None else ('未读出' if item else '未读取')
        return (r['name'], SHORT[r['tier']], actual, item.get('result', '未读取'), r['reason'])
    def apply_sort():
        ordered = sorted(table.get_children(), key=lambda k:row_sort_key(rows[int(k)], observations, sort_column), reverse=sort_reverse)
        for position, iid in enumerate(ordered):
            table.move(iid, '', position)
        for col, label in headers.items():
            arrow = (' ▼' if sort_reverse else ' ▲') if col == sort_column else ''
            table.heading(col, text=label+arrow, command=lambda c=col:change_sort(c))
    def change_sort(column):
        nonlocal sort_column, sort_reverse
        sort_reverse = not sort_reverse if sort_column == column else False
        sort_column = column
        apply_sort()
    def update_counts():
        known = sum(observations.get((r['package'], int(r['user'])), {}).get('tier') is not None for r in rows)
        unread = sum((r['package'], int(r['user'])) not in observations for r in rows)
        counts.set(f'共 {len(rows)} 项　已确认 {known}　未读取 {unread}　未确认 {len(rows)-known-unread}')
    def refresh(*_):
        selected_ids = set(table.selection())
        table.delete(*table.get_children())
        q = search.get().strip().lower()
        for i,r in enumerate(rows):
            if q and q not in (r['name']+' '+r['package']).lower():
                continue
            table.insert('', 'end', iid=str(i), values=values(r))
        table.selection_set([k for k in table.get_children() if k in selected_ids])
        apply_sort()
        update_counts()
    search.trace_add('write',refresh)
    refresh()
    controls = ttk.Frame(window,padding=12)
    controls.pack(fill='x')
    def run(task, allow_device_change=False):
        nonlocal busy
        if busy:
            return
        busy=True
        stop.clear()
        def worker():
            try:
                device = BatteryDevice(serial)
                if catalog_serial and device.serial != catalog_serial and not allow_device_change:
                    raise RuntimeError('当前设备与已加载的列表不同，请先重新加载手机应用。')
                task(device,lambda s:events.put(s))
            except Exception as e:
                events.put('操作停止　'+str(e))
            finally:
                events.put(None)
        threading.Thread(target=worker,daemon=True).start()
    def selected():
        return [rows[int(k)] for k in table.selection()]
    def load_apps():
        def task(d,report):
            apps = d.list_apps()
            events.put({'kind':'catalog', 'serial':d.serial, 'apps':apps})
            report('已加载 '+str(len(apps))+' 个应用。名称暂显示包名，读取后补全。')
        run(task, allow_device_change=True)
    def read_selected():
        picks=selected()
        if not picks:return
        run(lambda d,report:audit_rows(d,picks,report,stop,on_result=events.put))
    def audit_unknown():
        pending = [r for r in rows if observations.get((r['package'], int(r['user'])), {}).get('tier') is None]
        if not pending:
            status.set('全部应用都已有读取记录。')
            return
        run(lambda d,report:audit_rows(d,pending,report,stop,on_result=events.put))
    def apply_selected():
        picks=selected()
        if not picks:return
        tier=SHORT.index(target.get())
        names='、'.join(r['name'] for r in picks[:6])
        if not messagebox.askokcancel('批量设置',f'将 {len(picks)} 个应用设为“{SHORT[tier]}”。\n{names}\n\n运行期间保持手机解锁，工具会操作系统界面。原档位会记录，可恢复。'):
            return
        run(lambda d,report:apply_rows(d,[{**r,'tier':tier} for r in picks],report,stop,on_result=events.put))
    def select_plan():
        tier=SHORT.index(target.get())
        table.selection_set([k for k in table.get_children() if rows[int(k)]['tier']==tier and not rows[int(k)].get('leave_unchanged')])
    def restore():
        path=filedialog.askopenfilename(initialdir=ROOT/'data/logs',filetypes=[('更改记录','changes-*.jsonl')])
        if not path:return
        if not messagebox.askokcancel('恢复', '将按所选记录恢复原档位。是否继续？'):return
        run(lambda d,report:apply_rows(d,restore_rows(path,d.serial),report,stop,on_result=events.put))
    def resume(path=None):
        path=path or ROOT/'data/logs'/'last-request.json'
        if not Path(path).exists():
            messagebox.showinfo('继续', '没有可续跑的批次记录。')
            return
        pending=remaining_request(path, serial or catalog_serial)
        if not pending:
            status.set('这批应用已经全部验证完成。')
            return
        wanted={(r['package'],r.get('user',0)) for r in pending}
        table.selection_set([str(i) for i,r in enumerate(rows) if (r['package'],r['user']) in wanted])
        if table.selection():
            table.see(table.selection()[0])
        if len({r['tier'] for r in pending})==1:
            target.set(SHORT[pending[0]['tier']])
        run(lambda d,report:apply_rows(d,pending,report,stop,on_result=events.put))
    for i,(label,command) in enumerate([('加载手机应用',load_apps),('选择该档建议应用',select_plan),('读取所选现状',read_selected),('核验所有未确认',audit_unknown),('批量设置所选',apply_selected),('继续上次未完成',resume),('恢复更改记录',restore),('停止',stop.set)]):
        ttk.Button(controls,text=label,command=command).grid(row=i//4,column=i%4,padx=4,pady=3,sticky='ew')
    ttk.Label(window,textvariable=status,wraplength=980,padding=12).pack(fill='x')
    output=tk.Text(window,height=7,state='disabled')
    output.pack(fill='x',padx=12,pady=(0,12))
    def poll():
        nonlocal busy, catalog_serial, observations
        while not events.empty():
            item=events.get()
            if item is None:
                busy=False
                continue
            if isinstance(item, dict):
                if item.get('kind') == 'catalog':
                    previous = {(r['package'], int(r['user'])):r for r in rows} if catalog_serial == item['serial'] else {}
                    rows[:] = [{**r, **previous.get((r['package'], int(r['user'])), {})} for r in item['apps']]
                    catalog_serial = item['serial']
                    observations = load_observations(catalog_serial)
                    for r in rows:
                        name = observations.get((r['package'], int(r['user'])), {}).get('name')
                        if name:
                            r['name'] = name
                    PLAN.parent.mkdir(parents=True,exist_ok=True)
                    PLAN.write_text(json.dumps({'serial':catalog_serial, 'apps':rows},ensure_ascii=False,indent=2),encoding='utf-8')
                    refresh()
                    continue
                key = (item['package'], int(item['user']))
                item = {**item, 'time':dt.datetime.now().isoformat()}
                if item['status'] == 'verified':
                    item.update(tier=item['after'], result='已验证')
                elif item['status'] == 'read':
                    item['result'] = '已读取'
                elif item['status'] == 'blocked':
                    item.update(tier=None, result='等待解锁核验')
                else:
                    item = failed_observation(item)
                observations[key] = item
                for i, r in enumerate(rows):
                    if (r['package'], int(r['user'])) == key:
                        if item.get('name'):
                            r['name'] = item['name']
                        if table.exists(str(i)):
                            table.item(str(i), values=values(r))
                apply_sort()
                update_counts()
                cache = ROOT/'data/logs'/'observed-state.json'
                cache.parent.mkdir(parents=True,exist_ok=True)
                cache.write_text(json.dumps(list(observations.values()), ensure_ascii=False, indent=2), encoding='utf-8')
                if PLAN.exists():
                    PLAN.write_text(json.dumps({'serial':catalog_serial, 'apps':rows},ensure_ascii=False,indent=2),encoding='utf-8')
                continue
            status.set(item)
            output.configure(state='normal')
            output.insert('end',item+'\n')
            output.see('end')
            output.configure(state='disabled')
        window.after(200,poll)
    def close():
        if busy:
            stop.set()
            status.set('正在完成当前应用的验证，请稍后关闭窗口。')
            return
        window.destroy()
    window.protocol('WM_DELETE_WINDOW',close)
    poll()
    if check:
        window.update_idletasks()
        picks = [str(i) for i in range(min(3, len(rows)))]
        table.selection_set(picks)
        for column in ('tier','actual','result','name'):
            change_sort(column)
            order = list(table.get_children())
            assert order == sorted(order, key=lambda k:row_sort_key(rows[int(k)], observations, column))
            change_sort(column)
            assert list(table.get_children()) == list(reversed(order))
            assert set(table.selection()) == set(picks)
        needle = rows[0]['package']
        search.set(needle)
        assert table.get_children() and all(needle in rows[int(k)]['package'] for k in table.get_children())
        search.set('')
        assert len(table.get_children()) == len(rows)
        print(f'GUI 已载入 {len(rows)} 个应用。档位正反排序、状态排序、保留多选和搜索后排序检查通过。')
        window.destroy()
        return
    if resume_request:
        window.after(700, lambda:resume(resume_request))
    window.mainloop()


def main():
    for stream in (sys.stdout,sys.stderr):
        if stream is not None and hasattr(stream,'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--serial')
    p.add_argument('--package')
    p.add_argument('--user',type=int,default=0)
    p.add_argument('--set',type=int,choices=[0,1,2])
    p.add_argument('--roundtrip',type=int,choices=[0,1,2])
    p.add_argument('--gui',action='store_true')
    p.add_argument('--gui-check',action='store_true')
    p.add_argument('--resume-request')
    p.add_argument('--scan', action='store_true', help='读取手机应用列表并保存到本地，不修改省电设置')
    a=p.parse_args()
    if a.gui or (not a.package and not a.resume_request and not a.scan):
        gui(check=a.gui_check, resume_request=a.resume_request, serial=a.serial)
        return
    d=BatteryDevice(a.serial)
    if a.scan:
        apps = d.list_apps()
        PLAN.parent.mkdir(parents=True,exist_ok=True)
        PLAN.write_text(json.dumps({'serial':d.serial,'apps':apps},ensure_ascii=False,indent=2),encoding='utf-8')
        print('已加载 '+str(len(apps))+' 个应用。未修改省电设置。')
        return
    if a.resume_request:
        apply_rows(d,remaining_request(a.resume_request, d.serial))
        return
    state=d.read(a.package,a.user)
    print(json.dumps({'package':a.package,'user':a.user,'name':state['name'],'tier':state['tier'],'mode':SHORT[state['tier']]},ensure_ascii=False),flush=True)
    row={'package':a.package,'user':a.user,'name':state['name'],'tier':a.set if a.set is not None else a.roundtrip}
    if a.set is not None:
        apply_rows(d,[row])
    elif a.roundtrip is not None:
        if state['tier']==3:
            raise RuntimeError('原值为禁止后台运行，无法自动完成恢复，未执行测试。')
        try:
            apply_rows(d,[row])
        finally:
            apply_rows(d,[{**row,'tier':state['tier']}])
        print('往返测试完成，已重新打开确认恢复原档位。',flush=True)


if __name__=='__main__':
    main()
