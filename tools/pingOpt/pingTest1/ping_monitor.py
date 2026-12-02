#!/usr/bin/env python
# -*- coding: utf-8 -*-
from __future__ import print_function, unicode_literals

import argparse
import csv
import datetime
import io
import locale
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET

PY2 = sys.version_info[0] == 2
CLOCK = getattr(time, 'monotonic', time.time)
RTT_PATTERN = re.compile(
    r'([=<])\s*(\d+(?:[.,]\d+)?)\s*(?:ms|毫秒)', re.IGNORECASE
)
TTL_PATTERN = re.compile(r'\bttl\s*=', re.IGNORECASE)
LOSS_PATTERN = re.compile(
    r'unreachable|timed out|ttl expired|无法访问|无法到达|超时|传输中过期|生存时间.*过期',
    re.IGNORECASE
)
LOCAL_ERROR_PATTERN = re.compile(
    r'general failure|transmit failed|permission denied|operation not permitted|'
    r'一般故障|常规故障|传输失败', re.IGNORECASE
)
CSV_FIELDS = [
    'started_at', 'finished_at', 'name', 'ip', 'packet_size_bytes', 'status', 'rtt_ms',
    'rtt_is_upper_bound', 'elapsed_ms', 'return_code', 'sent_total',
    'received_total', 'lost_total', 'loss_percent', 'error_total',
    'consecutive_lost', 'max_consecutive_lost', 'slow_threshold_ms',
    'is_slow', 'slow_total', 'slow_percent', 'output'
]


def decode_output(data):
    encodings = [locale.getpreferredencoding(False), 'utf-8', 'gb18030']
    for encoding in encodings:
        if not encoding:
            continue
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            pass
    return data.decode('utf-8', 'replace')


def filesystem_text(path):
    if PY2 and isinstance(path, str):
        return path.decode(sys.getfilesystemencoding() or 'utf-8')
    return path


def valid_ipv4(value):
    parts = value.split('.')
    return (len(parts) == 4 and all(
        re.match(r'\A(0|[1-9][0-9]{0,2})\Z', part) is not None
        and int(part) <= 255 for part in parts
    ))


def load_config(path):
    path = filesystem_text(path)
    root = ET.parse(path).getroot()
    if root.tag != 'ping_monitor':
        raise ValueError('XML root must be <ping_monitor>.')
    settings = {}
    for key, default in [('interval', '1'), ('timeout', '2'), ('refresh', '1'),
                         ('slow_threshold_ms', '30')]:
        value = float(root.get(key, default))
        if not (0 < value < float('inf')):
            raise ValueError('%s must be a finite positive number.' % key)
        settings[key] = value
    log_dir = root.get('log_dir', 'ping_logs').strip()
    if not log_dir:
        raise ValueError('log_dir must not be empty.')
    settings['log_dir'] = os.path.abspath(os.path.join(
        os.path.dirname(os.path.abspath(path)), log_dir
    ))
    targets = []
    seen = set()
    for node in root.findall('target'):
        ip = node.get('ip', '').strip()
        if not valid_ipv4(ip):
            raise ValueError('Invalid IPv4 address: %s' % ip)
        if ip in seen:
            raise ValueError('Duplicate IPv4 address: %s' % ip)
        seen.add(ip)
        size_text = node.get('packet_size', '').strip()
        packet_size = None
        if size_text:
            if re.match(r'\A[0-9]+\Z', size_text) is None:
                raise ValueError('packet_size for %s must be an integer in 0..65500.' % ip)
            packet_size = int(size_text)
            if packet_size > 65500:
                raise ValueError('packet_size for %s must be an integer in 0..65500.' % ip)
        targets.append({'ip': ip, 'name': node.get('name', ip),
                        'packet_size': packet_size})
    if not targets:
        raise ValueError('Configure at least one <target ip="..." />.')
    settings['targets'] = targets
    return settings


