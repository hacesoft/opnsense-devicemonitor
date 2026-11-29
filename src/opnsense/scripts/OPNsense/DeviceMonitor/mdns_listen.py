#!/usr/local/bin/python3

# Předpony: b = příznak, d = slovník, i = celé číslo, l = seznam, o = objekt,
# s = řetězec, set = množina, t = n-tice, y = bajty. Velká písmena označují konstanty.
# Historie: 2.4.24 – ukončení poslechu na vyžádání se zachováním výsledků.
# 2.4.22 – volba délky poslechu a klouzavý výpis posledních paketů.
# 2.4.21 – průběžné výsledky ručního poslechu.
# 2.4.20 – přehled zachycených mDNS dotazů a odpovědí.
# 2.4.19 – ukončení tcpdump signálem SIGINT a diagnostika prázdného výsledku.
# 2.4.18 – ruční pasivní poslech mDNS a oznámených služeb DNS-SD.

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
from functools import partial
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
from threading import Lock
import time

from scan_network import S_DB_FILE, get_hostwatch_devices

SET_CAPTURE_SECONDS = {'25', '60', '180'}
I_PACKET_LIMIT = 1024
I_INTERFACE_LIMIT = 12
I_TRACE_LIMIT = 20
I_TRACE_RECORD_LIMIT = 4
D_RECORD_TYPES = {1: 'A', 12: 'PTR', 16: 'TXT', 28: 'AAAA', 33: 'SRV', 255: 'ANY'}
S_LOCK = '/var/run/devicemonitor-mdns.lock'
O_PROGRESS_DIR = Path('/var/run/devicemonitor-mdns')
I_RESULT_LIFETIME = 300


def read_name(y_dns, i_pos):
    """Vrátí DNS název a pozici za záznamem, včetně komprimovaných názvů."""
    l_labels = []
    i_end = None
    set_offsets = set()
    i_length = 0
    while i_pos < len(y_dns):
        i_size = y_dns[i_pos]
        if i_size & 0xc0 == 0xc0:
            i_target = struct.unpack_from('!H', y_dns, i_pos)[0] & 0x3fff
            if i_target >= i_pos or i_target in set_offsets or len(set_offsets) >= 32:
                raise ValueError('Invalid DNS pointer')
            set_offsets.add(i_target)
            i_end = i_pos + 2 if i_end is None else i_end
            i_pos = i_target
        elif i_size == 0:
            return '.'.join(l_labels), i_pos + 1 if i_end is None else i_end
        else:
            i_pos += 1
            i_length += i_size + 1
            if i_size > 63 or i_pos + i_size > len(y_dns) or i_length > 255:
                raise ValueError('Invalid DNS label')
            s_label = y_dns[i_pos:i_pos + i_size].decode('utf-8')
            if not s_label.isprintable():
                raise ValueError('Invalid DNS text')
            l_labels.append(s_label)
            i_pos += i_size
    raise ValueError('Incomplete DNS name')


def read_questions(y_dns, i_questions):
    """Vrátí názvy a typy otázek a pozici za otázkami."""
    i_pos = 12
    l_questions = []
    for _ in range(i_questions):
        s_name, i_pos = read_name(y_dns, i_pos)
        i_kind, _ = struct.unpack_from('!HH', y_dns, i_pos)
        l_questions.append((s_name, i_kind))
        i_pos += 4
    return l_questions, i_pos


def read_records(y_dns):
    """Vrátí platné DNS-SD záznamy odpovědi. Dotazy a záznamy TTL 0 přeskočí."""
    _, i_flags, i_questions, i_answers, i_authority, i_extra = struct.unpack_from('!6H', y_dns)
    if (i_flags & 0xf80f) != 0x8000 or i_questions + i_answers + i_authority + i_extra > 150:
        return []
    _, i_pos = read_questions(y_dns, i_questions)

    l_records = []
    for i_record in range(i_answers + i_authority + i_extra):
        s_name, i_pos = read_name(y_dns, i_pos)
        i_kind, i_class, i_ttl, i_size = struct.unpack_from('!HHIH', y_dns, i_pos)
        i_start = i_pos + 10
        i_pos = i_start + i_size
        if i_pos > len(y_dns):
            raise ValueError('Incomplete DNS record')
        if i_class & 0x7fff != 1 or not i_ttl or i_answers <= i_record < i_answers + i_authority:
            continue
        if (i_kind, i_size) in ((1, 4), (28, 16)):
            l_records.append((s_name, i_kind, str(ip_address(y_dns[i_start:i_pos]))))
        elif i_kind == 12:
            s_target, i_end = read_name(y_dns, i_start)
            if i_end == i_pos:
                l_records.append((s_name, i_kind, s_target))
        elif i_kind == 33 and i_size >= 7:
            i_port = struct.unpack_from('!H', y_dns, i_start + 4)[0]
            s_target, i_end = read_name(y_dns, i_start + 6)
            if i_end == i_pos and i_port:
                l_records.append((s_name, i_kind, (s_target, i_port)))
    return l_records


