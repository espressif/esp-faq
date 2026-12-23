# Detect inconsistent line numbers between EN and zh_CN .rst documents.
# Usage:
#   python3 .gitlab/tools/detect_inconsistent_line_num.py docs/zh_CN
#   python3 .gitlab/tools/detect_inconsistent_line_num.py --diff-base <ref> --require-both-modified

import argparse
import os
import re
import subprocess
import sys

ERROR_FILES = {}
DEFAULT_TRANSLATE_CONFIG = 'translate_config.yml'
COMMENTED_FILE_RE = re.compile(r'^#\s*-\s+(docs/\S+\.rst)\s*$')


def load_translate_config_files(config_path=DEFAULT_TRANSLATE_CONFIG):
    """Parse enabled and commented-out specified_files from translate_config.yml without PyYAML."""
    if not os.path.isfile(config_path):
        return None, set()
    enabled = set()
    disabled = set()
    in_section = False
    with open(config_path, 'r', encoding='utf-8', errors='ignore') as f:
        for raw_line in f:
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith('#'):
                if in_section:
                    m = COMMENTED_FILE_RE.match(stripped)
                    if m:
                        disabled.add(os.path.normpath(m.group(1)))
                continue
            if stripped.startswith('specified_files:'):
                in_section = True
                continue
            if in_section:
                if stripped.startswith('- '):
                    rel_path = stripped[2:].strip()
                    enabled.add(os.path.normpath(rel_path))
                elif not raw_line.startswith((' ', '\t')):
                    break
    return (enabled if enabled else None), disabled


def normalize_to_zh(path):
    norm = os.path.normpath(path)
    if '/en/' in f'/{norm}/':
        return norm.replace('/en/', '/zh_CN/', 1) if '/en/' in norm else norm.replace('en/', 'zh_CN/', 1)
    return norm


def reformat_target_file_by_src_file(target_file_path, src_file_path):
    """Compare blank lines, '---' separators, and total line counts."""
    global ERROR_FILES
    with open(target_file_path, 'r', encoding='utf-8', errors='ignore') as tf, \
            open(src_file_path, 'r', encoding='utf-8', errors='ignore') as sf:
        tf_read_lines = tf.readlines()
        sf_read_lines = sf.readlines()
        tf_max_len = len(tf_read_lines)
        sf_max_len = len(sf_read_lines)

        for idx, src_line in enumerate(sf_read_lines):
            if idx >= tf_max_len:
                ERROR_FILES[target_file_path] = idx + 1
                return
            tf_line = tf_read_lines[idx]
            src_strip = src_line.strip()
            tf_strip = tf_line.strip()
            if (tf_line.startswith('---') ^ src_line.startswith('---')) or (
                    bool(src_strip) != bool(tf_strip)):
                ERROR_FILES[target_file_path] = idx + 1
                return

        if tf_max_len != sf_max_len:
            ERROR_FILES[target_file_path] = sf_max_len + 1


def get_out_file_path(file_name):
    norm = os.path.normpath(file_name)
    if '/en/' in norm:
        return norm.replace('/en/', '/zh_CN/', 1)
    if '/zh_CN/' in norm:
        return norm.replace('/zh_CN/', '/en/', 1)
    return None


def get_file_list(target):
    if os.path.isfile(target):
        return [target] if target.endswith('.rst') else []
    file_list = []
    for path, _, files in os.walk(target, topdown=True):
        for file in files:
            if file.endswith('.rst'):
                file_list.append(os.path.join(path, file))
    return sorted(file_list)