def find_ping(system):
    executable = 'ping.exe' if system == 'Windows' else 'ping'
    if hasattr(shutil, 'which'):
        result = shutil.which(executable)
    else:
        result = None
        for directory in filesystem_text(os.environ.get('PATH', '')).split(os.pathsep):
            candidate = os.path.abspath(os.path.join(directory, executable))
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                result = candidate
                break
    if not result:
        raise ValueError('ping was not found in PATH. On CentOS, install iputils.')
    return result


class CsvLog(object):
    def __init__(self, directory):
        if not os.path.isdir(directory):
            os.makedirs(directory)
        self.directory = directory
        self.lock = threading.Lock()
        self.handle = None
        self.day = None
        # Each process has its own files; data from earlier runs is not overwritten.
        self.session = '%s_%s' % (
            datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'), os.getpid()
        )

    def _write_row(self, values):
        if PY2:
            import StringIO
            buffer = StringIO.StringIO()
            values = [value.encode('utf-8') if isinstance(value, unicode)
                      else value for value in values]
        else:
            buffer = io.StringIO(newline='')
        csv.writer(buffer).writerow(values)
        data = buffer.getvalue()
        if not PY2:
            data = data.encode('utf-8')
        self.handle.write(data)

    def write(self, values, finished_at):
        with self.lock:
            day = finished_at.strftime('%Y%m%d')
            if day != self.day:
                if self.handle is not None:
                    self.handle.close()
                path = os.path.join(self.directory, 'ping_%s_%s.csv' % (
                    day, self.session
                ))
                self.handle = open(path, 'ab')
                if self.handle.tell() == 0:
                    self.handle.write(b'\xef\xbb\xbf')
                    self._write_row(CSV_FIELDS)
                self.day = day
            self._write_row(values)
            # Flush every completed probe, rather than waiting for process exit.
            self.handle.flush()

    def close(self):
        if self.handle is not None:
            self.handle.close()