def read_packet(y_frame):
    """Vrátí zdrojovou MAC, IP adresy, porty a obsah UDP z ethernetového paketu mDNS."""
    i_type = struct.unpack_from('!H', y_frame, 12)[0]
    i_start = 14
    for _ in range(2):
        if i_type not in (0x8100, 0x88a8):
            break
        i_type = struct.unpack_from('!H', y_frame, i_start + 2)[0]
        i_start += 4
    if i_type == 0x0800:
        i_header = (y_frame[i_start] & 15) * 4
        i_fragment = struct.unpack_from('!H', y_frame, i_start + 6)[0]
        if i_header < 20 or i_fragment & 0x3fff or y_frame[i_start + 9] != 17:
            return None
        o_source = ip_address(y_frame[i_start + 12:i_start + 16])
        o_target = ip_address(y_frame[i_start + 16:i_start + 20])
        i_udp = i_start + i_header
    elif i_type == 0x86dd and y_frame[i_start + 6] == 17:
        o_source = ip_address(y_frame[i_start + 8:i_start + 24])
        o_target = ip_address(y_frame[i_start + 24:i_start + 40])
        i_udp = i_start + 40
    else:
        return None
    i_source_port, i_target_port, i_size = struct.unpack_from('!HHH', y_frame, i_udp)
    if 5353 not in (i_source_port, i_target_port) or i_size < 20 or i_udp + i_size > len(y_frame):
        return None
    return y_frame[6:12].hex(':'), o_source, o_target, i_source_port, i_target_port, y_frame[i_udp + 8:i_udp + i_size]


def trace_packet(t_packet, i_seen):
    """Vytvoří stručný výpis paketu bez obsahu TXT a bez surových bajtů."""
    _, o_source, o_target, i_source_port, i_target_port, y_dns = t_packet
    _, i_flags, i_questions = struct.unpack_from('!3H', y_dns)
    b_response = bool(i_flags & 0x8000)
    l_details = []
    try:
        if b_response:
            for s_name, i_kind, x_value in read_records(y_dns)[:I_TRACE_RECORD_LIMIT]:
                s_value = f'{x_value[0]}:{x_value[1]}' if i_kind == 33 else x_value
                l_details.append(f'{s_name} {D_RECORD_TYPES[i_kind]} {s_value}')
        elif i_questions <= 150:
            l_questions, _ = read_questions(y_dns, i_questions)
            l_details = [f'{s_name} {D_RECORD_TYPES.get(i_kind, i_kind)}'
                         for s_name, i_kind in l_questions[:I_TRACE_RECORD_LIMIT]]
    except (struct.error, ValueError):
        pass
    return {
        'seenAt': i_seen, 'response': b_response, 'source': str(o_source),
        'destination': str(o_target), 'sourcePort': i_source_port, 'destinationPort': i_target_port,
        'details': l_details,
    }


def pcap_frames(y_capture):
    """Vrátí úplné Ethernet pakety z klasického PCAP, včetně času zachycení."""
    d_formats = {b'\xd4\xc3\xb2\xa1': '<', b'\xa1\xb2\xc3\xd4': '>',
                 b'\x4d\x3c\xb2\xa1': '<', b'\xa1\xb2\x3c\x4d': '>'}
    s_endian = d_formats.get(y_capture[:4])
    if s_endian is None or len(y_capture) < 24 or struct.unpack_from(s_endian + 'I', y_capture, 20)[0] != 1:
        raise ValueError('Unsupported PCAP format')
    i_pos = 24
    while i_pos + 16 <= len(y_capture):
        i_seen, _, i_size, _ = struct.unpack_from(s_endian + '4I', y_capture, i_pos)
        i_pos += 16
        if i_size > len(y_capture) - i_pos:
            break
        yield i_seen, y_capture[i_pos:i_pos + i_size]
        i_pos += i_size


