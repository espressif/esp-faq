# Check HTTP(S) URLs added or modified in docs/**/*.rst against a git diff base.
# Uses Python standard library only.
# Usage:
#   python3 .gitlab/tools/check_changed_urls.py --diff-base <ref>

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ipaddress
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

# Stop before whitespace, quotes, angle brackets, backticks, or non-ASCII chars (e.g. glued CJK text/punctuation)
URL_RE = re.compile(r'https?://[^\s<>"`\x80-\uffff]+')
TRAILING_CHARS = ',.;:!?)]}\'"_`>|\\'
SKIP_HOSTS = {'localhost', '127.0.0.1', '0.0.0.0', 'example.com', 'www.example.com', 'example.org', 'example.net'}
SKIP_SUFFIXES = ('.local', '.example', '.invalid', '.test', '.localhost')
HARD_FAIL_STATUS = {404, 410}
GET_FALLBACK_STATUS = {400, 403, 405, 501}
SOFT_404_PREFIXES = (
    'https://www.espressif.com/en/support/download/documents',
    'https://www.espressif.com/zh-hans/support/download/documents',
    'https://www.espressif.com/en/support/download/all',
    'https://www.espressif.com/zh-hans/support/download/all',
)
USER_AGENT = 'esp-faq-url-check/1.0'


def clean_url(raw):
    url = raw.strip()
    while url and url[-1] in TRAILING_CHARS:
        ch = url[-1]
        # Keep balanced closing parenthesis/bracket (e.g., Wikipedia-style URLs)
        if ch == ')' and url.count('(') >= url.count(')'):
            break
        if ch == ']' and url.count('[') >= url.count(']'):
            break
        url = url[:-1]
    return url