class ConsoleScreen(object):
    def __init__(self, system):
        self.system = system
        self.stream = sys.stdout
        self.interactive = self.stream.isatty()
        self.ansi = self.interactive
        self.started = False
        self.original_mode = None
        if self.interactive and system == 'Windows':
            import ctypes
            from ctypes import wintypes
            self.ctypes = ctypes
            self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            self.kernel.GetStdHandle.argtypes = [wintypes.DWORD]
            self.kernel.GetStdHandle.restype = wintypes.HANDLE
            self.kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            self.kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            self.handle = self.kernel.GetStdHandle(wintypes.DWORD(-11))
            mode = wintypes.DWORD()
            self.ansi = False
            if self.kernel.GetConsoleMode(self.handle, ctypes.byref(mode)):
                # Windows 10 consoles can render ANSI when VT processing is enabled.
                if self.kernel.SetConsoleMode(self.handle, mode.value | 0x0004):
                    self.original_mode = mode.value
                    self.ansi = True
        elif self.interactive and os.environ.get('TERM') == 'dumb':
            self.interactive = False
            self.ansi = False

    def size(self):
        if not self.interactive:
            return 160, 1000000
        if self.system == 'Windows':
            from ctypes import wintypes

            class COORD(self.ctypes.Structure):
                _fields_ = [('X', wintypes.SHORT), ('Y', wintypes.SHORT)]

            class SMALL_RECT(self.ctypes.Structure):
                _fields_ = [('Left', wintypes.SHORT), ('Top', wintypes.SHORT),
                            ('Right', wintypes.SHORT), ('Bottom', wintypes.SHORT)]

            class CONSOLE_SCREEN_BUFFER_INFO(self.ctypes.Structure):
                _fields_ = [('dwSize', COORD), ('dwCursorPosition', COORD),
                            ('wAttributes', wintypes.WORD), ('srWindow', SMALL_RECT),
                            ('dwMaximumWindowSize', COORD)]

            info = CONSOLE_SCREEN_BUFFER_INFO()
            self.kernel.GetConsoleScreenBufferInfo.argtypes = [
                wintypes.HANDLE, self.ctypes.POINTER(CONSOLE_SCREEN_BUFFER_INFO)
            ]
            if self.kernel.GetConsoleScreenBufferInfo(self.handle, self.ctypes.byref(info)):
                return (info.srWindow.Right - info.srWindow.Left + 1,
                        info.srWindow.Bottom - info.srWindow.Top + 1)
        else:
            import fcntl
            import struct
            import termios
            try:
                rows, columns, unused_x, unused_y = struct.unpack(
                    'HHHH', fcntl.ioctl(self.stream.fileno(), termios.TIOCGWINSZ,
                                       struct.pack('HHHH', 0, 0, 0, 0))
                )
                if rows and columns:
                    return columns, rows
            except (IOError, OSError, ValueError):
                pass
        return 80, 24

    def draw(self, lines, size):
        columns, rows = size
        if not self.interactive:
            self.stream.write('\n'.join(lines) + '\n\n')
        else:
            # Reserve the last column/row to avoid automatic wrapping and scrolling.
            available = max(1, rows - 1)
            if len(lines) > available:
                hidden = len(lines) - available + 1
                lines = lines[:max(0, available - 1)] + [
                    '... %d more lines; enlarge the terminal to view all targets.' % hidden
                ]
            lines = [line[:max(1, columns - 1)] for line in lines]
            if self.ansi:
                prefix = '\x1b[2J\x1b[?25l' if not self.started else ''
                self.started = True
                self.stream.write(prefix + '\x1b[H' +
                                  '\n'.join(line + '\x1b[K' for line in lines) + '\x1b[J')
            else:
                # Older Windows consoles may not support VT processing.
                self.stream.flush()
                os.system('cls')
                self.started = True
                self.stream.write('\n'.join(lines))
        self.stream.flush()

    def close(self):
        try:
            if self.started and self.ansi:
                self.stream.write('\x1b[?25h\n')
                self.stream.flush()
            elif self.started:
                self.stream.write('\n')
                self.stream.flush()
        finally:
            if self.original_mode is not None:
                self.kernel.SetConsoleMode(self.handle, self.original_mode)