def summarize(y_capture, d_devices):
    """Vrátí oznámení, počty paketů a omezený výpis provozu každého rozhraní."""
    d_seen = {}
    d_counts = {'packets': 0, 'matched': 0, 'responses': 0}
    o_trace = deque(maxlen=I_TRACE_LIMIT)
    for i_seen, y_frame in pcap_frames(y_capture):
        d_counts['packets'] += 1
        try:
            t_packet = read_packet(y_frame)
            if t_packet is None:
                continue
            s_mac, o_source, _, i_source_port, _, y_dns = t_packet
            d_device = d_devices.get(s_mac)
            b_matched = d_device is not None and (o_source.version == 6 or str(o_source) == d_device['ip'])
            d_entry = trace_packet(t_packet, i_seen)
            d_entry['selected'] = b_matched
            o_trace.append(d_entry)
            if not b_matched or i_source_port != 5353:
                continue
            d_counts['matched'] += 1
            l_records = read_records(y_dns)
        except (struct.error, ValueError, IndexError):
            continue
        if not l_records:
            continue
        d_counts['responses'] += 1
        d_names, d_ptr, d_srv = d_seen.setdefault(s_mac, ({}, {}, {}))
        set_addresses = {d_device['ip'], str(o_source)}
        for s_name, i_kind, t_value in l_records:
            if i_kind in (1, 28) and t_value in set_addresses and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*\.local', s_name, re.I):
                d_names[s_name.lower()] = (s_name, i_seen)
            elif i_kind == 12 and re.fullmatch(r'_[a-z0-9-]+\._(?:tcp|udp)\.local', s_name, re.I):
                if t_value.lower().endswith('.' + s_name.lower()):
                    d_ptr[t_value.lower()] = s_name[:-len('.local')]
            elif i_kind == 33:
                d_srv[s_name.lower()] = (s_name, *t_value, i_seen)

    l_results = []
    for s_mac, (d_names, d_ptr, d_srv) in d_seen.items():
        if not d_names:
            continue
        l_services = []
        for s_instance, (s_name, s_target, i_port, i_seen) in sorted(d_srv.items()):
            s_type = d_ptr.get(s_instance)
            if s_type and s_target.lower() in d_names:
                l_services.append({
                    'name': s_name[:-(len(s_type) + len('.local') + 1)],
                    'type': s_type, 'port': i_port, 'host': d_names[s_target.lower()][0], 'seenAt': i_seen,
                })
        d_device = d_devices[s_mac]
        l_results.append({
            'mac': s_mac, 'ip': d_device['ip'], 'vlan': d_device['vlan'],
            'names': sorted(s_name for s_name, _ in d_names.values())[:16],
            'services': l_services[:32],
            'seenAt': max(i_seen for _, i_seen in d_names.values()),
        })
    return l_results, d_counts, list(o_trace)


def capture(t_interface, fn_progress, i_capture_seconds, fn_should_stop):
    """Zveřejňuje průběh tcpdump a po ukončení vrátí výsledky rozhraní."""
    s_interface, d_devices = t_interface
    d_diagnostic = {
        'interface': s_interface, 'status': 'failed', 'targets': len(d_devices),
        'packets': 0, 'matched': 0, 'responses': 0, 'trace': [],
    }
    if fn_should_stop():
        return {**d_diagnostic, 'status': 'done'}, []
    try:
        with tempfile.TemporaryFile(dir=O_PROGRESS_DIR) as o_capture, subprocess.Popen(
            ['/usr/sbin/tcpdump', '-ni', s_interface, '-y', 'EN10MB', '-s', '2048', '-U',
             '--immediate-mode', '-c', str(I_PACKET_LIMIT), '-w', '-', 'udp port 5353'],
            stdout=o_capture, stderr=subprocess.DEVNULL,
        ) as o_process:
            try:
                i_fd = o_capture.fileno()
                i_size = 0
                i_deadline = time.monotonic() + i_capture_seconds
                fn_progress({**d_diagnostic, 'status': 'listening'})
                while o_process.poll() is None and time.monotonic() < i_deadline and not fn_should_stop():
                    i_current = os.fstat(i_fd).st_size
                    if i_current >= 24 and i_current != i_size:
                        _, d_counts, l_trace = summarize(os.pread(i_fd, i_current, 0), d_devices)
                        fn_progress({**d_diagnostic, **d_counts, 'status': 'listening', 'trace': l_trace})
                        i_size = i_current
                    time.sleep(0.25)

                s_status = 'limit'
                if o_process.poll() is None:
                    s_status = 'done'
                    o_process.send_signal(signal.SIGINT)
                    try:
                        o_process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        s_status = 'failed'
                        o_process.kill()
                        o_process.wait()
                if o_process.returncode:
                    s_status = 'failed'
                y_capture = os.pread(i_fd, os.fstat(i_fd).st_size, 0)
            finally:
                if o_process.poll() is None:
                    o_process.kill()
        l_results, d_counts, l_trace = summarize(y_capture, d_devices)
    except (OSError, ValueError):
        return d_diagnostic, []
    d_diagnostic.update(d_counts, status=s_status, trace=l_trace)
    return d_diagnostic, l_results