def get_changed_rst_files(diff_base):
    cmd = ['git', 'diff', '--name-only', '--diff-filter=ACMR', f'{diff_base}...HEAD', '--', 'docs/**/*.rst']
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        cmd_fallback = ['git', 'diff', '--name-only', '--diff-filter=ACMR', f'{diff_base}..HEAD', '--', 'docs/**/*.rst']
        res = subprocess.run(cmd_fallback, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            print(f'\033[31mgit diff failed: {res.stderr.strip()}\033[0m', file=sys.stderr)
            sys.exit(2)
    return [os.path.normpath(line.strip()) for line in res.stdout.splitlines() if line.strip().endswith('.rst')]


def is_disabled(file_path, disabled_zh):
    if not disabled_zh:
        return False
    zh_path = normalize_to_zh(file_path)
    return zh_path in disabled_zh


def main():
    parser = argparse.ArgumentParser(description='Detect line-number misalignment between EN and zh_CN .rst files.')
    parser.add_argument('filename', nargs='?', help='File or directory to check.')
    parser.add_argument('--diff-base', help='Git ref/SHA to diff against HEAD for changed .rst files.')
    parser.add_argument('--require-both-modified', action='store_true',
                        help='In diff mode, only fail when both EN and zh_CN files changed.')
    parser.add_argument('--translate-config', default=DEFAULT_TRANSLATE_CONFIG,
                        help='Path to translate_config.yml (used to skip disabled files).')
    parser.add_argument('--include-disabled', action='store_true',
                        help='Check files even if omitted/commented out in translate_config.yml.')
    args = parser.parse_args()

    if not args.filename and not args.diff_base:
        parser.error('Provide either filename or --diff-base.')

    if args.include_disabled:
        enabled_zh, disabled_zh = None, set()
    else:
        enabled_zh, disabled_zh = load_translate_config_files(args.translate_config)
    pairs_to_check = []
    skipped_disabled = []
    unregistered_files = []
    skipped_single_side = []
    missing_counterparts = []

    if args.diff_base:
        changed = get_changed_rst_files(args.diff_base)
        changed_set = set(changed)
        seen_pairs = set()
        for f in changed:
            pair = get_out_file_path(f)
            if not pair:
                continue
            key = tuple(sorted((f, pair)))
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            if is_disabled(f, disabled_zh):
                skipped_disabled.append(f)
                continue
            zh_norm = normalize_to_zh(f)
            if enabled_zh is not None and zh_norm not in enabled_zh:
                unregistered_files.append(zh_norm)
            if args.require_both_modified and pair not in changed_set:
                skipped_single_side.append(f)
                continue
            if not os.path.isfile(f) or not os.path.isfile(pair):
                missing_counterparts.append((f, pair))
                continue
            zh_file, en_file = (f, pair) if '/zh_CN/' in f else (pair, f)
            pairs_to_check.append((en_file, zh_file))
    else:
        seen_pairs = set()
        for f in get_file_list(args.filename):
            pair = get_out_file_path(f)
            if not pair:
                continue
            key = tuple(sorted((os.path.normpath(f), pair)))
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            if is_disabled(f, disabled_zh):
                skipped_disabled.append(f)
                continue
            zh_norm = normalize_to_zh(f)
            if enabled_zh is not None and zh_norm not in enabled_zh:
                unregistered_files.append(zh_norm)
            if not os.path.isfile(f) or not os.path.isfile(pair):
                missing_counterparts.append((f, pair))
                continue
            zh_file, en_file = (f, pair) if '/zh_CN/' in f else (pair, f)
            pairs_to_check.append((en_file, zh_file))

    for en_file, zh_file in pairs_to_check:
        reformat_target_file_by_src_file(en_file, zh_file)

    if skipped_disabled:
        print(f'Skipped {len(skipped_disabled)} disabled file(s) in {args.translate_config}:')
        for f in skipped_disabled:
            print(f'  - {f}')

    if unregistered_files:
        print(f'\033[33mNote: {len(unregistered_files)} file(s) not listed in {args.translate_config} (still checked):\033[0m')
        for f in unregistered_files:
            print(f'  - {f}')

    if skipped_single_side:
        print(f'Skipped {len(skipped_single_side)} single-side changed file(s) (counterpart not modified yet):')
        for f in skipped_single_side:
            print(f'  - {f}')

    if missing_counterparts:
        print('\033[33mWarning: missing counterpart file(s):\033[0m')
        for src, dst in missing_counterparts:
            print(f'  - {src} <-> {dst}')

    if ERROR_FILES:
        print('\033[31mInconsistent line numbers between zh_CN and en (first mismatch line):\033[0m')
        for error_file, line_no in sorted(ERROR_FILES.items()):
            print(f'\033[31m  {error_file}  (line {line_no})\033[0m')
        sys.exit(1)

    print(f'OK: checked {len(pairs_to_check)} EN/zh_CN .rst pair(s), no line misalignment found.')


if __name__ == '__main__':
    main()