def should_skip(url):
    if not url or '<' in url or '>' in url or '{' in url or '}' in url:
        return True
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or '').lower()
    except ValueError:
        return True
    if not host or '*' in host or host in SKIP_HOSTS or host.endswith(SKIP_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified:
            return True
    except ValueError:
        pass
    return False


def extract_urls_from_diff(diff_base):
    cmd = ['git', 'diff', '-U0', '--diff-filter=AM', f'{diff_base}...HEAD', '--', 'docs/**/*.rst']
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        cmd_fb = ['git', 'diff', '-U0', '--diff-filter=AM', f'{diff_base}..HEAD', '--', 'docs/**/*.rst']
        res = subprocess.run(cmd_fb, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            print(f'git diff failed: {res.stderr.strip()}', file=sys.stderr)
            sys.exit(2)

    urls = {}
    current_file = None
    for line in res.stdout.splitlines():
        if line.startswith('+++ b/'):
            current_file = line[6:].strip()
            continue
        if not line.startswith('+') or line.startswith('+++'):
            continue
        for match in URL_RE.findall(line[1:]):
            url = clean_url(match)
            if not should_skip(url):
                urls.setdefault(url, current_file or 'unknown')
    return urls


def is_soft_404(orig_url, final_url):
    if not final_url:
        return False
    orig = orig_url.split('#', 1)[0].rstrip('/')
    final = final_url.split('#', 1)[0].rstrip('/')
    if any(orig.startswith(p) for p in SOFT_404_PREFIXES):
        return False
    return any(final == p or final.startswith(p + '?') for p in SOFT_404_PREFIXES)


def probe_once(url, method, timeout):
    headers = {'User-Agent': USER_AGENT}
    if method == 'GET':
        headers['Range'] = 'bytes=0-0'
    req = urllib.request.Request(url, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.getcode(), resp.geturl()


def check_url(url, timeout):
    last_kind = 'warn'
    last_detail = 'unknown'
    for attempt in range(2):
        try:
            code, final_url = probe_once(url, 'HEAD', timeout)
            if 200 <= code < 400 or code == 416:
                if is_soft_404(url, final_url):
                    return 'warn', f'soft-404 redirect -> {final_url}'
                return 'ok', str(code)
            if code in HARD_FAIL_STATUS:
                return 'fail', f'HTTP {code}'
            if code in GET_FALLBACK_STATUS:
                code, final_url = probe_once(url, 'GET', timeout)
                if 200 <= code < 400 or code == 416:
                    if is_soft_404(url, final_url):
                        return 'warn', f'soft-404 redirect -> {final_url}'
                    return 'ok', str(code)
                if code in HARD_FAIL_STATUS:
                    return 'fail', f'HTTP {code}'
                return 'warn', f'HTTP {code}'
            return 'warn', f'HTTP {code}'
        except urllib.error.HTTPError as e:
            code = e.code
            if code == 416:
                return 'ok', '416'
            if code in GET_FALLBACK_STATUS:
                try:
                    code2, final_url2 = probe_once(url, 'GET', timeout)
                    if 200 <= code2 < 400 or code2 == 416:
                        if is_soft_404(url, final_url2):
                            return 'warn', f'soft-404 redirect -> {final_url2}'
                        return 'ok', str(code2)
                    if code2 in HARD_FAIL_STATUS:
                        return 'fail', f'HTTP {code2}'
                    return 'warn', f'HTTP {code2}'
                except urllib.error.HTTPError as e2:
                    if e2.code == 416:
                        return 'ok', '416'
                    if e2.code in HARD_FAIL_STATUS:
                        return 'fail', f'HTTP {e2.code}'
                    return 'warn', f'HTTP {e2.code}'
                except Exception as e2:
                    last_kind = 'warn'
                    last_detail = str(e2)
                    continue
            if code in HARD_FAIL_STATUS:
                return 'fail', f'HTTP {code}'
            last_kind = 'warn'
            last_detail = f'HTTP {code}'
        except urllib.error.URLError as e:
            reason = e.reason
            if isinstance(reason, socket.gaierror):
                last_kind = 'fail'
                last_detail = f'DNS error: {reason}'
            elif isinstance(reason, ConnectionRefusedError):
                last_kind = 'fail'
                last_detail = f'Connection refused: {reason}'
            else:
                last_kind = 'warn'
                last_detail = f'Network warning: {reason}'
        except Exception as e:
            last_kind = 'warn'
            last_detail = str(e)
        if attempt == 0 and last_kind == 'fail':
            continue
    return last_kind, last_detail


def main():
    parser = argparse.ArgumentParser(description='Check HTTP(S) URLs added/modified in docs/**/*.rst.')
    parser.add_argument('--diff-base', required=True, help='Git ref/SHA to diff against HEAD.')
    parser.add_argument('--timeout', type=float, default=10.0, help='Per-request timeout in seconds.')
    parser.add_argument('--workers', type=int, default=8, help='Max concurrent workers.')
    args = parser.parse_args()

    url_map = extract_urls_from_diff(args.diff_base)
    if not url_map:
        print('OK: no added/modified HTTP(S) URLs in docs/**/*.rst.')
        return

    print(f'Checking {len(url_map)} unique added/modified URL(s)...')
    failures = []
    warnings = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(check_url, url, args.timeout): url for url in url_map}
        for fut in as_completed(futures):
            url = futures[fut]
            kind, detail = fut.result()
            if kind == 'fail':
                failures.append((url, url_map[url], detail))
            elif kind == 'warn':
                warnings.append((url, url_map[url], detail))

    if warnings:
        print(f'Warnings ({len(warnings)}):')
        for url, src, detail in sorted(warnings):
            print(f'  [WARN] {src}: {url} ({detail})')

    if failures:
        print(f'Broken URLs ({len(failures)}):')
        for url, src, detail in sorted(failures):
            print(f'  [FAIL] {src}: {url} ({detail})')
        sys.exit(1)

    print(f'OK: {len(url_map)} URL(s) checked, 0 hard failures.')


if __name__ == '__main__':
    main()