def discover(s_scope, s_target, fn_publish, i_capture_seconds, fn_should_stop):
    """Povolí jen aktuální zařízení z Hostwatch evidovaná také Device Monitorem."""
    with closing(sqlite3.connect(f'file:{S_DB_FILE}?mode=ro', uri=True, timeout=3)) as o_db:
        set_saved = set(o_db.execute('SELECT mac, ip, vlan FROM devices'))
    d_interfaces = {}
    for d_device in get_hostwatch_devices():
        s_mac, s_ip, s_vlan, s_interface = (d_device[s_key] for s_key in ('mac', 'ip', 'vlan', 'interface'))
        if (s_mac, s_ip, s_vlan) not in set_saved or not s_interface:
            continue
        if (s_scope == 'device' and s_mac != s_target) or (s_scope == 'vlan' and s_vlan != s_target):
            continue
        d_interfaces.setdefault(s_interface, {})[s_mac] = d_device
    if not d_interfaces:
        return {'result': 'no_targets'}
    if len(d_interfaces) > I_INTERFACE_LIMIT:
        return {'result': 'too_many_interfaces'}

    d_report = {'result': 'ok', 'devices': [], 'failed': 0, 'limited': 0, 'interfaces': []}
    d_progress = {}
    o_lock = Lock()

    def publish_interface(d_interface):
        """Zveřejní nový stav jednoho rozhraní spolu s ostatními."""
        with o_lock:
            d_progress[d_interface['interface']] = d_interface
            fn_publish({'result': 'listening', 'interfaces': list(d_progress.values())})

    fn_capture = partial(capture, fn_progress=publish_interface, i_capture_seconds=i_capture_seconds,
                         fn_should_stop=fn_should_stop)
    with ThreadPoolExecutor(max_workers=I_INTERFACE_LIMIT) as o_pool:
        for d_diagnostic, l_results in o_pool.map(fn_capture, d_interfaces.items()):
            publish_interface(d_diagnostic)
            d_report['interfaces'].append(d_diagnostic)
            d_report['devices'].extend(l_results)
            d_report['failed'] += d_diagnostic['status'] == 'failed'
            d_report['limited'] += d_diagnostic['status'] == 'limit'
    d_report['stopped'] = fn_should_stop()
    return d_report


def publish(o_path, d_report):
    """Atomicky vymění poslední stav poslechu pro čtenáře configd."""
    with tempfile.NamedTemporaryFile(mode='w', dir=O_PROGRESS_DIR, delete=False) as o_file:
        o_temp = Path(o_file.name)
        try:
            json.dump(d_report, o_file)
            o_file.flush()
            o_temp.replace(o_path)
        finally:
            o_temp.unlink(missing_ok=True)


def main():
    """Spustí poslech, přečte jeho stav nebo požádá o jeho ukončení."""
    if len(sys.argv) not in (2, 3, 5) or not re.fullmatch('[0-9a-f]{32}', sys.argv[1]):
        return {'result': 'failed'}
    o_path = O_PROGRESS_DIR / (sys.argv[1] + '.json')
    o_stop_path = o_path.with_suffix('.stop')
    if len(sys.argv) == 3:
        if sys.argv[2] != 'stop':
            return {'result': 'failed'}
        try:
            O_PROGRESS_DIR.mkdir(mode=0o700, exist_ok=True)
            o_stop_path.touch(mode=0o600)
            return {'result': 'stopping'}
        except OSError:
            return {'result': 'failed'}
    if len(sys.argv) == 2:
        try:
            if time.time() - o_path.stat().st_mtime < I_RESULT_LIFETIME:
                with o_path.open() as o_file:
                    return json.load(o_file)
        except (OSError, ValueError):
            pass
        return {'result': 'pending'}

    s_scope, s_target, s_duration = sys.argv[2:]
    if s_scope not in {'all', 'device', 'vlan'} or s_duration not in SET_CAPTURE_SECONDS:
        return {'result': 'failed'}
    try:
        O_PROGRESS_DIR.mkdir(mode=0o700, exist_ok=True)
        for o_old in O_PROGRESS_DIR.iterdir():
            if not re.fullmatch(r'[0-9a-f]{32}\.(?:json|stop)', o_old.name):
                continue
            try:
                if time.time() - o_old.stat().st_mtime > I_RESULT_LIFETIME:
                    o_old.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
        with open(S_LOCK, 'a') as o_lock:
            try:
                fcntl.flock(o_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                d_report = {'result': 'busy'}
            else:
                fn_publish = partial(publish, o_path)
                fn_publish({'result': 'listening', 'interfaces': []})
                d_report = discover(s_scope, s_target, fn_publish, int(s_duration), o_stop_path.is_file)
    except (OSError, sqlite3.Error):
        d_report = {'result': 'failed'}
    publish(o_path, d_report)
    return {'result': d_report['result']}


if __name__ == '__main__':
    print(json.dumps(main()))