class Monitor(object):
    def __init__(self, settings, executable, system, log):
        self.settings = settings
        self.executable = executable
        self.system = system
        self.log = log
        self.screen = ConsoleScreen(system)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.failure = None
        self.stats = {}
        self.packet_sizes = {}
        for target in settings['targets']:
            self.packet_sizes[target['ip']] = (
                target['packet_size'] if target['packet_size'] is not None
                else (32 if system == 'Windows' else 56)
            )
            self.stats[target['ip']] = {
                'sent': 0, 'received': 0, 'lost': 0, 'errors': 0, 'slow': 0,
                'streak': 0, 'max_streak': 0, 'rtt_sum': 0.0, 'rtt_count': 0,
                'rtt_min': None, 'rtt_max': None, 'last': 'WAIT'
            }

    def probe(self, target):
        ip = target['ip']
        timeout = self.settings['timeout']
        if self.system == 'Windows':
            wait_ms = max(1, int(math.ceil(timeout * 1000)))
            command = [self.executable, '-n', '1', '-w', str(wait_ms)]
            deadline_seconds = wait_ms / 1000.0 + 2
        else:
            wait_seconds = max(1, int(math.ceil(timeout)))
            command = [self.executable, '-n', '-c', '1', '-W', str(wait_seconds)]
            deadline_seconds = wait_seconds + 2
        if target['packet_size'] is not None:
            command.extend(['-l' if self.system == 'Windows' else '-s',
                            str(target['packet_size'])])
        command.append(ip)
        environment = os.environ.copy()
        if self.system == 'Linux':
            environment['LC_ALL'] = 'C'
        started_at = datetime.datetime.now()
        started = CLOCK()
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=environment, shell=False
        )
        interrupted = False
        watchdog = False
        while process.poll() is None:
            if self.stop.is_set():
                interrupted = True
                break
            if CLOCK() - started >= deadline_seconds:
                watchdog = True
                break
            self.stop.wait(0.05)
        if (interrupted or watchdog) and process.poll() is None:
            try:
                process.kill()
            except OSError:
                # The child may exit between poll() and kill().
                if process.poll() is None:
                    raise
        data = process.communicate()[0]
        if interrupted:
            return None
        finished_at = datetime.datetime.now()
        output = decode_output(data).strip()
        reply_lines = [line for line in output.splitlines() if TTL_PATTERN.search(line)]
        match = RTT_PATTERN.search('\n'.join(reply_lines))
        rtt = None
        upper_bound = False
        if watchdog:
            status = 'ERROR'
            output += '\nMonitor watchdog terminated an unresponsive ping process.'
        elif LOCAL_ERROR_PATTERN.search(output):
            status = 'ERROR'
        elif process.returncode == 0 and match:
            status = 'OK'
            rtt = float(match.group(2).replace(',', '.'))
            upper_bound = match.group(1) == '<'
        elif (self.system == 'Linux' and process.returncode == 0 and reply_lines
              and self.packet_sizes[ip] < 16):
            # Small Linux ping payloads can produce replies without an RTT timestamp.
            status = 'OK'
        elif process.returncode not in (0, 1):
            status = 'ERROR'
        elif process.returncode == 0 and not (
                self.system == 'Windows' and LOSS_PATTERN.search(output)):
            # An unknown successful output format must not be counted as packet loss.
            status = 'ERROR'
            output += '\nMonitor could not parse the successful ping response.'
        else:
            # Windows can return 0 for an ICMP unreachable message: no RTT, no reply.
            status = 'LOSS'
        return {
            'started_at': started_at, 'finished_at': finished_at,
            'status': status, 'rtt': rtt, 'upper_bound': upper_bound,
            'elapsed_ms': (CLOCK() - started) * 1000,
            'return_code': process.returncode, 'output': output
        }

    def record(self, target, result):
        # A response such as <1ms is an upper bound, not an exact RTT.
        is_slow = (result['status'] == 'OK' and result['rtt'] is not None
                   and not result['upper_bound']
                   and result['rtt'] > self.settings['slow_threshold_ms'])
        with self.lock:
            stat = self.stats[target['ip']]
            if result['status'] == 'ERROR':
                stat['errors'] += 1
                stat['last'] = 'ERROR'
            else:
                stat['sent'] += 1
                if result['status'] == 'OK':
                    rtt = result['rtt']
                    stat['received'] += 1
                    stat['slow'] += int(is_slow)
                    stat['streak'] = 0
                    if rtt is not None:
                        stat['rtt_count'] += 1
                        stat['rtt_sum'] += rtt
                        stat['rtt_min'] = rtt if stat['rtt_min'] is None else min(stat['rtt_min'], rtt)
                        stat['rtt_max'] = rtt if stat['rtt_max'] is None else max(stat['rtt_max'], rtt)
                        stat['last'] = '%s%.3fms' % ('<' if result['upper_bound'] else '', rtt)
                    else:
                        stat['last'] = 'OK'
                else:
                    stat['lost'] += 1
                    stat['streak'] += 1
                    stat['max_streak'] = max(stat['max_streak'], stat['streak'])
                    stat['last'] = 'LOSS'
            loss_percent = 100.0 * stat['lost'] / stat['sent'] if stat['sent'] else 0.0
            slow_percent = (100.0 * stat['slow'] / stat['received']
                            if stat['received'] else 0.0)
            values = [
                result['started_at'].isoformat(), result['finished_at'].isoformat(),
                target['name'], target['ip'], self.packet_sizes[target['ip']],
                result['status'],
                '' if result['rtt'] is None else '%.3f' % result['rtt'],
                int(result['upper_bound']), '%.3f' % result['elapsed_ms'],
                result['return_code'], stat['sent'], stat['received'], stat['lost'],
                '%.3f' % loss_percent, stat['errors'], stat['streak'],
                stat['max_streak'], self.settings['slow_threshold_ms'],
                int(is_slow), stat['slow'], '%.3f' % slow_percent, result['output']
            ]
        self.log.write(values, result['finished_at'])

    def worker(self, target):
        try:
            while not self.stop.is_set():
                started = CLOCK()
                result = self.probe(target)
                if result is None:
                    break
                self.record(target, result)
                self.stop.wait(max(0, self.settings['interval'] - (CLOCK() - started)))
        except Exception as error:
            with self.lock:
                if self.failure is None:
                    self.failure = error
            self.stop.set()

    def display(self):
        with self.lock:
            snapshots = [(target['ip'], self.packet_sizes[target['ip']],
                          self.stats[target['ip']].copy())
                         for target in self.settings['targets']]
        size = self.screen.size()
        table = [[
            'IP', 'Size(B)', 'Sent', 'Lost', 'Loss%', 'Slow', 'Slow%',
            'Min(ms)', 'Avg(ms)', 'Max(ms)'
        ]]
        for ip, packet_size, stat in snapshots:
            received = stat['received']
            loss = 100.0 * stat['lost'] / stat['sent'] if stat['sent'] else 0.0
            slow_percent = 100.0 * stat['slow'] / received if received else 0.0
            rtt_count = stat['rtt_count']
            rtt_values = ['-', '-', '-'] if not rtt_count else [
                '%.3f' % stat['rtt_min'], '%.3f' % (stat['rtt_sum'] / rtt_count),
                '%.3f' % stat['rtt_max']
            ]
            table.append([
                ip, str(packet_size), str(stat['sent']), str(stat['lost']),
                '%.2f%%' % loss, str(stat['slow']), '%.2f%%' % slow_percent
            ] + rtt_values)
        minimum_widths = [15, 7, 4, 4, 6, 4, 6, 8, 8, 8]
        widths = [max(minimum, max(len(row[index]) for row in table))
                  for index, minimum in enumerate(minimum_widths)]
        lines = [' '.join(
            cell.ljust(widths[index]) if index == 0 else cell.rjust(widths[index])
            for index, cell in enumerate(row)
        ) for row in table]
        self.screen.draw(lines, size)

    def run(self):
        threads = []
        try:
            for target in self.settings['targets']:
                thread = threading.Thread(target=self.worker, args=(target,))
                thread.daemon = True
                threads.append(thread)
                thread.start()
            while not self.stop.is_set():
                self.display()
                self.stop.wait(self.settings['refresh'])
        except KeyboardInterrupt:
            pass
        finally:
            self.stop.set()
            try:
                for thread in threads:
                    thread.join()
                self.log.close()
                self.display()
            finally:
                self.screen.close()
        if self.failure is not None:
            print('ERROR:', self.failure, file=sys.stderr)
            return 1
        return 0


def main():
    parser = argparse.ArgumentParser(description=(
        'Continuous multi-target IPv4 ping monitor (Python 2.7 / 3.9).'
    ))
    parser.add_argument('-c', '--config', default=os.path.join(
        os.path.dirname(os.path.abspath(filesystem_text(__file__))), 'ping_config.xml'
    ), help='XML configuration file; default: ping_config.xml beside this script')
    args = parser.parse_args()
    try:
        system = platform.system()
        if system not in ('Linux', 'Windows'):
            raise ValueError('Supported operating systems: Linux and Windows.')
        settings = load_config(args.config)
        executable = find_ping(system)
        log = CsvLog(settings['log_dir'])
    except Exception as error:
        print('Startup error:', error, file=sys.stderr)
        return 1
    return Monitor(settings, executable, system, log).run()


if __name__ == '__main__':
    sys.exit(main())
