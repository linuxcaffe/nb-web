#!/usr/bin/env python3
"""nb-web — Flask backend for nb note-taking web interface."""

import collections
import contextlib
import copy
import fnmatch
import functools
import json
import errno
import fcntl
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

try:
    import yaml as _yaml
    _YAML_OK = True
except ImportError:
    _YAML_OK = False

import csv
import io
import secrets
import shlex
import shutil
import socket
import zipfile

from flask import Flask, Response, jsonify, redirect, request, send_file, send_from_directory, session
from flask_sock import Sock

from flask.json.provider import DefaultJSONProvider
import datetime as _dt


class _JSONProvider(DefaultJSONProvider):
    """Dates as written. YAML reads an unquoted `date: 2026-07-15` as a date, which Flask's
    default writes as 'Wed, 15 Jul 2026 00:00:00 GMT' (every frontmatter date in the UI looked
    like that until 2026-10-06; test_json_dates.py)."""
    sort_keys = False                                  # preserve document key order

    @staticmethod
    def default(o):
        if isinstance(o, (_dt.date, _dt.datetime, _dt.time)):
            return o.isoformat()
        return DefaultJSONProvider.default(o)


app = Flask(__name__, static_folder='.', static_url_path='')
app.json = _JSONProvider(app)
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50 MB upload limit
sock = Sock(app)

NB_BIN  = os.environ.get('NB_BIN', 'nb')
NB_DIR  = Path(os.environ.get('NB_DIR', Path.home() / '.nb'))
HOST    = os.environ.get('NB_WEB_HOST', '127.0.0.1')
PORT    = int(os.environ.get('NB_WEB_PORT', 5001))
DEBUG   = os.environ.get('NB_WEB_DEBUG', '').lower() in ('1', 'true', 'yes')

GLOBAL_TEMPLATES_DIR = NB_DIR / '.templates'
CHECK_DIR             = NB_DIR / '.checks'
WEB_DIR              = NB_DIR / '.web'
WEB_PLUGINS_DIR      = WEB_DIR / 'plugins'
CMDS_FILE            = Path(__file__).parent / 'cmds.txt'

_RE_HEADING       = re.compile(r'^#{1,6}(\s|$)')   # true MD heading; bare #tag is not a heading
_RE_NOTEBOOK_NAME = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9 ._-]*$')

def _check_notebook(name: str) -> str:
    """Return name unchanged if safe; raise ValueError if it could escape NB_DIR."""
    if not name or not _RE_NOTEBOOK_NAME.match(name):
        raise ValueError(f'Invalid notebook name: {name!r}')
    return name
_RE_FENCE    = re.compile(r'^```')            # fenced code block opening/closing line

def _first_excerpt_line(body: str, meta: dict) -> str:
    """Return the best single-line excerpt for a note body.

    Priority: caption → phone (contact notes) → email → first body line.
    Entire fenced blocks are skipped so ` ```csv ` doesn't show as an excerpt.
    """
    if meta.get('caption'):
        return str(meta['caption'])[:120]
    for field in ('desc', 'phone', 'email'):
        val = meta.get(field)
        if val:
            first = next(iter(val.values()), None) if isinstance(val, dict) else str(val)
            if first:
                return str(first)[:120]
    in_fence = False
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if _RE_FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line and not _RE_HEADING.match(line) and not line.startswith('<!--'):
            return line[:120]
    return ''

# Startup stamp — visible in menu so you can confirm a restart happened
from datetime import datetime
_STARTED_AT = datetime.now().strftime('%m-%d %H:%M')

# ---------------------------------------------------------------------------
# Settings (settings.json — persisted, editable via /api/nb-settings)
# ---------------------------------------------------------------------------

_SETTINGS_PATH = Path(__file__).parent / 'nb-settings.json'

_SETTINGS_SCHEMA = {
    'hledger_web_cmd': {'type': str,  'default': '',
                        'coerce': lambda v: str(v).strip()},
    'hledger_terminal':{'type': bool, 'default': False,
                        'coerce': lambda v: bool(v)},
    'tw_web_cmd':      {'type': str,  'default': '',
                        'coerce': lambda v: str(v).strip()},
    'tw_terminal':     {'type': bool, 'default': False,
                        'coerce': lambda v: bool(v)},
    # tw-web's address as the *browser* reaches it (tw-nb-interop M6: nb-web frames its
    # /embed-add; M7: the tw block opens it). scheme://host[:port] plus an optional plain path
    # (the bundle's /tw); anything else reads as unset.
    'tw_web_url':      {'type': str,  'default': '',
                        'coerce': lambda v: _web_base(v)},
    'pty_height':      {'type': int,  'default': 320,
                        'coerce': lambda v: max(60, min(1200, int(v)))},
    'pty_init':        {'type': str,  'default': '',
                        'coerce': lambda v: str(v).strip()},
    'pty_cwd':         {'type': str,  'default': '',
                        'coerce': lambda v: str(v).strip()},
    'import_max_mb':   {'type': int,  'default': 25,
                        'coerce': lambda v: max(1, min(500, int(v)))},
    'import_max_files':{'type': int,  'default': 20,
                        'coerce': lambda v: max(1, min(200, int(v)))},
    'git_repos':        {'type': dict, 'default': {},
                        'coerce': lambda v: {
                            str(k): str(Path(os.path.expanduser(str(p))).resolve())
                            for k, p in (v.items() if isinstance(v, dict) else {}.items())
                        }},
    'notebook_prefs':     {'type': dict, 'default': {},
                            'coerce': lambda v: v if isinstance(v, dict) else {}},
    'vcf_source':         {'type': str, 'default': '~/Downloads/contacts.vcf',
                            'coerce': lambda v: str(v).strip()},
    'contact_tag':        {'type': str, 'default': 'djp',
                            'coerce': lambda v: str(v).strip().lstrip('#')},
    'plugin_prefs':       {'type': dict, 'default': {},
                            'coerce': lambda v: v if isinstance(v, dict) else {}},
    'plugins':            {'type': list, 'default': [],
                            'coerce': lambda v: [
                                {
                                    'url':      str(p.get('url', '')),
                                    'name':     str(p.get('name', '')),
                                    'enabled':  bool(p.get('enabled', True)),
                                    'type':     str(p.get('type', 'plugin')),
                                    'homepage': str(p.get('homepage', '')),
                                }
                                for p in v if isinstance(p, dict) and p.get('url')
                            ] if isinstance(v, list) else []},
}

# scheme://host[:port], then optional plain path segments (a proxy prefix such as /tw: tw-web
# beside nb-web on one origin, tw-nb-interop M7). No query, fragment, '.'/'..' or odd characters:
# the value goes into an iframe src and the frame's postMessage origin check.
_ORIGIN_RE = re.compile(r'(https?)://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(:[0-9]{1,5})?'
                        r'((?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._~-]+)*)/?')

def _web_base(v):
    """`scheme://host[:port][/path]` from v (a trailing / dropped), or '' if v is anything else."""
    m = _ORIGIN_RE.fullmatch(str(v or '').strip())
    return f'{m.group(1)}://{m.group(2).lower()}{m.group(3) or ""}{m.group(4)}' if m else ''

def _load_settings():
    out = {k: m['default'] for k, m in _SETTINGS_SCHEMA.items()}
    try:
        if _SETTINGS_PATH.exists():
            saved = json.loads(_SETTINGS_PATH.read_text())
            for key, meta in _SETTINGS_SCHEMA.items():
                if key in saved:
                    out[key] = meta['coerce'](saved[key])
    except Exception:
        pass
    return out

def _save_settings(patch):
    existing = {}
    try:
        if _SETTINGS_PATH.exists():
            existing = json.loads(_SETTINGS_PATH.read_text())
    except Exception:
        pass
    existing.update(patch)
    text = json.dumps(existing, indent=2) + '\n'
    # Atomic temp-file + rename where possible. In the container the file is a
    # single-file bind mount inside read-only /app: mkstemp there fails (EROFS)
    # and renaming over a mount point fails (EBUSY), so write in place instead.
    try:
        fd, tmp = tempfile.mkstemp(dir=_SETTINGS_PATH.parent, prefix='.nb-settings.')
    except OSError:
        _SETTINGS_PATH.write_text(text)
        return
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        os.rename(tmp, str(_SETTINGS_PATH))
    except OSError as e:
        try: os.unlink(tmp)
        except Exception: pass
        if e.errno not in (errno.EBUSY, errno.EXDEV, errno.EROFS, errno.EPERM, errno.EACCES):
            raise
        _SETTINGS_PATH.write_text(text)
    except Exception:
        try: os.unlink(tmp)
        except Exception: pass
        raise

_settings = _load_settings()


def _effective_setting(key, default=None):
    """Read a portable config key from ~/.nb/.nb.md."""
    val = _global_config().get(key)
    return val if val is not None else default


def _cb_write_allowed(block_type):
    """Return True if the current session user meets the write level for block_type."""
    level = (_effective_setting('codeblock_access') or {}).get(block_type, {}).get('write')
    if not level:
        return True
    user = session.get('user', {})
    return _level_gte(user.get('level', ''), level)


# ---------------------------------------------------------------------------
# Template variable resolution
# ---------------------------------------------------------------------------

_weather_cache: dict = {}   # keyed by location string; '' = global/no-location (server-guessed)
_check_cache:    dict = {}   # (script, selector) -> {'result': dict, 'ts': float}
_CHECK_CACHE_TTL = 30        # seconds; force=True bypasses

def _fetch_weather(location: str = '') -> str:
    """Fetch a wttr.in one-liner, cached 1h per location ('' = server-guessed default)."""
    key = location.strip()
    cached = _weather_cache.get(key)
    if cached and time.time() - cached['ts'] < 3600:
        return cached['value']
    try:
        import urllib.request, urllib.parse
        place = urllib.parse.quote(key.replace(' ', '+'), safe='+,') if key else ''
        url = f'https://wttr.in/{place}?format=%c+%C,+%t+(feels+%f),+%h+humidity,+%w&m'
        req = urllib.request.Request(url, headers={'User-Agent': 'curl/7.88'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            result = resp.read().decode('utf-8', errors='replace').strip()
        _weather_cache[key] = {'value': result, 'ts': time.time()}
        return result
    except Exception:
        return '(weather unavailable)'


def _resolve_location_address(notebook: str, alias: str) -> 'str | None':
    """Look up a cine location note by its alias: field; return its address: field, or None."""
    loc_dir = NB_DIR / notebook / 'locations'
    if not loc_dir.is_dir():
        return None
    for f in sorted(loc_dir.glob('*.md')):
        try:
            meta, _ = parse_frontmatter(f.read_text(errors='replace'))
        except Exception:
            continue
        if str(meta.get('alias', '') or '').strip().lower() == alias.strip().lower():
            return str(meta.get('address', '') or '').strip() or None
    return None


def _resolve_template_vars(text: str, title: str = '', tags: str = '', content: str = '',
                            extra_vars: dict = None) -> str:
    """Resolve {{placeholders}} in a template before note creation.

    Handled builtin vars: {{title}}, {{input}} (alias for title — whatever the
    user typed in the title/input field), {{tags}}, {{content}}, {{date}},
    {{day}}, {{time}}, {{weather}} (triggers a wttr.in fetch only if present).

    extra_vars: optional {name: value} dict for arbitrary custom fields beyond
    the builtin set — e.g. a scaffolding wizard's own collected form values
    (client_slug, rate, billing_type, ...). Two extra placeholder shapes
    beyond a bare {{field}}: {{field|default}} (falls back to the literal
    default when the field's value is empty) and {{field:opt1|opt2}} (a
    fixed-option field for the caller's own dropdown rendering — the option
    list itself isn't consulted here, the submitted value is used as-is).

    Substitution is done per known field name (one targeted regex per
    extra_vars key), not by first scanning the whole text for every {{...}}
    then replacing found tokens — a generic scan can't tell where a nested
    {{...}} inside an unrelated {{provider: query}} inline-query block
    (e.g. "{{hledger: bal Assets:AR:{{client_slug|personal}}}}") actually
    closes, and silently fails to find (and therefore never resolves) a field
    used *only* in that nested position. Searching for one known field name
    at a time, bounded by [^{}] so the match can't cross into a different
    brace pair, sidesteps the ambiguity entirely — verified against exactly
    this nested case before relying on it."""
    now = datetime.now()
    subs = {
        '{{title}}':   title,
        '{{name}}':    title,   # alias used in notebook-scoped templates
        '{{input}}':   title,   # same value — name signals "inject the user's input here"
        '{{tags}}':    tags,
        '{{content}}': content,
        '{{date}}':    now.strftime('%Y-%m-%d'),
        '{{day}}':     now.strftime('%A, %B %-d, %Y'),
        '{{time}}':    now.strftime('%H:%M'),
    }
    if '{{weather}}' in text:
        subs['{{weather}}'] = _fetch_weather()
    for k, v in subs.items():
        text = text.replace(k, v)

    if extra_vars:
        for name, val in extra_vars.items():
            val = '' if val is None else str(val)
            pattern = re.compile(r'\{\{' + re.escape(str(name)) + r'(?:\|([^{}]*)|:[^{}]*)?\}\}')
            text = pattern.sub(lambda m, val=val: val if val else (m.group(1) or ''), text)
    return text
try:
    _GIT_REV = subprocess.run(
        ['git', 'rev-parse', '--short', 'HEAD'],
        capture_output=True, text=True,
        cwd=str(Path(__file__).parent),
    ).stdout.strip() or '—'
except Exception:
    _GIT_REV = '—'


@app.after_request
def _dev_no_cache(response):
    """Prevent stale JS/CSS during development."""
    if request.path.endswith(('.js', '.css')):
        response.headers['Cache-Control'] = 'no-cache, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
    return response


# ---------------------------------------------------------------------------
# nb CLI helpers
# ---------------------------------------------------------------------------

def run_nb(*args, input_text=None, readonly=False):
    """Run nb with args; return {'stdout', 'stderr', 'returncode'}.

    Deliberately does NOT pass --no-color as a trailing CLI arg. nb.sh's own
    arg parsers for several subcommands (confirmed directly in nb.sh's
    source for `index reconcile`/`rebuild`: any unrecognized trailing token
    silently overwrites the folder-path argument) treat a stray trailing
    flag as a positional override, not noise to ignore — appending
    --no-color unconditionally here previously meant *every* run_nb() call
    across the app carried that risk, not just the one call site index
    reconcile was already special-cased to avoid. Root-caused live
    2026-08-31 after this exact bug wiped ~/.nb/djp's own root .index a
    second time (first incident: 2026-07-07, see _nb_index_reconcile's
    docstring) — this removes the whole bug class at its one shared source
    instead of patching call sites one at a time as they're individually
    discovered.

    The env var below does NOT replace --no-color as color suppression —
    confirmed false 2026-09-01, corrected from an earlier version of this
    docstring that claimed it did. nb.sh never reads NO_COLOR at all
    (grepped the whole source, zero hits); its own _COLOR_ENABLED defaults
    to 1 unconditionally (nb.sh:907) regardless of tty/pipe, and is only
    ever cleared by the literal --no-color flag this function deliberately
    doesn't pass. Real symptom: `nb notebooks --names` still wraps the
    CURRENT notebook's name in raw ANSI codes even under this env var,
    which broke api_notebooks()'s JSON response until it was fixed to
    strip_ansi() the output (nb-web CLAUDE.md invariant 46). Kept in the
    env anyway since it's harmless and matches the informal NO_COLOR
    convention other tools do honor — but any new run_nb() call site whose
    output will be parsed as data (not just relayed as human-readable text)
    must defensively strip_ansi() it, the same as several existing call
    sites already do; don't rely on this env var to have done that job.
    """
    cmd = [NB_BIN] + list(args)
    with _nb_lock():   # never two nb at once (invariant 72)
        result = subprocess.run(
            cmd,
            capture_output=True, text=True,
            input=input_text if input_text is not None else '',
            # NB_LOCK_HELD: we hold the lock, so a plugin that takes it (tw.nb-plugin)
            # must not wait on its own parent
            env={**os.environ, 'NO_COLOR': '1', 'NB_LOCK_HELD': '1'},
        )
    return {
        'stdout':     result.stdout.strip(),
        'stderr':     result.stderr.strip(),
        'returncode': result.returncode,
    }


def _nb_lock_path():
    p = NB_DIR / '.logs' / 'nb-web-nb.lock'
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextlib.contextmanager
def _nb_lock():
    """Run one `nb` at a time. Every nb run reconciles its notebook's .index and commits whatever
    is uncommitted; two at once can leave .index empty (2026-10-06: features/.index emptied by two
    concurrent `nb show` calls; reproduced with plain shell `nb`, invariant 72). An flock on a file,
    not a threading.Lock, so it also holds across processes: a dev server and the container on
    the same ~/.nb, the check sweep. nb run by hand in a terminal doesn't take it."""
    with open(_nb_lock_path(), 'a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _nb_index_reconcile(path):
    """Run `nb index reconcile <path>` directly, own subprocess call rather
    than run_nb(). Originally written this way because run_nb() used to
    append an unconditional trailing `--no-color`, which `_index()`'s
    reconcile arg-parser (only recognizes `--ancestors`/`--commit`/
    `--checkpoint`) silently treated as an override for the folder-path
    argument that came before it -- reconciling the wrong (nonexistent)
    path instead of `path`. Confirmed root cause of a real ~/.nb/djp
    corruption incident, 2026-07-07 (see feedback_test_isolation_subprocess_env
    memory for the unrelated but similarly-shaped pytest bug found the same
    day) -- and again, 2026-08-31, the same class of bug via a different
    run_nb() call site during the same djp notebook's real production use
    (see run_nb()'s own docstring, corrected 2026-09-01 -- NO_COLOR=1 does
    NOT actually suppress nb's own color output; nb.sh never reads that env
    var at all, and defaults color on regardless of tty/pipe). run_nb() no
    longer passes --no-color at all as of the second incident, for the
    arg-parser-safety reason explained there. This function's own result is
    discarded (no return, no strip_ansi() needed) — it exists purely to run
    `index reconcile` as a side effect, so any stray ANSI codes in its
    output are harmless by construction, unlike api_notebooks()'s use of
    `nb notebooks --names` output as actual JSON data.
    """
    with _nb_lock():   # invariant 72
        subprocess.run([NB_BIN, 'index', 'reconcile', str(path)],
                       capture_output=True, text=True,
                       env={**os.environ, 'NO_COLOR': '1'})


def nb_ok(r):
    return r['returncode'] == 0


# ---------------------------------------------------------------------------
# File-system helpers (fast reads; writes always go through CLI)
# ---------------------------------------------------------------------------

def _safe_notebook(name: str) -> str | None:
    """Return name if it's a safe single path component, else None.

    Guards against path traversal via notebook=../../etc in URL params.
    """
    if not name or '/' in name or '\\' in name or name.startswith('.'):
        return None
    # Reject quotes, shell metacharacters, and path traversal
    if any(c in name for c in ('"', "'", '`', '$', '!', '?', '*', '&', '|', ';', '<', '>', '(', ')')):
        return None
    if Path(name).parts != (name,):
        return None
    return name


def nb_dir_for(notebook):
    return NB_DIR / notebook


_index_cache: dict = {}   # (notebook, folder) -> (mtime, [filenames])

def read_index(notebook, folder=''):
    """Return ordered list of filenames from .index for a notebook/folder."""
    path = nb_dir_for(notebook) / folder / '.index'
    if not path.exists():
        return []
    try:
        mtime = path.stat().st_mtime
        key = (notebook, folder)
        hit = _index_cache.get(key)
        if hit and hit[0] == mtime:
            return hit[1]
        # Keep blank lines — nb counts every line (including blanks) as an ID position.
        lines = [l.strip() for l in path.read_text().splitlines()]
        _index_cache[key] = (mtime, lines)
        return lines
    except OSError:
        return []


# Parsed YAML frontmatter, keyed by the frontmatter text itself: an edited file is just a new
# key, so nothing needs invalidating. One /api/note re-parsed the same config files ~30 times
# (docs:dev/dev-render-pipeline.md bottleneck 7). Callers get deep copies, because many merge
# into the dicts they're given.
_FM_CACHE = collections.OrderedDict()
_FM_CACHE_MAX = 2048
_FM_CACHE_LOCK = threading.Lock()


def _yaml_frontmatter(block):
    with _FM_CACHE_LOCK:
        hit = _FM_CACHE.get(block)
        if hit is not None:
            _FM_CACHE.move_to_end(block)
    if hit is not None:
        return copy.deepcopy(hit)
    parsed = _yaml.safe_load(block)
    if isinstance(parsed, dict):
        with _FM_CACHE_LOCK:
            _FM_CACHE[block] = copy.deepcopy(parsed)
            while len(_FM_CACHE) > _FM_CACHE_MAX:
                _FM_CACHE.popitem(last=False)
    return parsed


def parse_frontmatter(text):
    """Return (meta_dict, body_str) from a markdown file.

    Handles two layouts:
      - standard: starts with ---\\nyaml\\n---
      - nb legacy: starts with # Title\\n\\n---\\nyaml\\n---
    """
    meta = {}
    # Strip a leading heading line that nb used to prepend before the YAML block
    fm_text = text
    if not text.startswith('---'):
        lines = text.splitlines(keepends=True)
        if lines and lines[0].startswith('# '):
            rest = ''.join(lines[1:]).lstrip()
            if rest.startswith('---'):
                fm_text = rest
    if fm_text.startswith('---'):
        end = fm_text.find('\n---', 3)
        if end != -1:
            block = fm_text[3:end].strip()
            if _YAML_OK:
                try:
                    parsed = _yaml_frontmatter(block)
                    if isinstance(parsed, dict):
                        meta = parsed
                except Exception:
                    pass
            if not meta:
                for line in block.splitlines():
                    if ':' in line:
                        k, _, v = line.partition(':')
                        v = v.strip()
                        # a value's own quotes, but not `"yes" or "no"`
                        if len(v) > 1 and v[0] in '"\'' and v[-1] == v[0] and v[0] not in v[1:-1]:
                            v = v[1:-1]
                        meta[k.strip()] = v
            text = fm_text[end + 4:].lstrip()
    return meta, text


# ---------------------------------------------------------------------------
# Auth — session login; users are .md files in ~/.nb/.users/
# ---------------------------------------------------------------------------

from werkzeug.security import check_password_hash, generate_password_hash

USERS_DIR  = NB_DIR / '.users'
LEVELS     = ['guest', 'user', 'office', 'admin', 'tech']
DOTFOLDERS = ['.users', '.tools', '.changes', '.images', '.rules', '.lib', '.checks']
# Dot-folders that hold accounts or code the server runs. Reading .users gives every password
# hash and writing it any account's level; a script in .checks/.lib/.tools runs on the server, so
# writing one is a shell. Below tech, either is a way to become tech, so both are tech-only, as
# the terminal is (invariant 77). The rest stay admin (2026-10-13, invariant 80).
_DOT_TECH_READ  = {'.users'}
_DOT_TECH_WRITE = {'.users', '.checks', '.lib', '.tools'}


def _dot_level(folder, write=False):
    """The level needed to read (or write) a file in dot-folder `folder`."""
    return 'tech' if folder in (_DOT_TECH_WRITE if write else _DOT_TECH_READ) else 'admin'

_SECRET_FILE = Path(__file__).parent / '.flask_secret'

def _get_secret_key():
    if _SECRET_FILE.exists():
        return _SECRET_FILE.read_text().strip()
    import secrets as _secrets
    key = _secrets.token_hex(32)
    _SECRET_FILE.write_text(key + '\n')
    _SECRET_FILE.chmod(0o600)
    return key

app.secret_key = _get_secret_key()

# Persistent local API token -- for standalone desktop scripts (nb-new-item,
# etc.) that call nb-web's HTTP API directly, outside any browser session.
# Same pattern as _get_secret_key(): generated once, stored 0600 next to
# app.py. Not a per-user credential -- scripts run as whoever is at the
# keyboard on this single-user machine, so the token maps to a fixed
# account (NB_WEB_API_USER, default 'djp') rather than being minted per login
# like the short-lived MCP token.
_API_TOKEN_FILE = Path(__file__).parent / '.api_token'
API_TOKEN_USER  = os.environ.get('NB_WEB_API_USER', 'djp')

def _get_api_token():
    if _API_TOKEN_FILE.exists():
        return _API_TOKEN_FILE.read_text().strip()
    key = secrets.token_hex(32)
    _API_TOKEN_FILE.write_text(key + '\n')
    _API_TOKEN_FILE.chmod(0o600)
    return key

API_TOKEN = _get_api_token()

_RE_USERNAME = re.compile(r'^[a-zA-Z0-9_.-]+$')

def _load_user(username):
    """Return user dict from ~/.nb/.users/<username>.md frontmatter, or None."""
    if not username or not _RE_USERNAME.match(username):
        return None
    path = USERS_DIR / f'{username}.md'
    if not path.exists():
        return None
    try:
        meta, _ = parse_frontmatter(path.read_text())
        nbs = meta.get('notebooks')
        return {
            'username':      username,
            'name':          str(meta.get('name', username)),
            'level':         str(meta.get('level', 'user')),
            'notebooks':     list(nbs) if isinstance(nbs, (list, tuple)) else [],
            'password_hash': str(meta.get('password_hash', '')),
        }
    except Exception:
        return None

def _load_user_by_name(display_name):
    """Find a user whose name: field matches display_name (case-insensitive)."""
    if not USERS_DIR.exists():
        return None
    needle = display_name.strip().lower()
    for path in USERS_DIR.glob('*.md'):
        stem = path.stem
        if not _RE_USERNAME.match(stem):
            continue
        try:
            meta, _ = parse_frontmatter(path.read_text())
            if str(meta.get('name', '')).lower() == needle:
                nbs = meta.get('notebooks')
                return {
                    'username':      stem,
                    'name':          str(meta.get('name', stem)),
                    'level':         str(meta.get('level', 'user')),
                    'notebooks':     list(nbs) if isinstance(nbs, (list, tuple)) else [],
                    'password_hash': str(meta.get('password_hash', '')),
                }
        except Exception:
            continue
    return None

def _level_gte(have, need):
    try:
        return LEVELS.index(have) >= LEVELS.index(need)
    except ValueError:
        return False

def _global_config():
    """Read ~/.nb/.nb.md and return its frontmatter dict."""
    cfg = NB_DIR / '.nb.md'
    if not cfg.exists():
        return {}
    try:
        meta, _ = parse_frontmatter(cfg.read_text())
        return meta
    except Exception:
        return {}


def _collect_cascading_tokens(key, notebook, note_path):
    """Union all `key`: values from global → notebook → folder configs.

    Shared by check_add: (accumulates additions to the effective check set)
    and check_skip: (accumulates exclusions from it) — both never override,
    always union across every level so more-specific configs extend rather
    than replace the base set. Returns a deduplicated space-separated
    string of prefixes/names.
    """
    def _read_raw(path):
        try:
            meta, _ = parse_frontmatter(Path(path).read_text())
            return meta
        except Exception:
            return {}

    def _extract(meta):
        val = meta.get(key)
        if not val:
            return []
        if isinstance(val, list):
            return [str(v).strip() for v in val if v]
        return str(val).strip().split()

    tokens = []
    tokens.extend(_extract(_read_raw(NB_DIR / '.nb.md')))

    nb_cfg = NB_DIR / notebook / f'.{notebook}.md'
    tokens.extend(_extract(_read_raw(nb_cfg)))

    nb_root = NB_DIR / notebook
    try:
        folder = Path(note_path)
        if folder.is_file():
            folder = folder.parent
        folder_layers = []
        current = folder
        while True:
            if not str(current).startswith(str(nb_root)) or current == nb_root:
                break
            cfg_file = current / f'.{current.name}.md'
            if cfg_file.exists():
                folder_layers.append(_extract(_read_raw(cfg_file)))
            current = current.parent
        for layer in reversed(folder_layers):
            tokens.extend(layer)
    except Exception:
        pass

    seen = {}
    for t in tokens:
        if t:
            seen[t] = None
    return ' '.join(seen.keys())


def _collect_check_add(notebook, note_path):
    """Union all check_add: values from global → notebook → folder configs.

    Unlike check: (which overrides), check_add: accumulates across every
    level so more-specific configs extend rather than replace the base set.
    """
    return _collect_cascading_tokens('check_add', notebook, note_path)


def _collect_check_skip(notebook, note_path):
    """Union all check_skip: values from global → notebook → folder configs.

    Subtracted from the resolved (check: ∪ check_add:) set at render time —
    see main.js _virtualTestPrefix. A skip entry ending in '-' excludes any
    token in that family (exact family-glob token, or any individual script
    name sharing the prefix); an exact entry excludes only that exact token.
    """
    return _collect_cascading_tokens('check_skip', notebook, note_path)


# ---------------------------------------------------------------------------
# Which check scripts apply to a note -- server-side, so the sweep can run
# without a browser (check sweep v2, step 2: claude:check_sweep_v2_design_2026-10-02).
# _note_check_tokens is a deliberate line-for-line twin of main.js's
# _virtualTestPrefix, down to JavaScript's String() conversions; nb-web-tests
# test_check_resolution.py runs the real JS in Node on the same inputs and
# fails on any difference. Change both together, or neither.
# ---------------------------------------------------------------------------

def _js_str(v):
    """String(v) as JavaScript renders it (true -> 'true', null -> 'null',
    arrays comma-joined with null elements empty, 5.0 -> '5')."""
    if v is None:
        return 'null'
    if v is True:
        return 'true'
    if v is False:
        return 'false'
    if isinstance(v, list):
        return ','.join('' if x is None else _js_str(x) for x in v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _js_truthy(v):
    """JavaScript truthiness for config values ([] and {} are truthy there)."""
    if v is None or v is False or v == '':
        return False
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0:
        return False
    return True


def _split_check_tokens(text):
    return [t for t in re.split(r'[\s,]+', text.strip()) if t]


def _note_check_tokens(meta, effective_checks, effective_check_add, effective_check_skip):
    """The check tokens (script names and/or 'family-' prefixes) for a note.

    A note's own check: wins outright -- even when null or empty, which
    suppresses the inherited set; otherwise the config chain's value applies.
    check_add: (note + every config level) is unioned in; check_skip: (same)
    is subtracted, a skip ending in '-' removing that family token and every
    token that starts with it. Order preserved, duplicates dropped.
    """
    raw = meta['check'] if 'check' in meta else effective_checks
    if raw is None or raw == '' or raw is False:
        base = []
    elif isinstance(raw, list):
        base = [t for t in (_js_str(x).strip() for x in raw) if t]
    else:
        base = _split_check_tokens(_js_str(raw))

    add_raw = ' '.join(_js_str(x) for x in (meta.get('check_add'), effective_check_add) if _js_truthy(x))
    tokens = list(dict.fromkeys(base + _split_check_tokens(add_raw)))
    if not tokens:
        return []

    skip_raw = ' '.join(_js_str(x) for x in (meta.get('check_skip'), effective_check_skip) if _js_truthy(x))
    skips = _split_check_tokens(skip_raw)

    def skipped(tok):
        return any((tok == sk or tok.startswith(sk)) if sk.endswith('-') else tok == sk for sk in skips)

    return [t for t in tokens if not skipped(t)]


def _effective_check_inputs(notebook, note_path, chain=None):
    """(effective_checks, effective_check_add, effective_check_skip) for a note
    -- exactly what /api/note returns to the browser. `chain` is the note's
    merged _folder_config if the caller already has it."""
    if chain is None:
        chain = _folder_config(notebook, note_path) if notebook else {}
    checks = chain.get('check') if chain.get('check') is not None else chain.get('checks')
    if not notebook:
        return checks, '', ''
    return checks, _collect_check_add(notebook, note_path), _collect_check_skip(notebook, note_path)


def _effective_check_tokens(notebook, note_path, meta, chain=None):
    """Check tokens for one note from its own frontmatter plus the config chain."""
    return _note_check_tokens(meta, *_effective_check_inputs(notebook, note_path, chain))


def _check_family_scripts(prefix):
    """Sorted script names in CHECK_DIR for a 'family-' prefix ([] if the
    prefix is unsafe or there's no CHECK_DIR)."""
    if '/' in prefix or '\\' in prefix or prefix.startswith('.') or not CHECK_DIR.is_dir():
        return []
    return sorted(p.name for p in CHECK_DIR.glob(f'{prefix}*.sh'))


def _expand_check_tokens(tokens):
    """Tokens -> script file names. A family ('nb-') becomes its scripts, sorted,
    at its own position; an exact name is normalised to .sh and kept even if
    the file is missing (running it reports that). Duplicates appear once."""
    scripts = []
    for tok in tokens:
        if tok.endswith('-'):
            scripts.extend(_check_family_scripts(tok))
        else:
            scripts.append(tok if tok.endswith('.sh') else f'{tok}.sh')
    return list(dict.fromkeys(scripts))


def _collect_cfg_attr_add(notebook, note_path):
    """Union all cfg_attr_add: values from global → notebook → folder configs.

    Second use of the check_add:/check_skip: accumulate pattern (see
    .rules/checks.md) — cfg:'s org/tree attribute-token list is override-
    replace by default, so a deeper config wanting one more filter chip had
    to restate the whole list; cfg_attr_add: lets it extend instead. Named
    cfg_attr_* rather than cfg_* — plain cfg_skip: already means something
    else entirely (a per-node bool that collapses that node's children in
    the org/tree chart display, see _walk's `skipped` above); reusing the
    name for this unrelated per-note accumulate key would collide.
    """
    return _collect_cascading_tokens('cfg_attr_add', notebook, note_path)


def _collect_cfg_attr_skip(notebook, note_path):
    """Union all cfg_attr_skip: values from global → notebook → folder configs.

    Subtracted from the resolved cfg org/tree attribute-token list at render
    time — see main.js _mergeCfgTokens. See _collect_cfg_attr_add for why
    this isn't named cfg_skip:.
    """
    return _collect_cascading_tokens('cfg_attr_skip', notebook, note_path)


def _collect_help_add(notebook, note_path):
    """Union all help_add: values from global → notebook → folder configs.

    Third use of the check_add:/cfg_attr_add: accumulate pattern. Unlike
    help: (nearest-wins single value/list -- see _effective_help), help_add:
    layers on top of the resolved help list from every level at once, same
    as check_add: layers on top of check:. See _resolve_help_list for how
    the two combine, plus the auto type-derived entry.
    """
    return _collect_cascading_tokens('help_add', notebook, note_path)


_help_topic_cache = {'sig': None, 'topics': []}
_FENCE_LANG_RE = re.compile(r'^\s*(`{3,}|~{3,})\s*([\w-]+)?')


def _help_topic_notebooks():
    """The notebooks whose notes can declare help_for:: .nb.md's help_topics: (a name or a
    list), default docs plus the tour notebook (so its category dashboards, e.g. Basics, take
    part). Topic notes live in docs; a dashboard with help_for: is a category (2026-10-06)."""
    raw = _effective_setting('help_topics')
    if raw is None or raw == '':
        names = ['docs', _features_notebook()]
    else:
        names = raw if isinstance(raw, list) else str(raw).split(',')
    out = []
    for n in names:
        n = str(n).strip().rstrip(':')
        if n and _safe_notebook(n) and n not in out:
            out.append(n)
    return out


def _dashboard_like(t):
    """type: dashboard, or a section (a tour category: a dashboard that knows its neighbours)."""
    return str(t or '') in ('dashboard', 'section')


def _help_topic_ok(user, sel, tmeta):
    """May this user see this help note? Its own access:, under its own notebook's config."""
    return _can_access(user, tmeta, _notebook_config(sel.split(':', 1)[0]))


def _help_topics():
    """Every help-notebook note that declares help_for: -- [(selector, meta, contexts)],
    sorted by selector. Re-read only when one of their .md files changes (a stat walk per call)."""
    files = []
    for nb in _help_topic_notebooks():
        root = NB_DIR / nb
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
            for fn in filenames:
                if fn.endswith('.md') and not fn.startswith('.'):
                    p = Path(dirpath) / fn
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    files.append((nb, str(p), st.st_mtime_ns, st.st_size))
    sig = tuple(sorted(files))
    if _help_topic_cache['sig'] == sig:
        return _help_topic_cache['topics']
    topics = []
    for nb, path, _, _ in sig:
        try:
            meta, _ = parse_frontmatter(Path(path).read_text(errors='replace'))
        except Exception:
            continue
        raw = meta.get('help_for')
        if not raw:
            continue
        ctxs = raw if isinstance(raw, list) else str(raw).split(',')
        ctxs = {str(c).strip().lower() for c in ctxs if str(c).strip()}
        rel = Path(path).relative_to(NB_DIR / nb).as_posix()
        topics.append((f'{nb}:{rel}', meta, ctxs))
    topics.sort(key=lambda t: t[0])
    _help_topic_cache.update(sig=sig, topics=topics)
    return topics


def _help_for_matches(meta, body, notebook, itype, inherited_keys=(), note_path=None):
    """Selectors of docs: topics whose help_for: names one of this note's contexts, in
    context order: file (globs on its filename), type, codeblock langs (body order),
    frontmatter keys (FM order), notebook. Topics the current user can't access are left out."""
    topics = _help_topics()
    if not topics:
        return []
    user = session.get('user', {}) if request else {}
    out = []
    # A page about a topic (a features: tour page) leads with that topic's own note.
    own = str(meta.get('topic') or '').strip()
    if own and itype != 'topic':
        for sel, tmeta, _ in topics:
            if str(tmeta.get('topic') or '').strip() == own and _help_topic_ok(user, sel, tmeta):
                out.append(sel)
                break
    # file:<glob> (2026-10-07): filename conventions type: doesn't capture (.x-org.md wizards,
    # -reports pages, sys-*.sh checks). A glob with '/' matches the path in the notebook,
    # otherwise the filename; case-insensitive (contexts are lowercased).
    if note_path is not None:
        p = Path(note_path)
        name = p.name.lower()
        try:
            rel = p.relative_to(NB_DIR / notebook).as_posix().lower() if notebook else name
        except ValueError:
            rel = name
        for sel, tmeta, tctx in topics:
            if sel in out:
                continue
            for c in tctx:
                if c.startswith('file:') and fnmatch.fnmatchcase(rel if '/' in c else name, c[5:]):
                    if _help_topic_ok(user, sel, tmeta):
                        out.append(sel)
                    break
    contexts = []
    if itype:
        contexts.append(f'type:{itype}')
    fence = None
    for line in (body or '').splitlines():
        m = _FENCE_LANG_RE.match(line)
        if not m:
            continue
        if fence is None:
            fence = m.group(1)[0]
            if m.group(2):
                contexts.append(f'block:{m.group(2).lower()}')
        elif m.group(1)[0] == fence and not m.group(2):
            fence = None
    # The note's own keys, then the frontmatter blocks it inherits and shows (a tab strip from
    # its folder config is as much "this note" as its own tabs:).
    contexts += [f'key:{str(k).lower()}' for k in list(meta) + [k for k in inherited_keys if k not in meta]]
    if notebook:
        contexts.append(f'notebook:{notebook.lower()}')
    for ctx in dict.fromkeys(contexts):
        for sel, tmeta, tctx in topics:
            if ctx in tctx and _help_topic_ok(user, sel, tmeta):
                out.append(sel)
    # Specific topics first, then categories (dashboards or sections with help_for:, e.g. Basics).
    cats = {sel for sel, tmeta, _ in topics if _dashboard_like(tmeta.get('type'))}
    return [x for x in out if x not in cats] + [x for x in out if x in cats]


def _features_notebook():
    """The live feature tour's notebook: .nb.md's features_notebook:, default features."""
    return str(_effective_setting('features_notebook') or 'features').strip().rstrip(':')


_CHAPTER_RE = re.compile(r'^\s*\{\{inline:\s*[^:}\s]+:([\w-]+)/([\w-]+)\.md\s*\}\}\s*$', re.M)


@app.route('/api/help/page')
def api_help_page():
    """Topics whose help_for: names a UI context -- ?ctx=page:<name> (the editor, terminal,
    Notebooks page ?), block:<lang> (a codeblock header's ?), key:<frontmatter key>; ?name=<page>
    is page:<name> -- and the help_header to show above them (for ?notebook=, else the global
    one). Topics the user can't open are left out."""
    ctx = request.args.get('ctx', '').strip().lower()
    if not ctx:
        ctx = 'page:' + request.args.get('name', '').strip().lower()
    if not re.fullmatch(r'(page|block|key):[a-z0-9_-]+', ctx):
        return jsonify({'error': 'invalid context'}), 400
    user = session.get('user', {})
    topics = [sel for sel, tmeta, tctx in _help_topics()
              if ctx in tctx and _help_topic_ok(user, sel, tmeta)]
    nb = request.args.get('notebook', '').strip()
    cfg = _notebook_config(nb) if nb and _safe_notebook(nb) else _global_config()
    return jsonify({'topics': topics, 'help_header': str(cfg.get('help_header') or '')})


@app.route('/api/summary')
def api_summary():
    """{{inline: summary <dashboard>}}: the dashboard as the README shows it -- title, caption,
    intro, then each chapter's docs topic with its ## Summary (dashboard_summary.py, shared with
    .tools/readme-export.py). Chapters and topics the user can't open are left out."""
    import dashboard_summary
    user = session.get('user', {})
    sel = request.args.get('selector', '').strip()
    nb = sel.split(':', 1)[0] if ':' in sel else ''
    path = _selector_disk_path(sel) if nb and _safe_notebook(nb) else None
    if path is None or not path.is_file():
        return jsonify({'error': 'not found'}), 404
    text = path.read_text(errors='replace')
    meta, _ = parse_frontmatter(text)
    if not _can_access(user, meta, _folder_config(nb, path)):
        return jsonify({'error': 'forbidden'}), 403

    read_page, find_topic, read_index, topics_under = _summary_readers(user, nb)
    md = dashboard_summary.dashboard_summary(
        text, read_page, find_topic,
        contents=lambda: dashboard_summary.contents(sel, read_index, read_page, find_topic, topics_under, link='topic'))
    return jsonify({'markdown': md, 'selector': sel, 'notebook': nb})


def _summary_readers(user, nb):
    """The callbacks dashboard_summary.py takes, reading live notes as this user: read_page,
    find_topic, read_index, topics_under (see dashboard_summary.contents). What the user can't
    open reads as missing."""
    def read_page(target):
        s = target if ':' in target else f'{nb}:{target}'
        pnb = s.split(':', 1)[0]
        p = _selector_disk_path(s) if _safe_notebook(pnb) else None
        if p is None or not p.is_file() or not _notebook_in_scope(user, pnb):
            return None
        t = p.read_text(errors='replace')
        m, _ = parse_frontmatter(t)
        return t if _can_access(user, m, _folder_config(pnb, p)) else None

    def find_topic(topic):
        for tsel, tmeta, _ in _help_topics():
            if str(tmeta.get('topic') or '').strip() == topic:
                if not _help_topic_ok(user, tsel, tmeta):
                    return None
                tp = _selector_disk_path(tsel)
                return tsel, tmeta, (parse_frontmatter(tp.read_text(errors='replace'))[1] if tp else '')
        return None

    def read_index(folder_sel):
        fnb, folder = folder_sel.split(':', 1)
        d = (_selector_disk_path(folder_sel) if folder else NB_DIR / fnb) if _safe_notebook(fnb) else None
        if d is None or not d.is_dir() or not _notebook_in_scope(user, fnb):
            return []
        try:
            return (d / '.index').read_text(errors='replace').splitlines()
        except OSError:
            return []

    def topics_under(topic_sel):
        """The help topics in <topic>/ (blocks/fm.md -> blocks/fm/*.md), its .index order first."""
        prefix = topic_sel[:-3] + '/' if topic_sel.endswith('.md') else ''
        found = {t: m for t, m, _ in _help_topics()
                 if prefix and t.startswith(prefix) and '/' not in t[len(prefix):] and _help_topic_ok(user, t, m)}
        order = [prefix + n.strip() for n in read_index(prefix.rstrip('/'))]
        return [(t, found[t]) for t in order if t in found] + sorted((t, m) for t, m in found.items() if t not in order)

    return read_page, find_topic, read_index, topics_under


@app.route('/api/contents')
def api_contents():
    """{{inline: contents}}: a section's pages, nested, in its folder's .index order, linked to
    the tour pages (dashboard_summary.contents; the README links the docs topics instead)."""
    import dashboard_summary
    user = session.get('user', {})
    sel = request.args.get('selector', '').strip()
    nb = sel.split(':', 1)[0] if ':' in sel else ''
    path = _selector_disk_path(sel) if nb and _safe_notebook(nb) else None
    if path is None or not path.is_file() or not _notebook_in_scope(user, nb):
        return jsonify({'error': 'not found'}), 404
    meta, _ = parse_frontmatter(path.read_text(errors='replace'))
    if not _can_access(user, meta, _folder_config(nb, path)):
        return jsonify({'error': 'forbidden'}), 403
    read_page, find_topic, read_index, topics_under = _summary_readers(user, nb)
    md = dashboard_summary.contents(sel, read_index, read_page, find_topic, topics_under)
    return jsonify({'markdown': md, 'selector': sel, 'notebook': nb})


@app.route('/api/section/nav')
def api_section_nav():
    """A section's neighbours, for its header: {prev, up, next}, each {selector, title} or null.
    Sections are <folder>/<folder>.md notes with type: section; their order is the parent
    folder's .index (hand-edited). up is the parent folder's own note (<notebook>.md at the
    root). Sections the user can't open are skipped. The README gets the same line from
    .tools/readme-export.py, in the README's own order."""
    user = session.get('user', {})
    sel = request.args.get('selector', '').strip()
    nb = sel.split(':', 1)[0] if ':' in sel else ''
    path = _selector_disk_path(sel) if nb and _safe_notebook(nb) else None
    if path is None or not path.is_file() or not _notebook_in_scope(user, nb):
        return jsonify({'error': 'not found'}), 404
    out = {'prev': None, 'up': None, 'next': None}

    def readable(p):
        """The note's frontmatter if this user may open it, else None."""
        if not p.is_file():
            return None
        m, _ = parse_frontmatter(p.read_text(errors='replace'))
        return m if _can_access(user, m, _folder_config(nb, p)) else None

    meta = readable(path)
    if meta is None:
        return jsonify({'error': 'forbidden'}), 403
    root = NB_DIR / nb
    folder = path.parent
    if meta.get('type') != 'section' or folder == root or path.stem != folder.name:
        return jsonify(out)

    def entry(p, m):
        rel = p.relative_to(root).as_posix()
        return {'selector': f'{nb}:{rel}', 'title': str(m.get('title') or p.stem)}

    parent = folder.parent
    up = parent / f'{nb if parent == root else parent.name}.md'
    if (m := readable(up)) is not None:
        out['up'] = entry(up, m)
    try:
        names = [n.strip() for n in (parent / '.index').read_text(errors='replace').splitlines()]
    except OSError:
        names = []
    sections = []
    for n in names:
        if not n or n.startswith('.') or '/' in n or n.endswith('.md'):
            continue
        p = parent / n / f'{n}.md'
        if p == path:
            sections.append((p, meta))
        elif (m := readable(p)) is not None and m.get('type') == 'section':
            sections.append((p, m))
    i = next((k for k, (p, _) in enumerate(sections) if p == path), None)
    if i is not None:
        if i > 0:
            out['prev'] = entry(*sections[i - 1])
        if i + 1 < len(sections):
            out['next'] = entry(*sections[i + 1])
    return jsonify(out)


@app.route('/api/help/category')
def api_help_category():
    """A category: a dashboard's topics in its chapter order, for a category line in the ?
    popover: {title, caption, selector, topics: [{topic, label, selector}]}. label is each
    chapter page's title; selector is that topic's note. Name the dashboard with ?selector=
    (any dashboard with help_for:, 2026-10-06) or ?name= (<features_notebook>:<name>/<name>.md)."""
    user = session.get('user', {})
    fnb = _features_notebook()
    sel = request.args.get('selector', '').strip()
    if sel:
        nb = sel.split(':', 1)[0]
        dash = _selector_disk_path(sel)
        if dash is None or not dash.is_file() or not _safe_notebook(nb):
            return jsonify({'error': 'not found'}), 404
    else:
        name = request.args.get('name', '').strip()
        if not re.fullmatch(r'[a-z0-9-]+', name):
            return jsonify({'error': 'invalid category'}), 400
        nb, dash, sel = fnb, NB_DIR / fnb / name / f'{name}.md', f'{fnb}:{name}/{name}.md'
    out = {'features_notebook': fnb, 'selector': sel, 'title': '', 'caption': '', 'topics': []}
    if (not _safe_notebook(nb) or not dash.is_file() or not _notebook_in_scope(user, nb)
            or not _can_access(user, {}, _notebook_config(nb))):
        return jsonify(out)
    text = dash.read_text(errors='replace')
    dmeta, _ = parse_frontmatter(text)
    if not _can_access(user, dmeta, _notebook_config(nb)):
        return jsonify(out)
    out['title'] = str(dmeta.get('title') or dash.stem)
    out['caption'] = str(dmeta.get('caption') or '')
    by_topic = {}
    for tsel, tmeta, _ in _help_topics():
        t = str(tmeta.get('topic') or '').strip()
        if t and t not in by_topic and not _dashboard_like(tmeta.get('type')) and _help_topic_ok(user, tsel, tmeta):
            by_topic[t] = tsel
    folder = dash.parent
    for cat, page in _CHAPTER_RE.findall(text):
        if cat != folder.name:
            continue
        try:
            pmeta, _ = parse_frontmatter((folder / f'{page}.md').read_text(errors='replace'))
        except OSError:
            continue
        topic = str(pmeta.get('topic') or page).strip()
        if topic in by_topic:
            out['topics'].append({'topic': topic, 'label': str(pmeta.get('title') or topic),
                                  'selector': by_topic[topic]})
    return jsonify(out)


def _topic_links(meta):
    """For a note with topic: -- its topic note (help_topics notebook) and its tour page
    (<features_notebook>:<category>/<topic>.md), each only if it exists and the user may open
    it. The topic: and category: come from the note itself (a topic note) or, for a tour page,
    from its topic note."""
    topic = str(meta.get('topic') or '').strip()
    out = {}
    if not topic:
        return out
    user = session.get('user', {})
    doc_sel, doc_meta = None, None
    for sel, tmeta, _ in _help_topics():
        if str(tmeta.get('topic') or '').strip() == topic:
            doc_sel, doc_meta = sel, tmeta
            break
    is_topic_note = str(meta.get('type') or '') == 'topic'
    if doc_sel and not is_topic_note and _help_topic_ok(user, doc_sel, doc_meta):
        out['doc'] = doc_sel
    category = str(meta.get('category') or (doc_meta or {}).get('category') or '').strip()
    fnb = _features_notebook()
    if is_topic_note and category and re.fullmatch(r'[a-z0-9-]+', category) and re.fullmatch(r'[\w-]+', topic):
        page = NB_DIR / fnb / category / f'{topic}.md'
        if page.is_file() and _notebook_in_scope(user, fnb) and _can_access(user, {}, _notebook_config(fnb)):
            out['feature'] = f'{fnb}:{category}/{topic}.md'
    return out


def _resolve_help_list(meta, nb_meta, notebook, note_path, itype, body=None):
    """Combine the three help: sources into the final popover entry list.

    Order: auto type-derived entry (only if a matching .lib/help-type-<type>.md
    actually exists -- avoids every ordinary note firing a wasted fetch for a
    type with no dedicated file) → help_add: cascade union (broadest-first,
    same order _collect_cascading_tokens already produces) → help:'s own
    nearest-wins value/list (the most deliberately-specific layer, shown
    last). Deduplicated, order preserved.

    Returns '' when nothing resolves anywhere, a bare string when exactly one
    source contributes a single value (preserves the pre-help_add scalar
    shape existing callers/tests expect), otherwise a list -- same contract
    _effective_help already had, just fed by three sources instead of one.
    """
    parts = []
    if itype and (NB_DIR / '.lib' / f'help-type-{itype}.md').exists():
        parts.append(itype)
    if body is not None:
        inherited = sorted(k for k in _FM_BLOCK_KEYS if k in (nb_meta or {}) and k not in meta)
        parts.extend(_help_for_matches(meta, body, notebook, itype, inherited, note_path))
    if notebook:
        parts.extend(_collect_help_add(notebook, note_path).split())
    explicit = _effective_help(meta, nb_meta)
    if isinstance(explicit, list):
        parts.extend(explicit)
    elif explicit:
        parts.append(explicit)

    seen = {}
    for p in parts:
        if p:
            seen[p] = None
    result = list(seen.keys())
    if not result:
        return ''
    if len(result) == 1:
        return result[0]
    return result


def _collect_add_org_add(notebook, note_path):
    """Union all add_org_add: values from global → notebook → folder configs.

    Fourth use of the check_add:/cfg_attr_add:/help_add: accumulate pattern —
    bolt-on wizard options alongside whatever _effective_add_org resolves as
    the single default (e.g. a dashboard note's own folder config adding
    `new-report` next to its type's own default tree). See
    _resolve_add_org_list for how the two combine.
    """
    return _collect_cascading_tokens('add_org_add', notebook, note_path)


def _effective_add_org(note_meta, nb_meta, notebook, itype):
    """Resolve the single default org-source name for a note's `[+]` picker.

    Deliberately a *replace* chain, not help:'s union/accumulate shape —
    "which wizard tree is the default add-target for this type" is a
    single-answer question, so each more-specific layer replaces rather
    than adds to the last: note's own `add_org:` FM wins outright; else the
    notebook's own per-type config (`types.<type>.add_org` in
    `.{notebook}.md` — the same `types:` block the Configure Notebook Types
    tab already writes renderer:/access: into, so this reuses an existing
    type-scoped config surface rather than inventing a new one); else,
    if neither is set, auto-derived from the note's own type — the
    org-source name equals the type itself (`.{type}-org.md`), checked for
    existence so a type with no dedicated wizard tree contributes nothing
    (no button) rather than a 404. Accumulating extra options on top of
    whichever of these wins is add_org_add:'s job, not this function's.
    """
    val = note_meta['add_org'] if 'add_org' in note_meta else None
    if val:
        return [str(v).strip() for v in val if v] if isinstance(val, list) else str(val).strip()
    type_cfg = (nb_meta.get('types') or {}).get(itype) or {}
    val = type_cfg.get('add_org')
    if val:
        return [str(v).strip() for v in val if v] if isinstance(val, list) else str(val).strip()
    if itype and notebook and (NB_DIR / notebook / f'.{itype}-org.md').exists():
        return itype
    return ''


def _resolve_add_org_list(meta, nb_meta, notebook, note_path, itype):
    """Combine _effective_add_org's single default with add_org_add:'s
    bolt-on extras into the final `[+]`-picker entry list.

    Default first, then the add_org_add: cascade union (global → notebook →
    folder, same accumulate order _collect_cascading_tokens already
    produces elsewhere). Deduplicated, order preserved.

    Returns '' when nothing resolves anywhere, a bare string when exactly
    one org-source contributes, otherwise a list — same contract
    _resolve_help_list already has.
    """
    parts = []
    default = _effective_add_org(meta, nb_meta, notebook, itype)
    if isinstance(default, list):
        parts.extend(default)
    elif default:
        parts.append(default)
    if notebook:
        parts.extend(_collect_add_org_add(notebook, note_path).split())

    seen = {}
    for p in parts:
        if p:
            seen[p] = None
    result = list(seen.keys())
    if not result:
        return ''
    if len(result) == 1:
        return result[0]
    return result


def _notebook_config(notebook):
    """Read ~/.nb/{notebook}/.{notebook}.md merged over global config."""
    base = _global_config()
    cfg = NB_DIR / notebook / f'.{notebook}.md'
    if not cfg.exists():
        return base
    try:
        meta, _ = parse_frontmatter(cfg.read_text())
        return _merge_configs(base, meta)
    except Exception:
        return base


def _merge_configs(base, override):
    """Merge two config dicts; override wins, recurse into nested dicts."""
    if not override:
        return base
    result = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _merge_configs(result[k], v)
        else:
            result[k] = v
    return result


def _folder_config(notebook, note_path):
    """Return merged config for a note: notebook manifest + folder walk-up.

    Walks from note_path's directory up to the notebook root, collecting
    .{foldername}.md configs. Child folders win over parents, parents win
    over the notebook manifest.
    """
    nb_root = NB_DIR / notebook
    base = _notebook_config(notebook)
    try:
        folder = Path(note_path)
        if folder.is_file():
            folder = folder.parent
    except Exception:
        return base

    # Walk up collecting folder configs (innermost first)
    configs = []
    current = folder
    while True:
        if not str(current).startswith(str(nb_root)) or current == nb_root:
            break
        cfg_file = current / f'.{current.name}.md'
        if cfg_file.exists():
            try:
                meta, _ = parse_frontmatter(cfg_file.read_text())
                configs.append(meta)
            except Exception:
                pass
        current = current.parent

    # Apply outermost→innermost so innermost wins
    result = base
    for cfg in reversed(configs):
        result = _merge_configs(result, cfg)
    return result


def _folder_config_sources(notebook, note_path):
    """Like _folder_config but also returns a {key: nb-relative-path} sources dict."""
    nb_root = NB_DIR / notebook
    try:
        folder = Path(note_path)
        if folder.is_file():
            folder = folder.parent
    except Exception:
        return _notebook_config(notebook), {}

    # Notebook-level config: parent chain is global config only
    try:
        folder.relative_to(nb_root)
    except ValueError:
        base = _global_config()
        return base, {k: '.nb.md' for k in base}

    configs_with_paths = []
    current = folder
    while True:
        if not str(current).startswith(str(nb_root)) or current == nb_root:
            break
        cfg_file = current / f'.{current.name}.md'
        if cfg_file.exists():
            try:
                meta, _ = parse_frontmatter(cfg_file.read_text())
                configs_with_paths.append((meta, str(cfg_file.relative_to(nb_root))))
            except Exception:
                pass
        current = current.parent

    nb_cfg_file = nb_root / f'.{notebook}.md'
    nb_rel = str(nb_cfg_file.relative_to(nb_root)) if nb_cfg_file.exists() else f'.{notebook}.md'

    base = _notebook_config(notebook)
    sources = {k: nb_rel for k in base}
    result = dict(base)
    for meta, rel_path in reversed(configs_with_paths):
        for k, v in meta.items():
            if isinstance(v, dict) and isinstance(result.get(k), dict):
                result[k] = _merge_configs(result[k], v)
            else:
                result[k] = v
            sources[k] = rel_path
    return result, sources


def _effective_access(note_meta, nb_meta):
    """Return the access specifier for a note.

    Resolution order:
      note access:    → explicit override (level string or username), always wins
      note user:      → inherits that user's level from their card
      notebook config → access: in .<notebook>.md
      system default  → 'user' (guests see nothing unless explicitly granted)
    """
    if note_meta.get('access'):
        return str(note_meta['access'])
    if note_meta.get('user'):
        card = _load_user(str(note_meta['user']))
        if card:
            return card.get('level', 'user')
    return str(nb_meta.get('access') or 'user')

def _can_access(user, note_meta, nb_meta):
    """Return True if user can access a note/folder/notebook.

    Extends _effective_access to support username-specific access:
      access: djp  → only the user with username 'djp' can see it.
      tech level   → bypasses username-specific locks for recovery.
    """
    access = _effective_access(note_meta, nb_meta)
    if access not in LEVELS:
        return user.get('level') == 'tech' or user.get('username') == access
    return _level_gte(user.get('level', ''), access)


def _effective_annotation_access(note_meta, ann_meta, nb_meta):
    """Access level required to read or write a note's annotation sidecar --
    independent of the note's own effective access. Before this existed,
    POST/DELETE /api/note/annotate had no access check of any kind, and
    annotation *read* rode along inside GET /api/note with no tier of its
    own stricter than the note's own access -- a real gap since the sidecar
    is the documented home for data more sensitive than the note itself
    (e.g. cast/location financial fields). See nb-web CLAUDE.md invariant 17's
    ninth instance and claude:nb-web_isolation_hardening_design.md.

    Resolution order:
      annotation's own access:  -> explicit override set in the sidecar's own
                                    frontmatter, always wins
      annotation_access:        -> cascading config key (folder -> notebook ->
                                    global, via nb_meta/_folder_config), same
                                    shape as codeblock_access/weather_location
      unset                     -> falls back to the note's own effective
                                    access (today's de facto parity default,
                                    unchanged for any notebook that never
                                    configures this)
    """
    if ann_meta and ann_meta.get('access'):
        return str(ann_meta['access'])
    if nb_meta.get('annotation_access'):
        return str(nb_meta['annotation_access'])
    return _effective_access(note_meta, nb_meta)


def _can_access_annotation(user, note_meta, ann_meta, nb_meta):
    """Read gate for a note's annotation sidecar -- same username/level
    semantics as _can_access, gated on the annotation's own effective access
    level instead of the note's."""
    access = _effective_annotation_access(note_meta, ann_meta, nb_meta)
    if access not in LEVELS:
        return user.get('level') == 'tech' or user.get('username') == access
    return _level_gte(user.get('level', ''), access)


def _can_write_annotation(user, note_meta, ann_meta, nb_meta):
    """Write gate for a note's annotation sidecar -- same 'guests never
    write' floor _can_write applies to note content, extended here so a
    permissively-configured annotation_access (e.g. 'guest', for read) can
    never be used to let a guest-level session write or delete an
    annotation."""
    if not _level_gte(user.get('level', ''), 'user'):
        return False
    return _can_access_annotation(user, note_meta, ann_meta, nb_meta)


def _lib_file_accessible(user, filename):
    """`.lib` files encode their required access level in a `-<level>` filename
    suffix (e.g. `user-mgmt-admin.html`, `open-block-hl-admin.sh`) instead of
    frontmatter `access:` -- most have no frontmatter at all, so the normal
    _can_access()/_effective_access() cascade would fall through to the
    global default (guest) and grant everyone access. This is the one real
    gate for that convention -- shared by api_note's `.lib:` selector
    handling and _run_front_query's `.lib` scan, so an `fm` query can't see
    content a direct fetch wouldn't already show the same user.
    """
    stem = Path(filename).stem
    for lvl in LEVELS:
        if stem.endswith(f'-{lvl}'):
            return _level_gte(user.get('level', ''), lvl)
    return True


def _effective_claude(note_meta, nb_meta):
    """Return the claude: model/availability specifier for a note, or '' if
    unconfigured anywhere in the cascade (nbweb-claude's badge simply doesn't
    render on ''  — no fallback model, unlike _effective_access's 'user' default).

    Resolution order (nearest-wins, note+notebook only for now — deliberately
    matching _effective_access's own scope rather than the full folder-walk
    cascade _folder_config gives check_skip/etc.; widen only if a real need
    for folder-level override shows up):
      note claude:     → explicit override, always wins. Empty string is a
                         real value here, not "unset" — it's the documented
                         convention for turning availability off down a branch.
      notebook config  → claude: in .<notebook>.md
      unset            → '' (no badge)
    """
    if 'claude' in note_meta:
        return str(note_meta['claude'] or '')
    return str(nb_meta.get('claude') or '')


def _effective_claude_account(note_meta, nb_meta):
    """Return the claude_account: ledger-accounting label for a note, or ''
    if unconfigured anywhere in the cascade. Same nearest-wins resolution
    as _effective_claude -- a project's dashboard/notebook config can set a
    sensible default (e.g. claude_account: nb-web) that individual todos
    inherit unless they override with a more specific aspect
    (claude_account: nb-web:help). The ledger writer falls back to a
    model-based label when this resolves to '' -- deliberately not guessed
    here from the notebook name, since the notebook a todo lives in and the
    project it's about aren't reliably the same thing (a todo living in the
    claude notebook can account to nb-web:help, and often should).
    """
    if 'claude_account' in note_meta:
        return str(note_meta['claude_account'] or '')
    return str(nb_meta.get('claude_account') or '')


# Tokens ui_hide: is allowed to name, v1. Unknown tokens are silently
# dropped rather than erroring -- lets nav/opts (a separate, larger
# follow-up -- global chrome, not part of a note's own rendered content,
# unlike these two) be written into frontmatter ahead of time without
# breaking anything once that lands.
_UI_HIDE_TOKENS_V1 = {'fm', 'annotation'}

def _effective_ui_hide(note_meta, nb_meta):
    """Return the effective ui_hide: token list (comma-joined string) for
    a note -- note's own value wins if present, else cascades from
    folder/notebook/global config, same nearest-wins resolution as
    _effective_claude_account. Declarative default for the extras-toggle
    button (nb-extras-btn): a note/folder can decide its frontmatter
    and/or annotation foot start hidden without a manual per-session
    toggle. Not a security boundary -- purely a rendering default, same
    framing as the ui-hide-* access-level mechanism this reuses the
    cascade pattern from (see claude:nb-web_tier_4b_—_ui-access_hide_profiles_(design).md)
    -- that one gates action buttons by user level; this one is a
    content-authoring preference, independent of who's viewing.
    """
    raw = note_meta['ui_hide'] if 'ui_hide' in note_meta else nb_meta.get('ui_hide')
    if not raw:
        return ''
    tokens = [t.strip() for t in str(raw).split(',') if t.strip()]
    return ','.join(t for t in tokens if t in _UI_HIDE_TOKENS_V1)


def _effective_help(note_meta, nb_meta):
    """Return the cascading help: value for a note ("Help Everywhere",
    claude:nb-web_help-system_design.md). Note's own value always wins;
    otherwise resolves through nb_meta's existing global -> notebook ->
    folder walk-up, same nearest-wins resolution as _effective_claude.
    '' means no help configured anywhere in the cascade -- callers should
    render no help button, not fall back to a hardcoded default.

    A value can be a bare topic ("project", looked up as
    .lib/help-type-project.md) or a real note selector containing ':'
    ("Takeout:folder/file.md", fetched directly) -- the frontend decides
    which, this function just passes the value through. A list mixes either
    form; each entry is resolved and concatenated in the popover. Same
    list-or-string handling as _collect_cascading_tokens elsewhere in this
    file, not a new convention.
    """
    val = note_meta['help'] if 'help' in note_meta else nb_meta.get('help')
    if isinstance(val, list):
        return [str(v).strip() for v in val if v]
    return str(val or '')


def _resolve_claude_account(selector):
    """Resolve the claude_account: FM cascade for a selector, or '' if
    unconfigured anywhere. Mirrors _resolve_claude_model_flag exactly.
    """
    if ':' not in selector:
        return ''
    notebook = selector.split(':')[0]
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return ''
    try:
        raw = fpath.read_text(errors='replace')
    except OSError:
        return ''
    note_meta, _ = parse_frontmatter(raw)
    nb_meta = _folder_config(notebook, fpath)
    return _effective_claude_account(note_meta, nb_meta)


def _resolve_claude_model_flag(selector):
    """Resolve the claude: FM cascade to a --model value for the CLI, or ''
    if unconfigured. Values already match the CLI's own alias vocabulary
    ('opus', 'sonnet', 'fable', ...) verbatim -- no translation needed.
    Previously this cascade only drove the badge display; the CLI call
    ignored it entirely and always ran whatever the host's own claude
    account defaults to.
    """
    if ':' not in selector:
        return ''
    notebook = selector.split(':')[0]
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return ''
    try:
        raw = fpath.read_text(errors='replace')
    except OSError:
        return ''
    note_meta, _ = parse_frontmatter(raw)
    nb_meta = _folder_config(notebook, fpath)
    return _effective_claude(note_meta, nb_meta)


_MANIFEST_PATH = NB_DIR / '.manifest.md'


def _manifest_repo_paths():
    """Parse .manifest.md's Repos table (a fenced ```csv block under
    "## Repos") into {name: local_path}. Read fresh every call -- this
    file changes rarely and an ask/goal call is nowhere near a hot enough
    path to justify a cache-invalidation story. Distinguishes the Repos
    block from the earlier "## Notebooks" one (a different ```csv block,
    different columns) by its header row rather than assuming block order,
    since both are fenced the same way.
    """
    try:
        text = _MANIFEST_PATH.read_text(errors='replace')
    except OSError:
        return {}
    paths = {}
    for block in re.findall(r'```csv\n(.*?)\n```', text, re.DOTALL):
        lines = block.strip().splitlines()
        if not lines or not lines[0].startswith('name,type,local'):
            continue
        for row in csv.DictReader(lines):
            name  = (row.get('name') or '').strip()
            local = (row.get('local') or '').strip()
            if name and local and local != '-':
                paths[name] = local
    return paths


def _resolve_repo_cwd(selector):
    """Resolve the actual code repository a todo concerns, via
    claude_account:'s project-name portion (the part before any :aspect
    suffix) looked up against .manifest.md's own Repos registry -- so
    CLAUDE.md/.rules auto-load for the real codebase a task is about,
    not just the notes notebook the todo happens to live in. Confirmed
    real gap 2026-07-12: an ask/goal session on a `claude:`-notebook todo
    about nb-web internals had no way to find nb-web at all, cwd'd into
    ~/.nb/claude/ with nothing but markdown notes in it.

    Returns '' (caller keeps its existing notebook-based guess) when
    claude_account: isn't set, names something not in the registry, or
    the registered path doesn't actually exist on this host -- never
    raises, never guesses past what's actually configured.
    """
    account = _resolve_claude_account(selector)
    if not account:
        return ''
    project = account.split(':')[0].strip()
    if not project:
        return ''
    local = _manifest_repo_paths().get(project)
    if not local:
        return ''
    path = Path(local).expanduser()
    return str(path) if path.is_dir() else ''


_AGENT_RULES_PATH = NB_DIR / '.rules' / 'agent.md'


def _load_agent_orientation():
    """Curated excerpt of .rules/agent.md for injection into ask/goal
    system prompts: the orientation table (where things live) and the
    todo tag vocabulary (#agent/#discuss/#bug/... and what a
    resource-suggestion tag means) -- not the checkout/dispatch-sequence
    mechanics (about a not-yet-built automated dispatcher, irrelevant to
    a live human-clicked ask) or the hard invariants (CLAUDE.md-adjacent,
    already covered once _resolve_repo_cwd lands a session in the real
    repo). Read from the live file rather than duplicated by hand, so
    this can't silently drift out of sync with the real conventions;
    falls back to '' (guidance just omitted, not an error) if the
    expected headings ever change shape.
    """
    try:
        text = _AGENT_RULES_PATH.read_text(errors='replace')
    except OSError:
        return ''
    parts = []
    m = re.search(r'## Orientation: key locations\n(.*?)\n---', text, re.DOTALL)
    if m:
        parts.append('Orientation (.rules/agent.md):\n' + m.group(1).strip())
    m = re.search(r'## Todo queue protocol\n(.*?)\n\*\*Checkout mechanism', text, re.DOTALL)
    if m:
        parts.append('Todo tag vocabulary (.rules/agent.md):\n' + m.group(1).strip())
    return '\n\n'.join(parts)


def _agent_protocol_enabled(selector, notebook):
    """Whether the #agent/#discuss/etc. todo-tag protocol applies here --
    an opt-in `claude_agent: true` in a notebook's own `.{notebook}.md` (or
    a folder config nested under it), same cascade/override semantics
    _folder_config already gives every other per-notebook setting
    (nearest-wins, walk-up from the note to the notebook root). Declaring
    it in the root `.nb.md` instead makes it the system-wide default,
    inherited by every notebook that doesn't say otherwise -- not
    hardcoded to the `claude` notebook specifically, since a todo tagged
    `#agent #discuss` in any notebook (`work:`, `preciousfinds.ca:`, ...)
    means exactly the same thing wherever it lives.
    """
    if not notebook:
        return False
    fpath = _resolve_to_nb_path(selector)
    cfg = _folder_config(notebook, fpath) if fpath else _notebook_config(notebook)
    return bool(cfg.get('claude_agent'))


# Tool names whose `input` carries a file_path worth scope-checking --
# mutating file tools only, both using the same input.file_path shape
# (NotebookEdit's own field name was never confirmed live, left out rather
# than guessed). Read is deliberately excluded: reading outside the
# declared scope is normal and often necessary context-gathering, the risk
# this guards against is unexpected *writes*, exactly what the 2026-07-11
# goal-mode regression scare was about.
_SCOPE_CHECKED_TOOLS = {'Write', 'Edit'}


def _resolve_claude_goal_scope(selector):
    """Resolve claude_goal_scope: from the note's own FM -- comma-separated
    fnmatch patterns (matched against a tool call's file path, relative to
    the subprocess cwd) a goal-mode run is expected to stay within. Not
    cascaded through notebook config -- same posture as claude_permissions:,
    this is a per-task boundary, not a notebook-wide default. Empty/unset
    means no guardrail is enforced, opt-in like every other claude_* control.
    """
    if not selector:
        return []
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return []
    try:
        raw = fpath.read_text(errors='replace')
    except OSError:
        return []
    meta, _ = parse_frontmatter(raw)
    raw_scope = str(meta.get('claude_goal_scope', '') or '')
    return [s.strip() for s in raw_scope.split(',') if s.strip()]


def _path_in_scope(file_path, cwd, patterns):
    """True if file_path (absolute or relative, as the tool reported it)
    matches at least one fnmatch pattern. Deliberately does not depend on
    cwd resolution succeeding -- confirmed real 2026-07-12 (claude:69): a
    correctly-scoped, correctly-executing goal got killed because
    claude_account: wasn't set (so cwd fell back to the notes-notebook
    guess, unrelated to the real repo) and fnmatch(<repo>/dialog.js
    as a full absolute path, 'dialog.js') is False -- a bare pattern only ever matched
    a cwd-relative path, never a full absolute one, even though the
    pattern itself was perfectly reasonable. Retroactively fixing cwd via
    claude_account: was considered and rejected -- changing it on a note
    that already has an in-flight session breaks that session's --resume
    from the new cwd (the exact failure confirmed earlier the same day on
    claude:87), so scope-matching has to work independent of whether cwd
    ever resolves correctly, not lean on it.

    For each pattern, checked against: the raw path as given, the bare
    basename, the cwd-relative path when resolvable, and -- for a
    multi-component pattern like plugins/nbweb-codeblocks.js -- a
    same-depth suffix of the real path's own components, so a path
    pattern matches regardless of what cwd the tool call actually ran
    under.
    """
    fpath = Path(file_path)
    parts = fpath.parts
    try:
        rel = str(fpath.resolve().relative_to(Path(cwd).resolve()))
    except (ValueError, OSError):
        rel = None
    for pattern in patterns:
        candidates = {file_path, fpath.name}
        if rel:
            candidates.add(rel)
        depth = len(Path(pattern).parts)
        if 1 < depth <= len(parts):
            candidates.add(str(Path(*parts[-depth:])))
        if any(fnmatch.fnmatch(cand, pattern) for cand in candidates):
            return True
    return False


def _summarize_tool_input(name, tool_input):
    """Short, human-readable one-liner for a live tool_use event -- not a
    full audit record (the raw stream still has tool_result/structuredPatch
    if that's ever needed), just enough for a human watching the ask panel
    to see *what's* happening without reading raw JSON off the wire.
    """
    tool_input = tool_input or {}
    if name == 'Bash':
        cmd = tool_input.get('command', '')
        return cmd if len(cmd) <= 80 else cmd[:77] + '...'
    return tool_input.get('file_path', '') or tool_input.get('notebook_path', '')


def _can_write(user, selector, notebook=None):
    """Return True if user may write (edit/delete/rename/move) a note.

    Rules:
      - minimum level: 'user' (guests never write)
      - must pass _can_access read check for the resolved note
      - username-access notes (access: djp) only writable by that user (or tech)

    Pass selector=None and notebook=<name> to check create-in-notebook access.
    """
    if not _level_gte(user.get('level', ''), 'user'):
        return False
    if selector is None:
        # Create check: notebook must be accessible to this user
        nb_meta = _notebook_config(notebook) if notebook else {}
        return _can_access(user, {}, nb_meta)
    path = _resolve_to_nb_path(selector)
    if path is None:
        return False
    nb_name = selector.split(':')[0] if ':' in selector else (notebook or '')
    try:
        note_meta, _ = parse_frontmatter(path.read_text(errors='replace'))
    except OSError:
        note_meta = {}
    nb_meta = _notebook_config(nb_name) if nb_name else {}
    return _can_access(user, note_meta, nb_meta)


def _resolve_abs_selector(p):
    """Classify an absolute-path note selector (the `elif selector.startswith('/')`
    branches in api_note/api_edit_note/api_config_tree/api_note_constraints_full)
    so it can get the same access control a notebook:file selector for the same
    file would get, instead of a free pass just because it's a raw filesystem
    path -- test fixtures use this form deliberately (see test_api_note.py) to
    reach real notebook notes without shelling out to `nb`, so it must apply
    the *same* rules as the normal path, not skip them.

    Returns (kind, note_meta, nb_meta):
      'dotfolder' -- path lives under one of DOTFOLDERS; admin-only, same as
                     the existing notebook:file dotfolder selector form.
      'notebook'  -- path lives under a real notebook; normal _can_access rules.
      'outside'   -- outside NB_DIR entirely, or a loose top-level file; no
                     selector form reaches this legitimately, tech-only.
    """
    try:
        rel = p.relative_to(NB_DIR)
    except ValueError:
        return 'outside', {}, {}
    if not rel.parts:
        return 'outside', {}, {}
    top = rel.parts[0]
    if top in DOTFOLDERS:
        return 'dotfolder', {}, {}
    if _safe_notebook(top):
        try:
            note_meta, _ = parse_frontmatter(p.read_text(errors='replace'))
        except OSError:
            note_meta = {}
        # The folder chain, not just the notebook: a folder config's own access: applies too.
        return 'notebook', note_meta, _folder_config(top, p)
    return 'outside', {}, {}


def _can_access_abs_path(user, p, write=False):
    """Access check for an absolute-path selector -- see _resolve_abs_selector."""
    if write and not _level_gte(user.get('level', ''), 'user'):
        return False
    p = Path(os.path.normpath(p))   # '.../home/../.users/x' is .users, not home
    kind, note_meta, nb_meta = _resolve_abs_selector(p)
    if kind == 'dotfolder':
        return _level_gte(user.get('level', ''), _dot_level(p.relative_to(NB_DIR).parts[0], write))
    if kind == 'notebook':
        return _can_access(user, note_meta, nb_meta)
    return _level_gte(user.get('level', ''), 'tech')


# ---------------------------------------------------------------------------
# MCP scoped tokens — minted per /api/claude/ask call, not the raw session
# cookie. The nbweb-claude MCP server subprocess authenticates its own HTTP
# calls back to this same process with one of these instead of a cookie, so
# a headless `claude -p` invocation sees exactly what the asking user could
# see -- _can_access, guest-invisible filtering, everything -- with zero new
# enforcement code. See claude:nbweb-claude v2 design doc, "Market 1".
# ---------------------------------------------------------------------------
_MCP_TOKENS = {}
_MCP_TOKEN_TTL = 420  # seconds -- must stay comfortably longer than the
# /api/claude/ask subprocess timeout (300s, see api_claude_ask), not just
# "one claude -p turn" in the abstract. Real bug, confirmed 2026-07-11: when
# the subprocess timeout was raised from 120s to 300s, this was left at 300s
# too -- identical durations started at nearly the same moment means a
# request running close to the wall has its own auth token expire in its
# final seconds, while still in flight, failing any late tool call with
# "invalid or expired MCP token" (a 502 or a floundering retry that then
# also hits the 504). Confirmed via real server log evidence (two 502s a
# minute apart on a genuine test todo) before concluding this was the cause.


def _mint_mcp_token(user):
    token = secrets.token_urlsafe(32)
    _MCP_TOKENS[token] = {'user': dict(user), 'expires': time.time() + _MCP_TOKEN_TTL, 'reload': False}
    return token


def _resolve_mcp_token(token):
    entry = _MCP_TOKENS.get(token)
    if not entry:
        return None
    if entry['expires'] < time.time():
        del _MCP_TOKENS[token]
        return None
    return entry['user']


def _notebook_in_scope(user, name):
    """True if `name` is visible to `user` given their notebooks: scope
    (empty/absent notebooks: means unrestricted). tech always sees
    everything, matching _notebook_scope_check's own bypass. Shared by the
    /api/notebooks and /api/nb/notebooks listing filters so a scoped
    user's notebook switcher only ever shows what they can actually open --
    without this, they'd see (and 403 on) notebooks outside their scope."""
    if user.get('level') == 'tech':
        return True
    restrict = user.get('notebooks') or []
    return not restrict or name in restrict


def _notebook_scope_check():
    """If the current user's account restricts them to specific notebooks
    (notebooks: non-empty), reject any request naming a notebook outside
    that list. tech level always bypasses -- the same recovery/owner
    escape hatch _can_access already grants for username-locked notes.

    Deliberately centralized here (2026-07-16) rather than patched into
    _can_access + its ~17 call sites: every notebook-scoped request across
    the whole codebase names the notebook via exactly one of two keys --
    `notebook` or `selector` (notebook:path form) -- as a query param, form
    field, or JSON body key (confirmed: 116 call sites, only those two key
    names, no URL-path-embedded notebook names exist). One chokepoint here
    covers all of them, present and future, instead of scattered patches
    that are easy to miss one of.

    Fails open for requests that don't name a specific notebook at all
    (global/meta endpoints like /api/notebooks itself, which already
    filters its returned list via _can_access separately) -- this is a
    hard boundary for the common request shapes, not a full capability
    system.
    """
    user = session.get('user') or {}
    if user.get('level') == 'tech':
        return None
    restrict = user.get('notebooks') or []
    if not restrict:
        return None
    json_body = request.get_json(silent=True) or {}
    for src in (request.values, json_body):
        nb = str(src.get('notebook') or '').strip()
        if nb and nb != '_all' and nb not in restrict:
            return jsonify(error='forbidden: notebook not in your account scope'), 403
        sel = str(src.get('selector') or '').strip()
        if sel and ':' in sel:
            sel_nb = sel.split(':', 1)[0].strip()
            if sel_nb and sel_nb != '_all' and sel_nb not in restrict:
                return jsonify(error='forbidden: notebook not in your account scope'), 403
    return None


@app.before_request
def _check_auth():
    if request.path in ('/login', '/logout', '/setup'):
        return
    mcp_token = request.headers.get('X-Nbweb-Mcp-Token')
    if mcp_token:
        mcp_user = _resolve_mcp_token(mcp_token)
        if mcp_user is None:
            return jsonify(error='invalid or expired MCP token'), 401
        session['user'] = mcp_user
        return _notebook_scope_check()
    api_token = request.headers.get('X-Nbweb-Api-Token')
    if api_token:
        if not secrets.compare_digest(api_token, API_TOKEN):
            return jsonify(error='invalid API token'), 401
        api_user = _load_user(API_TOKEN_USER)
        if api_user is None:
            return jsonify(error='API token user not found'), 401
        session['user'] = api_user
        return _notebook_scope_check()
    if not session.get('user'):
        if request.path.startswith('/api/') or request.path.startswith('/ws'):
            return jsonify(error='Authentication required'), 401
        return redirect('/login')
    return _notebook_scope_check()

_LOGIN_HTML = '''<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>nb-web</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{ font-family: system-ui, sans-serif; background: #1a1a2e; color: #e0e0e0;
            display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }}
    form {{ background: #16213e; padding: 2rem; border-radius: 8px; width: 100%; max-width: 300px; }}
    h2   {{ margin: 0 0 1.5rem; color: #a0c4ff; font-size: 1.2rem; }}
    label {{ display: block; margin-bottom: .3rem; font-size: .8rem; color: #aaa;
             text-transform: uppercase; letter-spacing: .05em; }}
    input {{ display: block; width: 100%; padding: .5rem .6rem; margin-bottom: 1rem;
             background: #0f3460; border: 1px solid #2a4a8a; border-radius: 4px;
             color: #e0e0e0; font-size: 1rem; }}
    input:focus {{ outline: none; border-color: #5588cc; }}
    button {{ width: 100%; padding: .6rem; background: #3a7bd5; border: none;
              border-radius: 4px; color: #fff; font-size: 1rem; cursor: pointer; }}
    button:hover {{ background: #2d63b8; }}
    .err {{ color: #ff8080; margin-bottom: 1rem; font-size: .9rem; }}
  </style>
</head>
<body>
  <form method="POST" action="/login" id="lf">
    <h2>nb-web</h2>
    {error}
    <label>Username or name</label>
    <input name="username" type="text" autocomplete="username" autofocus>
    <label>Password</label>
    <input name="password" type="password" autocomplete="current-password">
    <button type="submit">Sign in</button>
  </form>
  <script>
    /* the note a link named (#notebook:path): the redirect after the login carries it on */
    document.getElementById('lf').action = '/login' + location.hash;
  </script>
</body>
</html>'''

@app.route('/login', methods=['GET', 'POST'])
def login():
    if not USERS_DIR.exists() or not any(USERS_DIR.glob('*.md')):
        return redirect('/setup')
    if request.method == 'GET':
        return _LOGIN_HTML.format(error=''), 200, {'Content-Type': 'text/html; charset=utf-8'}
    username = request.form.get('username', '').strip().lower()
    password = request.form.get('password', '')
    user = _load_user(username) or _load_user_by_name(username)
    if user and user.get('level') == 'guest':
        # Guest login disabled pending a more controlled environment (2026-07-29) —
        # fall through to the generic "invalid" response rather than a distinct error,
        # so the account's existence isn't disclosed.
        user = None
    if user and user['password_hash'] and check_password_hash(user['password_hash'], password):
        session['user'] = {k: user[k] for k in ('username', 'name', 'level', 'notebooks')}
        return redirect('/')
    err = '<p class="err">Invalid username or password.</p>'
    return _LOGIN_HTML.format(error=err), 401, {'Content-Type': 'text/html; charset=utf-8'}

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')


# ---------------------------------------------------------------------------
# /setup: the first account on a fresh install (2026-10-08). While ~/.nb/.users/ holds no
# accounts, a one-time code is printed in the server's log; /setup takes it plus a username and
# password and creates a tech account. The code is the guard: on Fly or a tailnet anyone can reach
# /setup, but only the operator can read the server's output. It lives in a file, not memory,
# because gunicorn's startup hook runs in the master and requests in a worker.
# NB_WEB_SETUP_CODE presets it. Tests: nb-web-tests/test_setup_first_account.py.
# ---------------------------------------------------------------------------

_SETUP_LOCK = threading.Lock()
_SETUP_MAX_TRIES = 10
_setup_failures = 0


def _no_accounts():
    return not USERS_DIR.is_dir() or not any(USERS_DIR.glob('*.md'))


def _setup_code_path():
    return USERS_DIR / '.setup-code'


def _norm_code(code):
    return re.sub(r'[\s-]', '', str(code or '')).upper()


def _setup_code(new=False):
    """The current setup code (made, saved 0600 and printed if there's none, or new=True)."""
    preset = os.environ.get('NB_WEB_SETUP_CODE', '').strip()
    if preset:
        return preset
    p = _setup_code_path()
    if not new and p.is_file():
        return p.read_text().strip()
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'   # no 0/O, 1/I
    raw = ''.join(secrets.choice(alphabet) for _ in range(8))
    code = f'{raw[:4]}-{raw[4:]}'
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(code + '\n')
    os.chmod(p, 0o600)
    print(f'[nb-web] No accounts yet: open /setup and enter the setup code {code}', flush=True)
    return code


def _announce_setup_code():
    """At startup: on a fresh install, make sure there's a setup code and print it."""
    name, email = _git_identity()
    if not (name and email):
        print('[nb-web] git has no user.name/user.email, so nb can\'t work yet: /setup asks for '
              'them (or run git config --global user.name/user.email)', flush=True)
    elif not _has_notebooks():
        _ensure_home_notebook()
    if not _no_accounts():
        return
    existed = bool(os.environ.get('NB_WEB_SETUP_CODE', '').strip()) or _setup_code_path().is_file()
    code = _setup_code()                  # prints it if it had to make one
    if existed:
        print(f'[nb-web] No accounts yet: open /setup and enter the setup code {code}', flush=True)


def _git_identity():
    """(name, email) as nb sees them: `git config --global --includes`."""
    def get(key):
        r = subprocess.run(['git', 'config', '--global', '--includes', key], capture_output=True, text=True)
        return r.stdout.strip()
    return get('user.name'), get('user.email')


def _set_git_identity(name, email):
    """Give git (so nb) a name and email: in the global config where that's writable (bare metal,
    what nb's own first run does), else in ~/.nb/.users/.gitidentity, which the container's
    read-only ~/.gitconfig includes. True if git now reports it."""
    pairs = (('user.name', name), ('user.email', email))
    if not all(subprocess.run(['git', 'config', '--global', k, v], capture_output=True).returncode == 0
               for k, v in pairs):
        f = USERS_DIR / '.gitidentity'
        USERS_DIR.mkdir(parents=True, exist_ok=True)
        for k, v in pairs:
            subprocess.run(['git', 'config', '-f', str(f), k, v], capture_output=True)
    return _git_identity() == (name, email)


def _has_notebooks():
    return NB_DIR.is_dir() and any(p.is_dir() and not p.name.startswith('.') for p in NB_DIR.iterdir())


def _ensure_home_notebook():
    """nb creates `home` the first time it lists notebooks while none exist (invariant 18); until
    then every nb command prints its onboarding text. Needs a git identity first."""
    if _has_notebooks():
        return True
    with _nb_lock():
        subprocess.run([NB_BIN, 'notebooks', '--names'], input='', capture_output=True, text=True, timeout=60)
    ok = (NB_DIR / 'home').is_dir()
    print(f'[nb-web] first notebook: {"home created" if ok else "nb did not create home"}', flush=True)
    return ok


STARTER_DIR = Path(__file__).resolve().parent / 'starter'


def _seed_starter():
    """Copy nb-web's starter/ files (home:welcome.md and its wizard, .welcome-org.md) into a fresh
    install's notebooks, never over an existing file; list new notes in the notebook's .index and
    commit. Done by /setup once home exists. True if home has its welcome note."""
    for nb_dir in sorted(p for p in STARTER_DIR.iterdir() if p.is_dir()):
        target = NB_DIR / nb_dir.name
        if not target.is_dir():
            continue
        added = []
        for src in sorted(p for p in nb_dir.rglob('*') if p.is_file()):
            rel = src.relative_to(nb_dir)
            dest = target / rel
            if dest.exists():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            added.append(rel.as_posix())
        idx = target / '.index'
        listed = idx.read_text().splitlines() if idx.exists() else []
        new = [a for a in added if '/' not in a and not a.startswith('.') and a not in listed]
        if new:
            idx.write_text('\n'.join(listed + new) + '\n')
        if added and (target / '.git').exists():
            subprocess.run(['git', 'add', '--', *added, '.index'], cwd=target, capture_output=True)
            subprocess.run(['git', 'commit', '-m', '[nb] Welcome: starter notes from nb-web'],
                           cwd=target, capture_output=True)
    return (NB_DIR / 'home' / 'welcome.md').is_file()


_SETUP_HTML = _LOGIN_HTML.replace('<h2>nb-web</h2>', '<h2>nb-web — first account</h2>').replace(
    'action="/login"', 'action="/setup"').replace(
    '<label>Username or name</label>',
    '<p style="font-size:.85rem;color:#aaa;margin:0 0 1rem">No accounts yet. The setup code is in '
    "the server's log (the terminal running nb-web, <code>journalctl</code>, <code>podman logs</code> "
    'or <code>fly logs</code>).</p>\n    <label>Setup code</label>\n    '
    '<input name="code" type="text" autocomplete="off" autofocus>\n    <label>Username</label>').replace(
    '<input name="username" type="text" autocomplete="username" autofocus>',
    '<input name="username" type="text" autocomplete="username">').replace(
    '<input name="password" type="password" autocomplete="current-password">',
    '<input name="password" type="password" autocomplete="new-password">\n    '
    '<label>Password again</label>\n    <input name="confirm" type="password" autocomplete="new-password">').replace(
    'Sign in</button>', '{git_fields}<button type="submit">Create account</button>').replace(
    '<button type="submit">{git_fields}', '{git_fields}')

_SETUP_GIT_FIELDS = (
    '<p style="font-size:.85rem;color:#aaa;margin:0 0 1rem">Your notes are kept in git, which needs '
    'a name and email for their history (it stays on this machine unless you push it).</p>\n    '
    '<label>Your name</label>\n    <input name="git_name" type="text" autocomplete="name">\n    '
    '<label>Email</label>\n    <input name="git_email" type="email" autocomplete="email">\n    ')


@app.route('/setup', methods=['GET', 'POST'])
def setup():
    global _setup_failures
    if not _no_accounts():
        return redirect('/login')
    need_git = not all(_git_identity())
    page = lambda err, status: (_SETUP_HTML.format(error=f'<p class="err">{err}</p>' if err else '',  # noqa: E731
                                                   git_fields=_SETUP_GIT_FIELDS if need_git else ''),
                                status, {'Content-Type': 'text/html; charset=utf-8'})
    if request.method == 'GET':
        _setup_code()
        return page('', 200)
    username = request.form.get('username', '').strip().lower()
    password = request.form.get('password', '')
    with _SETUP_LOCK:
        if not _no_accounts():                        # someone else got here first
            return redirect('/login')
        code = _setup_code()
        if not secrets.compare_digest(_norm_code(request.form.get('code')), _norm_code(code)):
            _setup_failures += 1
            if _setup_failures >= _SETUP_MAX_TRIES:
                _setup_failures = 0
                _setup_code(new=True)
            return page('That setup code is not right. Check the server log.', 403)
        if not _RE_USERNAME.match(username) or username.startswith('.'):
            return page('A username is letters, digits, dot, dash or underscore.', 400)
        if len(password) < 8:
            return page('Use a password of at least 8 characters.', 400)
        if password != request.form.get('confirm', ''):
            return page('The two passwords differ.', 400)
        if need_git:
            git_name = request.form.get('git_name', '').strip()
            git_email = request.form.get('git_email', '').strip()
            if not git_name or '\n' in git_name or '\r' in git_name:
                return page('Give a name for your notes\' history.', 400)
            if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', git_email):
                return page('Give an email address for your notes\' history.', 400)
            if not _set_git_identity(git_name, git_email):
                return page('Could not save the name and email for git; see the server log.', 500)
        content = (f'---\nname: {username}\nlevel: tech\nnotebooks: []\n'
                   f'password_hash: "{generate_password_hash(password)}"\n---\n')
        USERS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(USERS_DIR / f'{username}.md'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return redirect('/login')
        with os.fdopen(fd, 'w') as f:
            f.write(content)
        _setup_code_path().unlink(missing_ok=True)
        _setup_failures = 0
    user = _load_user(username)
    session['user'] = {k: user[k] for k in ('username', 'name', 'level', 'notebooks')}
    print(f'[nb-web] First account created: {username} (tech)', flush=True)
    if _ensure_home_notebook() and _seed_starter():
        return redirect('/#home:welcome.md')
    return redirect('/')

@app.route('/api/me')
def api_me():
    user = session.get('user')
    if not user:
        return jsonify(error='Not authenticated'), 401
    data = dict(user)
    # Find matching contact by title: == user name (case-insensitive)
    contact_selector = None
    name_lower = (data.get('name') or '').strip().lower()
    if name_lower:
        contacts_dir = NB_DIR / 'contacts'
        if contacts_dir.is_dir():
            for md in contacts_dir.glob('*.md'):
                try:
                    meta, _ = parse_frontmatter(md.read_text(errors='replace'))
                    contact_name = str(meta.get('name') or meta.get('title', '')).strip().lower()
                    if contact_name == name_lower:
                        contact_selector = f'contacts:{md.name}'
                        break
                except Exception:
                    pass
    data['contact_selector'] = contact_selector
    return jsonify(data)


@app.route('/api/me', methods=['PUT'])
def api_me_update():
    user = session.get('user')
    if not user:
        return jsonify({'error': 'not authenticated'}), 401
    data = request.get_json() or {}
    username = user['username']
    path = USERS_DIR / f'{username}.md'
    if not path.exists():
        return jsonify({'error': 'user card not found'}), 404

    meta, body = parse_frontmatter(path.read_text(errors='replace'))

    new_name = data.get('name', '').strip()
    current_pw = data.get('current_password', '')
    new_pw = data.get('new_password', '')

    if new_pw:
        if not current_pw:
            return jsonify({'error': 'current password required'}), 400
        if not check_password_hash(meta.get('password_hash', ''), current_pw):
            return jsonify({'error': 'current password incorrect'}), 400
        meta['password_hash'] = generate_password_hash(new_pw)

    if new_name:
        meta['name'] = new_name

    fm_lines = '\n'.join(f'{k}: {_yaml.dump(v, default_flow_style=True).strip()}' for k, v in meta.items())
    path.write_text(f'---\n{fm_lines}\n---\n{body}', encoding='utf-8')

    # Refresh session
    fresh = _load_user(username)
    if fresh:
        s = dict(session['user'])
        s['name']  = fresh['name']
        s['level'] = fresh['level']
        session['user'] = s

    return jsonify({'success': True, 'name': meta.get('name', username)})


@app.route('/api/me/exclusive')
def api_me_exclusive():
    """Notes where access: <username> — visible only to this user."""
    user = session.get('user')
    if not user:
        return jsonify({'error': 'not authenticated'}), 401
    username = user['username']
    notebooks = user.get('notebooks') or []
    results = []
    for nb in notebooks:
        nb_dir = NB_DIR / nb
        if not nb_dir.is_dir():
            continue
        for md in nb_dir.rglob('*.md'):
            try:
                meta, _ = parse_frontmatter(md.read_text(errors='replace'))
                if str(meta.get('access', '')) == username:
                    rel = str(md.relative_to(nb_dir))
                    results.append({
                        'selector': f'{nb}:{rel}',
                        'title': meta.get('title') or md.stem,
                        'notebook': nb,
                    })
            except Exception:
                pass
    return jsonify({'notes': results})


# Dotfolders readable by all authenticated users (client-side data-min-level handles tiering)
_DOT_OPEN = {'.lib', '.images'}

def _is_dot_notebook(name):
    return name in DOTFOLDERS

def _dot_selector_to_path(selector):
    """Parse '.dotfolder:filename' → Path, or None if not a dotfolder selector."""
    if ':' not in selector:
        return None
    nb, _, filename = selector.partition(':')
    if nb not in DOTFOLDERS or not filename or '/' in filename or filename.startswith('.'):
        return None
    p = NB_DIR / nb / filename
    if not p.exists() and not filename.endswith('.md'):
        p = NB_DIR / nb / (filename + '.md')
    return p

def _list_dotfolder_notes(dotfolder, limit=200):
    folder_path = NB_DIR / dotfolder
    items = []
    if not folder_path.is_dir():
        return jsonify({'notes': [], 'total': 0})
    entries = sorted(folder_path.iterdir(), key=lambda p: -p.stat().st_mtime)
    for fpath in entries:
        if fpath.name.startswith('.') or not fpath.is_file():
            continue
        itype = classify(fpath.name, None)
        if itype in BINARY_TYPES:
            meta, body = {}, ''
        else:
            try:
                raw = fpath.read_text(errors='replace')
            except OSError:
                continue
            meta, body = parse_frontmatter(raw)
            itype = _apply_meta_type(itype, meta)
        title   = meta.get('title') or meta.get('name') or note_title(fpath.name, body)
        excerpt = _first_excerpt_line(body, meta)
        items.append({
            'type':      itype,
            'indicator': _indicator(itype, None, fpath),
            'id':        '',
            'mtime':     fpath.stat().st_mtime,
            'filename':  fpath.name,
            'title':     title,
            'selector':  f'{dotfolder}:{fpath.name}',
            'excerpt':   excerpt,
            'updated':   '',
        })
        if len(items) >= limit:
            break
    return jsonify({'notes': items, 'total': len(items)})


def note_title(filename, body):
    """Extract title from first H1 or filename stem."""
    for line in body.splitlines():
        line = line.strip()
        if line.startswith('# '):
            return line[2:].strip()
        if line.startswith('# [ ] ') or line.startswith('# [x] '):
            return line[6:].strip()
    fname = Path(filename).name
    if fname.lower().endswith('.enc'):
        stem = Path(fname).stem                  # strip .enc
        if stem.lower().endswith('.md'):
            stem = stem[:-3]                     # strip .md
        stem = re.sub(r'^\d{14}_?', '', stem)    # strip YYYYMMDDHHMMSS_ prefix
        return stem.replace('_', ' ').strip() or fname
    return Path(filename).stem


def classify(filename, notebook=None):
    """Return item type string based on filename extension (and notebook)."""
    f = filename.lower()
    if f.endswith('.bookmark.md'):    return 'bookmark'
    if f.endswith('.todo.md'):        return 'todo'
    if f.endswith('.enc'):            return 'encrypted'
    if any(f.endswith(s) for s in ('.tar.gz', '.tar.bz2', '.tar.xz')): return 'archive'
    ext = Path(f).suffix
    if ext in ('.md', '.org', '.rst', '.adoc', '.asciidoc', '.latex'):
        return 'contact' if notebook == 'contacts' else 'note'
    if ext == '.txt':                                  return 'code'
    if ext in ('.sh', '.bash', '.zsh', '.fish'):         return 'code'
    if ext in ('.journal', '.ledger', '.hledger'):       return 'code'
    if ext == '.timedot':                                return 'timedot'
    if ext in ('.hs', '.lhs'):                           return 'code'
    if ext in ('.py', '.pyw'):                           return 'code'
    if ext in ('.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx'): return 'code'
    if ext in ('.html', '.htm', '.xml', '.svg'):         return 'code'
    if ext in ('.css', '.scss', '.less'):                return 'code'
    if ext in ('.json', '.jsonc'):                       return 'code'
    if ext in ('.sql',):                                 return 'code'
    if ext in ('.yaml', '.yml'):                         return 'code'
    if ext in ('.c', '.h'):                              return 'code'
    if ext in ('.cpp', '.cc', '.cxx', '.hpp', '.hxx'):   return 'code'
    if ext in ('.rs',):                                  return 'code'
    if ext in ('.toml',):                                return 'code'
    if ext == '.vcf':                 return 'contact'
    if ext in ('.png', '.jpg', '.jpeg', '.gif', '.webp'): return 'image'
    if ext == '.csv':                 return 'sheet'
    if ext in ('.zip', '.tar', '.tgz', '.7z', '.rar', '.gz', '.bz2'): return 'archive'
    if ext in ('.mp3', '.ogg', '.flac', '.wav', '.m4a'):  return 'audio'
    if ext in ('.mp4', '.mkv', '.webm', '.avi'):          return 'video'
    if ext in ('.pdf',):              return 'pdf'
    if ext in ('.epub',):             return 'ebook'
    if ext in ('.docx', '.odt'):      return 'document'
    return 'file'


# Types whose content must not be read as text
BINARY_TYPES = frozenset({'image', 'audio', 'video', 'pdf', 'ebook', 'document', 'encrypted', 'archive'})

INDICATORS = {
    'bookmark':    '🔖',
    'todo':        '✔️',
    'todo_open':   '○',
    'todo_closed': '✔️',
    'encrypted':   '🔒',
    'image':       '🌄',
    'audio':       '🔉',
    'video':       '📹',
    'ebook':       '📖',
    'document':    '📄',
    'sheet':       '🗃️',
    'contact':     '🪪',
    'html':        '🌐',
    'archive':     '📦',
    'journal':     '📒',
    'timedot':     '⏱️',
    'strip':       '🎞️',
    'script':      '🎬',
    'shot':        '🎬',
    'scene':       '📜',
    'storyline':   '🧵',   # main story lane (sits above plotlines)
    'plotline':    '🧵',
    'story':       '🃏',
    'actor':       '🧑',
    'character':   '🎭',
    'location':    '📍',
    'day':         '📅',
    'resource':    '🎁',
    'tools':       '🔧',
    'materials':   '📦',
    'transport':   '🚗',
    'quote':       '📋',
    'budget':      '💰',
    'project':     '🏗️',
    'reports':     '📊',
    'report':      '📊',
    'invoice':     '🧾',
    'dashboard':   '🗂️',
    'section':     '📑',
    'production':  '🎥',
    'help':        '❓',
    'topic':       '📘',
    'feature':     '🎯',
    'doc':         '📃',
    'book':        '📚',
    # tw-nb-interop: a Taskwarrior task's note (tw.nb-plugin); the icon follows tw_status:
    'task':           '☐',
    'task_pending':   '☐',
    'task_waiting':   '⏳',
    'task_recurring': '🔁',
    'task_completed': '☑',
    'task_deleted':   '✖',
    'note':        '',
    'dotfile':     '⚙',
    'code':        '📋',
    'file':        '',
}

# Frontmatter type: values that override classify().
#
# classify() is filename-only; this hook lets notes opt into a richer type via
# frontmatter  type: <name>  without renaming the file.  To register a new type:
#   1. Add its name to _FM_TYPES below.
#   2. Add its icon to INDICATORS above.
#   3. Add it to the icon breakdown in main.js renderList if it should appear in
#      the type count bar (e.g. `strip:'🎞️'`).
#   4. Nothing to do for rendering: a type with no plugin renderer or specialty header
#      renders as plain Markdown (the old renderPreview whitelist is gone).
#   5. Registered types automatically get a `meta` dict in list items (scalar
#      frontmatter fields only). Plugins use this via `listTitle: note => ...`
#      to compute a custom display title from note.meta.
#
# Currently registered frontmatter types:
#   strip     — film production stripboard note      🎞️  (NbWeb-cine plugin)
#   shot      — individual camera shot               🎬  (NbWeb-cine plugin)
#   scene     — screenplay scene document            📜  (NbWeb-cine plugin)
#   plotline  — named lane in the storylines board   🧵  (NbWeb-cine plugin)
#   storyline — main story lane; floats above plotlines, cards promoted via story_seq:
#   story     — card on the storylines board         🃏  (NbWeb-cine plugin)
#   actor     — cast member / talent card            🧑  (NbWeb-cine plugin)
#   character — story role, cast via alias: -> actor  🎭  (NbWeb-cine plugin)
#   location  — shooting location card               📍  (NbWeb-cine plugin)
#   day       — shoot day record (date, hours)       📅  (NbWeb-cine plugin)
#   resource  — BTL line-item resource (rate, unit)  🎁  (NbWeb-cine plugin)
#   production — one per notebook, company/ATL admin source 🎥  (NbWeb-cine plugin)
#   help      — a .lib/help-*.md help-popover source note  ❓  (core, so fm queries can list them)
#   topic     — a docs: topic note (help_for:, ## Summary layers) 📘  (core, help system)
#   feature   — a features: tour page, scratchpad in its sidecar  🎯  (core, help system)
#   section   — a features-tour category: a dashboard that knows its neighbours (/api/section/nav) 📑
#   book      — chapters stitched with {{inline:}}; turns the TOC on  📚  (core)
#   doc       — a docs: page checked against the code, not a help topic (dev docs, More pages);
#               untyped docs are the unreviewed backlog  📃  (core)
_FM_TYPES = frozenset({'strip', 'script', 'shot', 'scene', 'storyline', 'plotline', 'story', 'milestone', 'actor', 'character', 'location', 'day', 'resource', 'dotfile', 'journal',
                       'tools', 'materials', 'transport', 'quote', 'budget', 'project', 'reports', 'invoice', 'dashboard', 'item', 'help', 'production', 'report', 'book',
                       'topic', 'feature', 'doc', 'section', 'task'})

# The statuses tw.nb-plugin mirrors into a tasknote's tw_status: (waiting is its own, since
# Taskwarrior 2.6 stores a waiting task as pending).
_TASK_STATUSES = ('pending', 'waiting', 'recurring', 'completed', 'deleted')


def _note_status(itype, meta, body):
    """A list item's status: a todo's open/closed from its first line, a task's tw_status:
    (pending when absent or not one of _TASK_STATUSES), else None."""
    if itype == 'todo':
        first = next((l.strip() for l in body.splitlines() if l.strip()), '')
        return 'closed' if first.startswith('# [x]') else 'open'
    if itype == 'task':
        st = meta.get('tw_status')
        st = st.strip().lower() if isinstance(st, str) else ''
        return st if st in _TASK_STATUSES else 'pending'
    return None

# FM block keys: codeblock renderer langs that can appear in frontmatter and render as barblocks.
# Used to propagate inherited values from notebook/folder config via effective_fm.
_FM_BLOCK_KEYS = frozenset({'nav', 'toc', 'toc_min', 'fm', 'tw', 'hl', 'git', 'gallery', 'cfg', 't', 'nb', 'tabs', 'journal', 'timedot', 'timelog_file', 'timedot_file', 'csv', 'theme', 'claude_code', 'add', 'foldable'})

def _apply_meta_type(itype, meta):
    fm = str(meta.get('type', '') or '').strip().lower()
    return fm if fm in _FM_TYPES else itype

def _slim_meta(meta):
    """Scalar frontmatter fields for list items (registered FM types only)."""
    skip = frozenset({'title', 'type', 'tags'})
    return {k: v for k, v in meta.items()
            if isinstance(v, (str, int, float, bool)) and k not in skip}


def _sanitize_html(html):
    """Strip executable content from HTML before inline display."""
    html = re.sub(r'<script[\s\S]*?</script>',  '', html, flags=re.IGNORECASE)
    html = re.sub(r'<style[\s\S]*?</style>',    '', html, flags=re.IGNORECASE)
    html = re.sub(r'<link\b[^>]*>',             '', html, flags=re.IGNORECASE)
    html = re.sub(r'<iframe[\s\S]*?</iframe>',  '', html, flags=re.IGNORECASE)
    html = re.sub(r"\s+on\w+\s*=\s*'[^']*'",   '', html, flags=re.IGNORECASE)
    html = re.sub(r'\s+on\w+\s*=\s*"[^"]*"',   '', html, flags=re.IGNORECASE)
    return html


def _list_archive(fpath):
    """Return a text listing of an archive's members."""
    import zipfile, tarfile as _tarfile
    name = fpath.name.lower()
    try:
        if fpath.suffix.lower() == '.zip':
            with zipfile.ZipFile(fpath) as z:
                return '\n'.join(sorted(z.namelist()))
        if any(name.endswith(s) for s in ('.tar', '.tar.gz', '.tgz', '.tar.bz2', '.tar.xz')):
            with _tarfile.open(fpath) as t:
                return '\n'.join(sorted(t.getnames()))
    except Exception:
        pass
    try:
        r = subprocess.run(['atool', '--list', '--', str(fpath)],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return r.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return '(cannot list — install atool for .7z / .rar support)'

def _indicator(itype, todo_status=None, fpath=None):
    """List-item icon. A symlinked note (e.g. a plugin doc mirrored in via
    /api/link-file) always shows 🔗 regardless of type -- "this points
    somewhere else" is more useful at a glance than the type icon, since the
    content itself isn't actually stored here.
    """
    if fpath is not None:
        try:
            if Path(fpath).is_symlink():
                return '🔗'
        except OSError:
            pass
    if itype == 'todo' and todo_status:
        return INDICATORS.get(f'todo_{todo_status}', '✔️')
    if itype == 'task':
        return INDICATORS.get(f'task_{todo_status}', INDICATORS['task'])
    return INDICATORS.get(itype, '')


# Any CSI sequence (ESC [ params letter: colours, and nb search's ESC[?7l / ESC[?7h line-wrap
# toggles around every result line), plus the ESC ( B charset escape. Invariant 46.
ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\([A-Za-z0-9]')


def strip_ansi(s):
    return ANSI_RE.sub('', s)


# ---------------------------------------------------------------------------
# API: Notebooks
# ---------------------------------------------------------------------------

def _template_path_ok(user, path, write=False):
    """May `user` read (or write) the template file at `path`? Only template files qualify: one in
    a .templates/ folder (.md/.txt/.org), a .template-annotation.md or a .export.template.html,
    normalised first so `..` can't escape. Global templates (~/.nb/.templates/, the root export
    template): anyone logged in reads, admin writes. A notebook's: read access to the folder to
    read, plus 'user' level to write (invariant 17), and the account's notebooks: scope.
    Before 2026-10-06 the template endpoints took any path under ~/.nb (password hashes in
    .users/ included); test_template_access.py."""
    try:
        p = Path(os.path.normpath(str(path)))
        if not p.is_absolute():
            return False
        rel = p.relative_to(NB_DIR)
        p.resolve().relative_to(NB_DIR.resolve())
    except (ValueError, OSError):
        return False
    if not ((p.parent.name == '.templates' and p.suffix in ('.md', '.txt', '.org'))
            or p.name in ('.template-annotation.md', '.export.template.html')):
        return False
    level = user.get('level', '')
    parts = rel.parts
    if parts[0].startswith('.'):
        if not ((parts[0] == '.templates' and len(parts) == 2) or parts == ('.export.template.html',)):
            return False
        return _level_gte(level, 'admin') if write else True
    nb = _safe_notebook(parts[0])
    if not nb or not (NB_DIR / nb).is_dir():
        return False
    if write and not _level_gte(level, 'user'):
        return False
    restrict = user.get('notebooks') or []
    if restrict and level != 'tech' and nb not in restrict:
        return False
    return _can_access(user, {}, _folder_config(nb, p.parent))


@app.route('/api/templates')
def api_templates():
    # `notebook` param kept for API compat but no longer used for filtering —
    # we return all templates from every notebook plus global, always.
    global_dir = GLOBAL_TEMPLATES_DIR
    seen, templates = set(), []

    # Scan every notebook's .templates/ (root + subfolders)
    for nb_dir in sorted(NB_DIR.iterdir()):
        if not nb_dir.is_dir() or nb_dir.name.startswith('.') or nb_dir.name.startswith('-'):
            continue
        nb_name = nb_dir.name
        tmpl_dirs = []
        if (nb_dir / '.templates').is_dir():
            tmpl_dirs.append((nb_dir / '.templates', ''))
        for sub in sorted(nb_dir.rglob('.templates')):
            if sub == nb_dir / '.templates' or not sub.is_dir():
                continue
            rel = sub.parent.relative_to(nb_dir)
            tmpl_dirs.append((sub, str(rel)))

        for tdir, subfolder in tmpl_dirs:
            for f in sorted(tdir.glob('*.md')):
                if f.name.startswith('.'):
                    continue
                key = f'{nb_name}/{subfolder}/{f.stem}' if subfolder else f'{nb_name}/{f.stem}'
                if key in seen:
                    continue
                seen.add(key)
                try:
                    preview = f.read_text(errors='replace')[:200]
                except OSError:
                    preview = ''
                templates.append({
                    'name':      f.stem,
                    'path':      str(f),
                    'scope':     'local',
                    'notebook':  nb_name,
                    'subfolder': subfolder,
                    'preview':   preview,
                })

    # Global templates
    if global_dir.is_dir():
        for f in sorted(global_dir.glob('*.md')):
            if f.name.startswith('.'):
                continue
            key = f'global/{f.stem}'
            if key in seen:
                continue
            seen.add(key)
            try:
                preview = f.read_text(errors='replace')[:200]
            except OSError:
                preview = ''
            templates.append({
                'name':      f.stem,
                'path':      str(f),
                'scope':     'global',
                'notebook':  '',
                'subfolder': '',
                'preview':   preview,
            })

    # Annotation templates — .template-annotation.md anywhere in a notebook tree
    for nb_dir in sorted(NB_DIR.iterdir()):
        if not nb_dir.is_dir() or nb_dir.name.startswith('.') or nb_dir.name.startswith('-'):
            continue
        nb_name = nb_dir.name
        for f in sorted(nb_dir.rglob('.template-annotation.md')):
            rel = f.parent.relative_to(nb_dir)
            subfolder = str(rel) if str(rel) != '.' else ''
            key = f'{nb_name}/{subfolder}/.template-annotation' if subfolder else f'{nb_name}/.template-annotation'
            if key in seen:
                continue
            seen.add(key)
            try:
                preview = f.read_text(errors='replace')[:200]
            except OSError:
                preview = ''
            templates.append({
                'name':          '.template-annotation',
                'path':          str(f),
                'scope':         'annotation',
                'notebook':      nb_name,
                'subfolder':     subfolder,
                'template_type': 'annotation',
                'preview':       preview,
            })

    # Export templates — one per notebook + global
    for nb_dir in sorted(NB_DIR.iterdir()):
        if not nb_dir.is_dir() or nb_dir.name.startswith('.') or nb_dir.name.startswith('-'):
            continue
        loc = nb_dir / '.export.template.html'
        if loc.exists():
            key = f'{nb_dir.name}/.export.template.html'
            if key not in seen:
                seen.add(key)
                templates.append({
                    'name':          '.export.template.html',
                    'path':          str(loc),
                    'scope':         'local',
                    'notebook':      nb_dir.name,
                    'template_type': 'export_html',
                })
    global_export = NB_DIR / '.export.template.html'
    if global_export.exists():
        key = 'global/.export.template.html'
        if key not in seen:
            seen.add(key)
            templates.append({
                'name':          '.export.template.html',
                'path':          str(global_export),
                'scope':         'global',
                'notebook':      '',
                'template_type': 'export_html',
            })

    user = session.get('user', {})
    templates = [t for t in templates if _template_path_ok(user, t['path'])]
    return jsonify({'templates': templates})


@app.route('/api/templates', methods=['POST'])
def api_save_template():
    data     = request.get_json() or {}
    name     = re.sub(r'\s+', '-', re.sub(r'[^\w\s-]', '', data.get('name', '').strip()).strip())
    content  = data.get('content', '')
    scope    = data.get('scope', 'global')
    notebook = data.get('notebook', 'home')
    user     = session.get('user', {})
    if scope in ('annotation', 'local') and not _safe_notebook(notebook):
        return jsonify({'error': 'invalid notebook'}), 400
    # annotation: folder; local: subfolder (the Templates view's "Duplicate to: notebook + folder")
    folder = (data.get('folder') if scope == 'annotation' else data.get('subfolder')) or ''
    folder = folder.strip('/')
    if folder and any(part in ('', '.', '..') or part.startswith('.') for part in folder.split('/')):
        return jsonify({'error': 'invalid folder'}), 400
    if folder and not (NB_DIR / notebook / folder).is_dir():
        return jsonify({'error': 'no such folder'}), 400
    if scope == 'annotation':
        tdir   = NB_DIR / notebook / folder if folder else NB_DIR / notebook
        tpath  = tdir / '.template-annotation.md'
        if not tdir.is_dir() or not _template_path_ok(user, tpath, write=True):
            return jsonify({'error': 'forbidden'}), 403
        tpath.write_text(content)
        return jsonify({'success': True, 'path': str(tpath), 'scope': scope})
    if not name:
        return jsonify({'error': 'name required'}), 400
    tdir = (NB_DIR / notebook / folder / '.templates') if scope == 'local' else GLOBAL_TEMPLATES_DIR
    tpath = tdir / f"{name}.md"
    if (scope == 'local' and not (NB_DIR / notebook).is_dir()) or not _template_path_ok(user, tpath, write=True):
        return jsonify({'error': 'forbidden'}), 403
    tdir.mkdir(parents=True, exist_ok=True)
    tpath.write_text(content)
    return jsonify({'success': True, 'path': str(tpath), 'scope': scope, 'name': name})


@app.route('/api/template')
def api_get_template():
    path = request.args.get('path', '').strip()
    if not path:
        return jsonify({'error': 'path required'}), 400
    tpath = Path(path)
    if not _template_path_ok(session.get('user', {}), tpath):
        return jsonify({'error': 'forbidden'}), 403
    if not tpath.exists():
        return jsonify({'error': 'not found'}), 404
    return jsonify({'content': tpath.read_text(errors='replace'), 'name': tpath.stem})


@app.route('/api/template', methods=['PUT'])
def api_update_template():
    data    = request.get_json() or {}
    path    = data.get('path', '').strip()
    content = data.get('content', '')
    if not path:
        return jsonify({'error': 'path required'}), 400
    tpath = Path(path)
    if not _template_path_ok(session.get('user', {}), tpath, write=True):
        return jsonify({'error': 'forbidden'}), 403
    if not tpath.exists():
        return jsonify({'error': 'not found'}), 404
    tpath.write_text(content)
    return jsonify({'success': True})


@app.route('/api/template/default')
def api_get_template_default():
    """Return the auto-default template for a notebook (exactly one in its .templates/).
    If ?folder=items is given, check {notebook}/{folder}/.templates/ first."""
    notebook = request.args.get('notebook', '').strip()
    folder   = request.args.get('folder', '').strip().strip('/')
    if not notebook or not _safe_notebook(notebook) or '..' in folder.split('/'):
        return jsonify({'template': None})

    def _pick(tmpl_dir):
        if not tmpl_dir.is_dir():
            return None
        templates = sorted(
            f for f in tmpl_dir.iterdir()
            if f.is_file() and not f.name.startswith('.') and f.suffix in ('.md', '.txt', '.org')
        )
        if len(templates) == 1:
            t = templates[0]
            return {'name': t.stem, 'path': str(t)}
        return None

    if folder:
        result = _pick(NB_DIR / notebook / folder / '.templates')
        if result:
            return jsonify({'template': result, 'folder': folder})

    result = _pick(NB_DIR / notebook / '.templates')
    return jsonify({'template': result})


@app.route('/api/template/default', methods=['POST'])
def api_set_template_default():
    """Copy a template into a notebook's .templates/ dir, making it the auto-default."""
    data          = request.get_json() or {}
    template_path = data.get('template_path', '').strip()
    notebook      = data.get('notebook', '').strip()
    if not template_path or not notebook:
        return jsonify({'error': 'template_path and notebook required'}), 400
    if not _safe_notebook(notebook) or not (NB_DIR / notebook).is_dir():
        return jsonify({'error': 'invalid notebook'}), 400
    user = session.get('user', {})
    src = Path(template_path)
    dest_dir = NB_DIR / notebook / '.templates'
    dest = dest_dir / src.name
    if not _template_path_ok(user, src) or not _template_path_ok(user, dest, write=True):
        return jsonify({'error': 'forbidden'}), 403
    if not src.is_file():
        return jsonify({'error': 'template not found'}), 404
    dest_dir.mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copy2(src, dest)
    return jsonify({'success': True, 'path': str(dest)})


@app.route('/api/template', methods=['DELETE'])
def api_delete_template():
    path = request.args.get('path', '').strip()
    if not path:
        return jsonify({'error': 'path required'}), 400
    tpath = Path(path)
    if not _template_path_ok(session.get('user', {}), tpath, write=True):
        return jsonify({'error': 'forbidden'}), 403
    if not tpath.exists():
        return jsonify({'error': 'not found'}), 404
    tpath.unlink()
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# API: HTML export templates (.export.template.html)
# ---------------------------------------------------------------------------

# Default starter template — modern grayscale + indigo accent
_EXPORT_TEMPLATE_STARTER = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{{title}}</title>
  <style>
    :root {
      --text:         #1a1a1a;
      --text-muted:   #6b7280;
      --bg:           #ffffff;
      --bg-alt:       #f7f7f8;
      --border:       #e5e7eb;
      --accent:       #6366f1;
      --accent-light: #eef2ff;
    }
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: 'Segoe UI', system-ui, -apple-system, sans-serif;
      font-size: 15px;
      line-height: 1.75;
      color: var(--text);
      background: var(--bg);
      max-width: 760px;
      margin: 0 auto;
      padding: 52px 36px;
    }
    h1, h2, h3, h4, h5, h6 {
      font-weight: 600;
      line-height: 1.3;
      color: #111;
      margin: 1.8em 0 0.5em;
    }
    h1 { font-size: 2em;   border-bottom: 2px solid var(--accent); padding-bottom: 0.3em; }
    h2 { font-size: 1.4em; color: #222; }
    h3 { font-size: 1.15em; }
    h1:first-child, h2:first-child, h3:first-child { margin-top: 0; }
    p { margin: 0.8em 0; }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    strong { font-weight: 600; }
    em     { font-style: italic; }
    code {
      font-family: 'Cascadia Code', 'Fira Code', 'Consolas', monospace;
      font-size: 0.875em;
      background: var(--bg-alt);
      border: 1px solid var(--border);
      padding: 1px 5px;
      border-radius: 4px;
    }
    pre {
      background: var(--bg-alt);
      border: 1px solid var(--border);
      border-left: 3px solid var(--accent);
      padding: 14px 18px;
      border-radius: 6px;
      overflow-x: auto;
      margin: 1em 0;
    }
    pre code { background: none; border: none; padding: 0; font-size: 0.9em; }
    blockquote {
      margin: 1em 0;
      padding: 0.6em 1.2em;
      border-left: 3px solid var(--accent);
      background: var(--accent-light);
      color: var(--text-muted);
      border-radius: 0 6px 6px 0;
    }
    table { border-collapse: collapse; width: 100%; margin: 1em 0; font-size: 0.93em; }
    th {
      background: var(--accent);
      color: #fff;
      padding: 8px 14px;
      text-align: left;
      font-weight: 600;
    }
    td { border-bottom: 1px solid var(--border); padding: 8px 14px; }
    tr:nth-child(even) td { background: var(--bg-alt); }
    img { max-width: 100%; border-radius: 6px; display: block; margin: 1em 0; }
    hr  { border: none; border-top: 1px solid var(--border); margin: 2em 0; }
    ul, ol { padding-left: 1.5em; margin: 0.6em 0; }
    li { margin: 0.25em 0; }
    /* nb codeblock headers */
    .nb-hl-header, .nb-tw-block > *:first-child {
      font-size: 0.78em; color: var(--text-muted); margin-bottom: 4px;
    }
    @media print {
      body { padding: 0; max-width: none; }
      a { color: inherit; }
      pre { border-left-color: #888; }
      h1  { border-bottom-color: #888; }
    }
  </style>
</head>
<body>
{{content}}
</body>
</html>
"""


def _find_export_template(notebook: str = '') -> str | None:
    """Return .export.template.html content; notebook-level overrides global."""
    if notebook:
        local = NB_DIR / notebook / '.export.template.html'
        if local.exists():
            return local.read_text(errors='replace')
    global_ = NB_DIR / '.export.template.html'
    if global_.exists():
        return global_.read_text(errors='replace')
    return None


@app.route('/api/export-template', methods=['POST'])
def api_create_export_template():
    """Create a starter .export.template.html at global or notebook scope."""
    data     = request.get_json() or {}
    scope    = data.get('scope', 'global')
    notebook = data.get('notebook', '').strip()
    local    = scope == 'local' and notebook
    if local and (not _safe_notebook(notebook) or not (NB_DIR / notebook).is_dir()):
        return jsonify({'error': 'invalid notebook'}), 400
    dest = NB_DIR / notebook / '.export.template.html' if local else NB_DIR / '.export.template.html'
    if not _template_path_ok(session.get('user', {}), dest, write=True):
        return jsonify({'error': 'forbidden'}), 403
    if dest.exists():
        return jsonify({'error': 'already exists', 'path': str(dest)}), 409
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(_EXPORT_TEMPLATE_STARTER, encoding='utf-8')
    return jsonify({'success': True, 'path': str(dest)})


# ---------------------------------------------------------------------------
# API: Serve raw file (images, audio, video, PDF …)
# ---------------------------------------------------------------------------

def _selector_disk_path(selector):
    """notebook:path -> the Path it names on disk, or None. The path must stay inside the
    notebook it names: 'home:../.users/x.md' is None (found 2026-10-05, it used to resolve
    anywhere inside NB_DIR, so any user could read password hashes). Dotfolder selectors
    ('.users:x.md') resolve inside that dotfolder; their callers check admin access."""
    if ':' not in selector:
        return None
    nb_name, rel = selector.split(':', 1)
    if not nb_name or '/' in nb_name or nb_name in ('.', '..') or not rel:
        return None
    # Lexical, not resolve(): a symlink inside a notebook (nb:README.md -> ~/dev/...) is the
    # author's choice; what must not happen is '../' in the selector walking out.
    base = Path(os.path.normpath(NB_DIR / nb_name))
    p = Path(os.path.normpath(base / rel))
    try:
        p.relative_to(base)
    except ValueError:
        return None
    return p if p.exists() else None


def _confined_to_selector(selector, path):
    """Path, resolved, if it lies in the notebook the selector names (or, for a selector with no
    notebook, in a regular non-dot notebook); else None. Applied to `nb show` results too: nb
    itself follows '../' (`nb show home:../.users/x.md --path` prints .../home/../.users/x.md)."""
    try:
        p = Path(os.path.normpath(path))   # lexical: symlinks inside a notebook are fine
        top = p.relative_to(os.path.normpath(NB_DIR)).parts[0]
    except (ValueError, OSError, IndexError):
        return None
    if ':' in selector:
        return p if top == selector.split(':', 1)[0] else None
    return None if top.startswith('.') else p


def _is_plain_path_selector(selector):
    """notebook:folder/file.ext -- names a file directly, so `nb show` isn't needed (ids and
    titles like home:1 still are)."""
    rel = selector.split(':', 1)[1] if ':' in selector else ''
    last = rel.rsplit('/', 1)[-1]
    return '.' in last.lstrip('.') or (last.startswith('.') and last.endswith('.md'))


def _resolve_to_nb_path(selector):
    """Return Path within NB_DIR for selector, or None on error/traversal.

    Absolute-path selector (no notebook:path shape at all) -- a real,
    already-supported form elsewhere (api_note's own `elif
    selector.startswith('/')` branch, _resolve_abs_selector) that this
    shared helper never handled, so any of this function's 40+ other
    callers 404'd on a selector api_note itself would happily resolve.
    Resolved directly rather than shelling out to `nb show`, which doesn't
    understand a raw filesystem path as a selector at all."""
    if selector.startswith('/'):
        try:
            p = Path(selector).resolve()
            p.relative_to(NB_DIR.resolve())
        except (ValueError, OSError):
            return None
        return p if p.exists() else None

    # A plain notebook:path.ext names its file: no `nb` subprocess (~0.14 s) needed.
    if _is_plain_path_selector(selector):
        p = _selector_disk_path(selector)
        if p is not None:
            return p
        if '..' in selector.split(':', 1)[-1].split('/'):
            return None   # escapes its notebook; don't let `nb show` follow it

    path_r = run_nb('show', selector, '--path')
    if nb_ok(path_r):
        return _confined_to_selector(selector, path_r['stdout'].strip())
    # Fallback for non-indexed files (images, attachments) via direct path construction.
    # nb show won't find them but the file exists at NB_DIR/notebook/rel_path.
    return _selector_disk_path(selector)


def _notebook_for_path(note_path: Path) -> str:
    """Real notebook name for a resolved note path, derived from its actual
    location under NB_DIR — not by string-splitting a selector on ':',
    which silently falls back to the wrong default ('home') whenever the
    selector that reached this note wasn't a notebook:path one (e.g. the
    absolute-path form _resolve_to_nb_path now also resolves directly).
    Confirmed live 2026-09-01: quote/invoice generation crashed with
    `ValueError: '.../Aarons-house' is not in the subpath of '.../home'`
    when the note was opened via such a selector — 'home' was never the
    right notebook, the string-split just couldn't tell. Mirrors
    _resolve_abs_selector's own path-based notebook derivation, used there
    for access control; falls back to 'home' only if note_path genuinely
    isn't under any real notebook."""
    try:
        rel = note_path.resolve().relative_to(NB_DIR.resolve())
    except (ValueError, OSError):
        return 'home'
    top = rel.parts[0] if rel.parts else ''
    return _safe_notebook(top) or 'home'


@app.route('/api/file')
def api_file():
    """Serve the raw file so the browser can render it natively."""
    selector = request.args.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': 'not found'}), 404
    return send_file(fpath, conditional=True)


_GALLERY_IMAGE_EXTS = frozenset({'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.avif', '.bmp'})
_IMAGE_EMBED_MAX_MB = 15


def _nearest_image_dir(note_dir: Path, create_if_missing: bool = False) -> Path | None:
    """Walk up from note_dir looking for the nearest images/ folder, stopping
    at the NB_DIR boundary -- same walk-up /api/gallery's no-path-arg branch
    already used inline. With create_if_missing, falls back to creating
    note_dir/images when nothing was found anywhere in the chain, rather than
    returning None."""
    for d in [note_dir, *note_dir.parents]:
        try:
            d.relative_to(NB_DIR)
        except ValueError:
            break
        candidate = d / 'images'
        if candidate.is_dir():
            return candidate
    if create_if_missing:
        new_dir = note_dir / 'images'
        new_dir.mkdir(exist_ok=True)
        return new_dir
    return None


@app.route('/api/gallery')
def api_gallery():
    """Return sorted list of images from the nearest images/ folder.

    path param:
      absent  — walk up from note dir to find first images/ folder
      '.'     — look only in note_dir/images/; return [] if absent (vanish)
      selector — use that explicit path directly
    """
    selector = request.args.get('selector', '').strip()
    path_arg  = request.args.get('path', '').strip()

    def list_images(img_dir: Path) -> list[dict]:
        out = []
        for f in sorted(img_dir.iterdir()):
            if not f.is_file() or f.name.startswith('.'):
                continue
            if f.suffix.lower() not in _GALLERY_IMAGE_EXTS:
                continue
            try:
                rel   = f.relative_to(NB_DIR)
                parts = rel.parts
                sel   = f'{parts[0]}:{"/".join(parts[1:])}' if len(parts) >= 2 else str(f)
            except ValueError:
                continue
            out.append({'name': f.stem, 'filename': f.name,
                        'url': f'/api/file?selector={sel}', 'selector': sel})
        return out

    note_dir: Path | None = None
    if selector:
        fpath = _resolve_to_nb_path(selector)
        if fpath:
            note_dir = fpath.parent if fpath.is_file() else fpath

    if path_arg == '.':
        if note_dir is None:
            return jsonify({'images': []})
        candidate = note_dir / 'images'
        return jsonify({'images': list_images(candidate) if candidate.is_dir() else []})

    if path_arg:
        if ':' in path_arg:
            # confined to the named notebook ('home:../.users' is refused)
            p = _selector_disk_path(path_arg.rstrip('/'))
            if p is None:
                return jsonify({'error': 'path outside its notebook'}), 400
        else:
            p = Path(path_arg).expanduser().resolve()
        try:
            p.relative_to(NB_DIR)
        except ValueError:
            return jsonify({'error': 'path outside NB_DIR'}), 400
        return jsonify({'images': list_images(p) if p.is_dir() else []})

    # Walk up from note_dir; stop at NB_DIR boundary
    if note_dir is None:
        return jsonify({'images': []})
    found = _nearest_image_dir(note_dir, create_if_missing=False)
    return jsonify({'images': list_images(found) if found else []})


@app.route('/api/note/image-embed', methods=['POST'])
def api_note_image_embed():
    """Save an uploaded image into a note's nearest images/ folder (creating
    one next to the note if none exists anywhere in the walk-up chain) and
    return its selector -- backend for the Edit-mode camera-button /
    Ctrl+Shift+1 image-embed flow (main.js's _openImageEmbedModal). Mirrors
    api_item_new's direct-write-plus-manual-git-commit pattern (app.py,
    /api/item/new) rather than shelling out to `nb import`, since both the
    target folder and final filename are resolved here."""
    selector = request.form.get('selector', '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400

    note_path = _resolve_to_nb_path(selector)
    if not note_path or not note_path.exists() or not note_path.is_file():
        return jsonify({'error': 'note not found'}), 404
    blocked = _locked(note_path, note=False)
    if blocked:
        return blocked

    notebook = _notebook_for_path(note_path)
    meta, _  = parse_frontmatter(note_path.read_text(errors='replace'))
    nb_meta  = _folder_config(notebook, str(note_path))
    user     = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user') or not _can_access(user, meta, nb_meta):
        return jsonify({'error': 'forbidden'}), 403

    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'file required'}), 400

    ext = Path(f.filename).suffix.lower()
    if ext not in _GALLERY_IMAGE_EXTS:
        return jsonify({'error': f'unsupported image type: {ext or "(none)"}'}), 400

    max_bytes = _IMAGE_EMBED_MAX_MB * 1024 * 1024
    chunk = f.read(max_bytes + 1)
    if len(chunk) > max_bytes:
        return jsonify({'error': f'exceeds {_IMAGE_EMBED_MAX_MB} MB limit'}), 400

    note_dir = note_path.parent
    images_dir = _nearest_image_dir(note_dir, create_if_missing=False)
    newly_created = images_dir is None
    if newly_created:
        images_dir = note_dir / 'images'
        images_dir.mkdir(exist_ok=True)

    safe_name = Path(f.filename).name.replace('/', '_').replace('..', '_')
    stem, suffix = Path(safe_name).stem, Path(safe_name).suffix
    # Optional caller-supplied rename (main.js's Browse-upload flow only --
    # never offered for an already-existing image picked via the Images
    # source, since renaming a file other notes might already reference is a
    # different, riskier operation). Extension always comes from the real
    # uploaded file, never from this field, so a user can't mismatch content
    # and extension by typing one in.
    desired = request.form.get('filename', '').strip()
    if desired:
        desired_stem = re.sub(r'[^A-Za-z0-9_-]', '_', Path(desired).stem)
        if desired_stem:
            stem = desired_stem
            safe_name = f'{stem}{suffix}'
    candidate_name = safe_name
    n = 1
    while (images_dir / candidate_name).exists():
        candidate_name = f'{stem}-{n}{suffix}'
        n += 1

    try:
        (images_dir / candidate_name).write_bytes(chunk)
    except OSError as e:
        return jsonify({'error': str(e)}), 500

    nb_path = NB_DIR / notebook
    rel_images_dir = images_dir.relative_to(nb_path)
    git_add_paths = [str(rel_images_dir / candidate_name), str(rel_images_dir / '.index')]

    _nb_index_reconcile(images_dir)
    if newly_created:
        _nb_index_reconcile(images_dir.parent)
        git_add_paths.append(str(images_dir.parent.relative_to(nb_path) / '.index'))

    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add'] + git_add_paths, cwd=str(nb_path), capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', f'[nb] Embed image: {candidate_name}'],
                   cwd=str(nb_path), capture_output=True, env=env)

    rel = (images_dir / candidate_name).relative_to(NB_DIR)
    parts = rel.parts
    sel = f'{parts[0]}:{"/".join(parts[1:])}'

    return jsonify({
        'selector': sel,
        'name': Path(candidate_name).stem,
        'url': f'/api/file?selector={sel}',
    })


@app.route('/api/preview')
def api_preview():
    """Return a renderable preview for non-text file types."""
    selector = request.args.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': 'not found'}), 404

    itype = classify(fpath.name)

    # .html/.htm classify() as 'code' (rendered as source by default, see main.js's
    # code-type view-mode toggle) -- checked by extension here, not itype, since this
    # branch is reached on-demand from that toggle's "Rendered" button, not from the
    # note's own type.
    if fpath.suffix.lower() in ('.html', '.htm'):
        try:
            html = fpath.read_text(errors='replace')
            return jsonify({'type': 'html', 'html': _sanitize_html(html)})
        except OSError as e:
            return jsonify({'error': str(e)}), 500

    if itype in ('ebook', 'document'):
        try:
            r = subprocess.run(
                ['pandoc', '--to=html5', '--no-highlight', '--', str(fpath)],
                capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                return jsonify({'type': 'html', 'html': _sanitize_html(r.stdout)})
            return jsonify({'type': 'unavailable',
                            'error': f'pandoc failed: {r.stderr.strip()[:200]}'})
        except FileNotFoundError:
            return jsonify({'type': 'unavailable', 'error': 'pandoc not installed'})
        except subprocess.TimeoutExpired:
            return jsonify({'type': 'unavailable', 'error': 'pandoc timed out'})

    if itype == 'archive':
        return jsonify({'type': 'listing', 'text': _list_archive(fpath)})

    # Fallback: try reading as text
    try:
        return jsonify({'type': 'text', 'text': fpath.read_text(errors='replace')})
    except OSError as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/render')
def api_render():
    """Server-side markdown render for large/plain notes (large: true frontmatter or >100 KB).
    Returns clean HTML without custom codeblock widgets or wikilink spans."""
    selector = request.args.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': 'not found'}), 404
    try:
        raw = fpath.read_text(errors='replace')
    except OSError as e:
        return jsonify({'error': str(e)}), 500
    _, body = parse_frontmatter(raw)
    try:
        import markdown as _md
        html = _md.markdown(body, extensions=['fenced_code', 'tables'])
    except Exception as e:
        return jsonify({'error': f'render failed: {e}'}), 500
    return jsonify({'html': html})


# ── Cross-reference infrastructure ───────────────────────────────────────────
_xref_cache: dict = {}  # {notebook: {'mtime': float, 'index': dict}}

_XREF_STOP = frozenset({
    'a','an','the','and','or','but','in','on','at','to','for','of',
    'with','by','from','as','is','was','are','were','be','been','being',
    'have','has','had','do','does','did','will','would','could','should',
    'may','might','shall','can','into','through','during','before',
    'after','above','below','between','each','all','both','few','more',
    'most','other','some','such','no','not','only','same','so','than',
    'too','very','just','also','that','this','these','those','its','it',
    'we','you','he','she','they','them','their','our','your','his','her',
    'what','which','who','when','where','why','how','if','then',
    'use','using','used','file','files','note','notes','see','about',
})

_STEM_RULES_XREF = [
    ('ations',''), ('ation',''), ('ings',''),  ('ing',''),
    ('ions',''),   ('ion',''),   ('ments',''), ('ment',''),
    ('ness',''),   ('ities',''), ('ity',''),   ('ies','y'),
    ('ves','f'),   ('ed',''),    ('ly',''),    ('er',''),
    ('es',''),     ('s',''),
]

def _stem_xref(word: str) -> str:
    w = re.sub(r'[^a-z0-9]', '', word.lower())
    if len(w) < 4:
        return w
    for suf, rep in _STEM_RULES_XREF:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[:-len(suf)] + rep
    return w

def _build_xref_index(scan_dir: Path, notebook: str) -> dict:
    """Build inverted index: stem → [{selector, title}] from titles + annotation free text."""
    index: dict = {}
    for fpath in sorted(scan_dir.glob('*.md')):
        if fpath.name.startswith('.'):
            continue
        try:
            raw = fpath.read_text(errors='replace')
        except OSError:
            continue
        meta, body = parse_frontmatter(raw)
        title = meta.get('title') or note_title(fpath.name, body)
        if not title:
            continue
        sel   = f'{notebook}:{fpath.relative_to(NB_DIR / notebook)}'
        entry = {'selector': sel, 'title': title}
        texts = [title]
        ann   = _annotation_path(str(fpath))
        if ann.exists():
            try:
                texts.append(ann.read_text(errors='replace'))
            except OSError:
                pass
        stems_seen: set = set()
        for text in texts:
            for word in re.findall(r'[a-zA-Z][a-zA-Z0-9-]*', text):
                stem = _stem_xref(word)
                if not stem or len(stem) < 3 or stem in _XREF_STOP or stem in stems_seen:
                    continue
                stems_seen.add(stem)
                index.setdefault(stem, []).append(entry)
    return index


@app.route('/api/xref')
def api_xref():
    """Cross-reference lookup: for a set of stems, return matching notes in a target.
    target param: 'hledger:' (whole notebook) or 'accts:tutorial/' (folder).
    Uses prefix matching (min 5 chars) for fuzzy plural/conjugation handling."""
    target    = request.args.get('target', '').strip()
    stems_raw = request.args.get('stems', '').strip()
    if not target or not stems_raw:
        return jsonify({'error': 'target and stems required'}), 400
    # Parse "notebook:" or "notebook:folder/" or "notebook:/folder/"
    notebook, _, folder = target.partition(':')
    notebook = notebook.strip()
    folder   = folder.strip().lstrip('/')
    nb_dir   = NB_DIR / notebook
    scan_dir = (nb_dir / folder) if folder else nb_dir
    if not scan_dir.is_dir():
        return jsonify({'error': f'target {target!r} not found'}), 404
    try:
        dir_mtime = scan_dir.stat().st_mtime
    except OSError:
        dir_mtime = 0.0
    cached = _xref_cache.get(target)
    if not cached or cached['mtime'] != dir_mtime:
        _xref_cache[target] = {'mtime': dir_mtime, 'index': _build_xref_index(scan_dir, notebook)}
    index = _xref_cache[target]['index']
    query_stems = [s for s in stems_raw.split(',') if s]
    result = {}
    for qs in query_stems:
        seen:    set  = set()
        matches: list = []
        for idx_stem, entries in index.items():
            plen = min(len(qs), len(idx_stem))
            if idx_stem == qs or (plen >= 5 and (idx_stem.startswith(qs) or qs.startswith(idx_stem))):
                for e in entries:
                    if e['selector'] not in seen:
                        seen.add(e['selector'])
                        matches.append(e)
        if matches:
            result[qs] = matches
    return jsonify(result)


@app.route('/api/xref/headings')
def api_xref_headings():
    """Heading-to-heading cross-reference: match query stems against headings in a specific file.
    Returns same shape as /api/xref: {stem: [{selector, title}]} where title is the heading text."""
    selector  = request.args.get('selector', '').strip()
    stems_raw = request.args.get('stems', '').strip()
    if not selector or not stems_raw:
        return jsonify({'error': 'selector and stems required'}), 400
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': f'selector {selector!r} not found'}), 404
    raw = fpath.read_text(errors='replace')
    _, body = parse_frontmatter(raw)
    query_stems = [s for s in stems_raw.split(',') if s]
    result: dict = {}
    for line in body.splitlines():
        m = re.match(r'^(#{1,6})\s+(.*)', line)
        if not m:
            continue
        heading_text = m.group(2).strip()
        heading_stems: set = set()
        for word in re.findall(r'[a-zA-Z][a-zA-Z0-9-]*', heading_text):
            stem = _stem_xref(word)
            if stem and len(stem) >= 3 and stem not in _XREF_STOP:
                heading_stems.add(stem)
        entry = {'selector': selector, 'title': heading_text}
        for qs in query_stems:
            for hs in heading_stems:
                plen = min(len(qs), len(hs))
                if hs == qs or (plen >= 5 and (hs.startswith(qs) or qs.startswith(hs))):
                    result.setdefault(qs, [])
                    if not any(r['title'] == heading_text for r in result[qs]):
                        result[qs].append(entry)
                    break
    return jsonify(result)


@app.route('/api/open', methods=['POST'])
def api_open():
    """Open a file in the system's default desktop application (xdg-open)."""
    data = request.get_json() or {}
    selector = data.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': 'not found'}), 404
    try:
        subprocess.Popen(['xdg-open', str(fpath)])
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# Taskwarrior is handed user-written filters (tw blocks, {{tw:}} queries). `task` treats any word
# that names a command as the command, abbreviations included (`exec` runs `execute`, which runs a
# shell command), and rc./rc: words as config overrides. So a bare filter word may not be a
# command or alias or the start of one (abbreviation minimum pinned at 2), and no word an override;
# the only command is the one nb-web appends (2026-10-13). Abbreviations stay on: switching them
# off breaks attribute abbreviations (`pro:`, `pri:`), which have a colon and are never commands.
_TW_RC = ['rc.hooks=off', 'rc.confirmation=no', 'rc.abbreviation.minimum=2']
_TW_COMMANDS = frozenset((
    'active add all annotate append blocked blocking burndown.daily burndown.monthly burndown.weekly '
    'calc calendar colors columns commands completed config context count delete denotate diagnostics '
    'done duplicate edit execute export ghistory.annual ghistory.daily ghistory.monthly ghistory.weekly '
    'help history.annual history.daily history.monthly history.weekly ids import information list log '
    'logo long ls minimal modify newest news next oldest overdue prepend projects purge ready recurring '
    'reports show start stats stop summary synchronize sync tags timesheet udas unblocked undo uuids '
    'version waiting rm burndown ghistory history').split())   # 2.6.2 `task _commands` + default aliases
_tw_alias_cache = None


def _tw_reserved():
    """Command names plus this machine's aliases (`task _aliases`, read once)."""
    global _tw_alias_cache
    if _tw_alias_cache is None:
        try:
            out = subprocess.run(['task', 'rc.hooks=off', '_aliases'], capture_output=True, text=True,
                                 timeout=5, env={**os.environ, 'NO_COLOR': '1', 'TERM': 'dumb'}).stdout
            _tw_alias_cache = frozenset(w for w in out.split() if re.fullmatch(r'[A-Za-z][\w.-]*', w))
        except (OSError, subprocess.TimeoutExpired):
            _tw_alias_cache = frozenset()
    return _TW_COMMANDS | _tw_alias_cache


def _tw_filter_args(words):
    """The filter words, or ValueError naming the first that task would not read as a filter."""
    reserved = _tw_reserved()
    for w in words:
        for piece in re.split(r'[()\s]+', w):
            if piece.startswith(('rc.', 'rc:')):
                raise ValueError(f'not a filter: {piece}')
            bare = piece and not re.search(r'[:=]', piece) and piece[0] not in '+-/0123456789'
            if bare and (piece in reserved or (len(piece) >= 2 and any(c.startswith(piece) for c in reserved))):
                raise ValueError(f'not a filter: {piece}')
    return list(words)


@app.route('/api/task-info')
def api_task_info():
    uuid = request.args.get('uuid', '').strip()
    if not uuid or not re.match(r'^[a-f0-9\-]{8,}$', uuid):
        return jsonify({'output': '', 'success': False}), 400
    try:
        result = subprocess.run(
            ['task', 'rc.hooks=off', f'uuid.startswith:{uuid}', 'information'],
            capture_output=True, text=True,
            env={**os.environ, 'NO_COLOR': '1', 'TERM': 'dumb'},
        )
        output = strip_ansi(result.stdout.strip()) if result.returncode == 0 else ''
        return jsonify({'output': output, 'success': bool(output)})
    except FileNotFoundError:
        return jsonify({'output': '', 'success': False, 'error': 'task not found'})


@app.route('/api/task-query')
def api_task_query():
    """Run a read-only taskwarrior filter and return exported JSON tasks."""
    q = request.args.get('q', '').strip()
    try:
        filter_args = _tw_filter_args(q.split())
    except ValueError as e:
        return jsonify({'error': f'Only a filter is allowed ({e})'}), 400
    try:
        result = subprocess.run(
            ['task'] + _TW_RC + filter_args + ['export'],
            capture_output=True, text=True,
            env={**os.environ, 'NO_COLOR': '1', 'TERM': 'dumb'},
            timeout=10,
        )
        # task exits 1 for "no tasks match" — still valid
        tasks = json.loads(result.stdout or '[]')
        return jsonify({'tasks': tasks, **_tw_launch_info()})
    except FileNotFoundError:
        return jsonify({'error': 'taskwarrior not found'}), 500
    except (json.JSONDecodeError, subprocess.TimeoutExpired) as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/task-action', methods=['POST'])
def api_task_action():
    """Perform a single-task action: done, start, or stop."""
    if not _level_gte(session.get('user', {}).get('level', ''), 'user') or not _cb_write_allowed('tw'):
        return jsonify({'error': 'Write access denied'}), 403
    data   = request.get_json(silent=True) or {}
    uuid   = data.get('uuid', '').strip()
    action = data.get('action', '').strip()
    if not uuid or not re.match(r'^[a-f0-9\-]{8,}$', uuid):
        return jsonify({'error': 'invalid uuid'}), 400
    if action not in ('done', 'start', 'stop'):
        return jsonify({'error': 'action must be done, start, or stop'}), 400
    try:
        result = subprocess.run(
            ['task'] + _TW_RC + ['rc.context=none', f'uuid:{uuid}', action],
            capture_output=True, text=True,
            env={**os.environ, 'NO_COLOR': '1', 'TERM': 'dumb'},
            timeout=10,
        )
        return jsonify({'success': result.returncode == 0, 'stderr': result.stderr.strip()})
    except FileNotFoundError:
        return jsonify({'error': 'taskwarrior not found'}), 500


@app.route('/api/task-add', methods=['POST'])
def api_task_add():
    """Add a new task. The description goes after `--`, so it is only ever a description."""
    if not _level_gte(session.get('user', {}).get('level', ''), 'user') or not _cb_write_allowed('tw'):
        return jsonify({'error': 'Write access denied'}), 403
    data = request.get_json(silent=True) or {}
    desc = data.get('description', '').strip()
    if not desc:
        return jsonify({'error': 'description required'}), 400
    cmd = ['task'] + _TW_RC + ['add']
    if data.get('project'):
        cmd.append(f'project:{data["project"].strip()}')
    date_field = data.get('date_field', 'due').strip()
    date_value = data.get('date_value', '').strip()
    if date_value and date_field in ('due', 'scheduled', 'wait', 'until'):
        cmd.append(f'{date_field}:{date_value}')
    if data.get('priority'):
        cmd.append(f'priority:{data["priority"].strip()}')
    import re as _re
    for tag in _re.split(r'[\s,]+', data.get('tags') or ''):
        t = tag.strip().lstrip('+')
        if t:
            cmd.append(f'+{t}')
    cmd += ['--', desc]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            env={**os.environ, 'NO_COLOR': '1', 'TERM': 'dumb'},
            timeout=10,
        )
        return jsonify({'success': result.returncode == 0, 'stderr': result.stderr.strip()})
    except FileNotFoundError:
        return jsonify({'error': 'taskwarrior not found'}), 500


# ── tw-nb-interop M6: a task's note, for a task tw-web's own Add dialog just made ──────────

_UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
_TASKNOTES_NB = 'tasknotes'   # tw.nb-plugin's default notebook (plan decision 13)


@app.route('/api/tw/embed-url')
def api_tw_embed_url():
    """Where the browser reaches tw-web, for framing its /embed-add ('' = not configured)."""
    if not _level_gte(session.get('user', {}).get('level', ''), 'user'):
        return jsonify({'error': 'forbidden'}), 403
    return jsonify({'url': _load_settings().get('tw_web_url', '')})


# ── tw-nb-interop M7 (a): what of Taskwarrior is here, asked before acting ─────────────────

TW_MISSING_TASK = "Taskwarrior isn't available here"
_tw_health_cache = {}   # {'at': monotonic, 'value': dict}


def _tw_health() -> dict:
    """`task` (found, version), `nb` and the `nb tw` plugin (found), and tw_web_url, for every
    feature to ask before acting instead of finding out by failing. 30 s cache; no subprocess
    when task isn't on PATH, so it's quick there too. tw-web's reachability is probed by the
    browser (NbWeb.twHealth): tw_web_url is the browser's address, and from the container
    localhost is the container."""
    hit = _tw_health_cache.get('value')
    if hit and time.monotonic() - _tw_health_cache.get('at', 0) < 30:
        return hit
    task = {'ok': False, 'version': '', 'error': TW_MISSING_TASK}
    if shutil.which('task'):
        try:
            r = subprocess.run(['task', '--version'], capture_output=True, text=True, input='',
                               env={**os.environ, 'NO_COLOR': '1'}, timeout=3)
            if r.returncode == 0 and r.stdout.strip():
                task = {'ok': True, 'version': r.stdout.strip().splitlines()[0], 'error': ''}
            else:
                task['error'] = "Taskwarrior is installed but doesn't start: " + \
                    (strip_ansi(r.stderr).strip().splitlines() or ['no output'])[0]
        except (OSError, subprocess.TimeoutExpired):
            task['error'] = "Taskwarrior is installed but didn't answer"
    plugin = NB_DIR / '.plugins' / 'tw.nb-plugin'
    value = {
        'task': task,
        'nb': {'ok': bool(shutil.which('nb'))},
        'plugin': {'ok': plugin.exists()},           # exists(): a symlink must resolve
        'tw_web_url': _load_settings().get('tw_web_url', ''),
    }
    _tw_health_cache.update(at=time.monotonic(), value=value)
    return value


@app.route('/api/tw/health')
def api_tw_health():
    if not _level_gte(session.get('user', {}).get('level', ''), 'user'):
        return jsonify({'error': 'forbidden'}), 403
    return jsonify(_tw_health())


TW_NB_PLUGIN_URL = 'https://raw.githubusercontent.com/linuxcaffe/nb-plugins/main/tw.nb-plugin'


@app.route('/api/tw/install-plugin', methods=['POST'])
def api_tw_install_plugin():
    """Install the nb-plugin tw that task notes need, from Add task's Install it button (djp
    2026-11-05: what needs an nb-plugin installs it, quietly or on a prompt). Admin floor: it
    fetches code from the network (invariant 17). Through run_nb, under nb's lock (72). One
    already there is kept (a symlink into a dev repo too)."""
    if not _level_gte(session.get('user', {}).get('level', ''), 'admin'):
        return jsonify({'error': 'forbidden'}), 403
    plugin = NB_DIR / '.plugins' / 'tw.nb-plugin'
    if not plugin.exists():
        r = run_nb('plugins', 'install', TW_NB_PLUGIN_URL)
        _tw_health_cache.clear()
        if r['returncode'] != 0 or not plugin.exists():
            why = strip_ansi(r['stderr'] or r['stdout']).strip().splitlines()
            return jsonify({'ok': False, 'error': (why[-1] if why else 'nb plugins install failed')[:200]}), 502
    return jsonify({'ok': True})


@app.route('/api/tw/note', methods=['POST'])
def api_tw_note():
    """Find or make task <uuid>'s note: `nb tw note <uuid> --porcelain [--notebook <nb>]`.
    The uuid is the only user value that reaches the command, and must be exactly a uuid
    (invariant 82). The notebook is gated like any create (17, 76, 79)."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user') or not _cb_write_allowed('tw'):
        return jsonify({'error': 'Write access denied'}), 403
    data = request.get_json(silent=True) or {}
    uuid = data.get('uuid')
    uuid = uuid.lower() if isinstance(uuid, str) else ''   # exact: no stripping, no padding
    if not _UUID_RE.fullmatch(uuid):
        return jsonify({'error': 'uuid required'}), 400
    given = data.get('notebook') or ''
    notebook = _safe_notebook(given) if isinstance(given, str) else None
    if given and (not notebook or notebook.startswith('-')):
        return jsonify({'error': 'bad notebook'}), 400
    target = notebook or _TASKNOTES_NB
    if not (NB_DIR / target).is_dir():
        return jsonify({'error': f'no notebook {target}'}), 404
    if not _notebook_in_scope(user, target) or not _can_write(user, None, target):
        return jsonify({'error': 'forbidden'}), 403
    blocked = _locked(NB_DIR / target, note=False)
    if blocked:
        return blocked
    r = run_nb('tw', 'note', uuid, '--porcelain', *(['--notebook', notebook] if notebook else []))
    if r['returncode'] != 0:
        return jsonify({'error': strip_ansi(r['stderr'] or r['stdout']) or 'nb tw note failed'}), 502
    out = {}
    for line in strip_ansi(r['stdout']).splitlines():
        k, sep, v = line.partition(': ')
        if sep:
            out[k.strip()] = v.strip()
    if not out.get('selector'):
        return jsonify({'error': 'nb tw note printed no selector'}), 502
    return jsonify({'selector': out['selector'], 'created': out.get('created') == 'yes'})



# ── tw-nb-interop M7 (c): nb-web's own Add/Edit form, for when tw-web isn't up ─────────────
# Every field is checked before it reaches `task` (invariant 82): project, due and priority are
# one safe token each, tags must work as +tag, the description goes after `--` (and may not look
# like an option of `nb tw add`).
_TW_FORM_TOKEN = {
    'project':  re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*'),
    'due':      re.compile(r'[A-Za-z0-9][A-Za-z0-9:+.-]*'),
    'priority': re.compile(r'[A-Za-z0-9]{1,10}'),
}
_TW_FORM_TAG = re.compile(r'[A-Za-z0-9_]+')


def _tw_form_fields(data, editing):
    """(description, attrs, tags, None) from a form's fields, or (…, error response).
    attrs: 'name:value' for each set field; when editing, 'name:' for a cleared one."""
    desc = data.get('description')
    desc = desc.strip() if isinstance(desc, str) else ''
    if not desc or desc.startswith('-'):
        return None, None, None, (jsonify({'error': 'a description, not starting with -'}), 400)
    attrs = []
    for name, rx in _TW_FORM_TOKEN.items():
        v = data.get(name) or ''
        v = v.strip() if isinstance(v, str) else ''
        if v and (not rx.fullmatch(v) or v.lower().startswith('rc.')):
            return None, None, None, (jsonify({'error': f'{name}: one word, no spaces ({v})'}), 400)
        if v or editing:
            attrs.append(f'{name}:{v}')
    raw = data.get('tags') or ''
    tags = [t.lstrip('+') for t in re.split(r'[\s,]+', raw if isinstance(raw, str) else '') if t]
    bad = [t for t in tags if not _TW_FORM_TAG.fullmatch(t)]
    if bad:
        return None, None, None, (jsonify({'error': f'tags: letters, digits and _ only ({", ".join(bad)})'}), 400)
    return desc, attrs, list(dict.fromkeys(tags)), None


# ── Join an existing note and an existing task (djp 2026-11-04) ──────────────────────────
# A save whose tw: gained a value, or the note menu's "Link to a task…", runs `nb tw link`: the
# plugin resolves an ID or a short uuid to the full uuid, annotates the task, and makes the note
# type: task unless it has a type of its own. A ref must look like one (invariant 82).
_TW_REF_RE = re.compile(r'\d{1,6}|[0-9a-f]{8}(?:-[0-9a-f]{4}){0,3}(?:-[0-9a-f]{12})?')


def _tw_refs(text):
    meta, _ = parse_frontmatter(text or '')
    v = meta.get('tw') if isinstance(meta, dict) else None
    return [str(x).strip() for x in (v if isinstance(v, list) else [v]) if x not in (None, '')]


def _link_new_tw_refs(path, old_text, new_text, user):
    """After a save: `nb tw link` each tw: value the save added. None when it added none."""
    new = [r for r in _tw_refs(new_text) if r not in _tw_refs(old_text)]
    if not new:
        return None
    out = {'linked': [], 'errors': []}
    sel = _path_selector(path)
    if not sel or not _level_gte(user.get('level', ''), 'user') or not _cb_write_allowed('tw'):
        out['errors'].append('linking a task needs write access to tasks')
        return out
    for ref in new:
        if not _TW_REF_RE.fullmatch(ref.lower()):
            out['errors'].append(f'tw: {ref} is not a task ID or uuid')
            continue
        r = run_nb('tw', 'link', sel, ref.lower())
        if r['returncode'] != 0:
            out['errors'].append(strip_ansi(r['stderr'] or r['stdout']).strip() or f'nb tw link {ref} failed')
        else:
            out['linked'].append(ref)
    return out


@app.route('/api/tw/link', methods=['POST'])
def api_tw_link():
    """The note menu's "Link to a task…": `nb tw link <note> <task>`. Write access to the note."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user') or not _cb_write_allowed('tw'):
        return jsonify({'error': 'Write access denied'}), 403
    data = request.get_json(silent=True) or {}
    ref = data.get('task')
    ref = ref.strip().lower() if isinstance(ref, str) else ''
    if not _TW_REF_RE.fullmatch(ref):
        return jsonify({'error': 'a task ID or uuid'}), 400
    sel = data.get('selector')
    if not isinstance(sel, str) or not sel or '..' in sel.split(':', 1)[-1].split('/'):
        return jsonify({'error': 'selector required'}), 400
    path = _resolve_to_nb_path(sel)
    if path is None or not path.is_file():
        return jsonify({'error': 'no such note'}), 404
    nb = path.relative_to(NB_DIR).parts[0]
    if not _notebook_in_scope(user, nb) or not _can_write(user, sel):
        return jsonify({'error': 'forbidden'}), 403
    blocked = _locked(path)
    if blocked:
        return blocked
    r = run_nb('tw', 'link', _path_selector(path) or sel, ref)
    if r['returncode'] != 0:
        return jsonify({'error': strip_ansi(r['stderr'] or r['stdout']).strip() or 'nb tw link failed'}), 502
    return jsonify({'success': True})


@app.route('/api/tw/note-add', methods=['POST'])
def api_tw_note_add():
    """Add a task and make its note in one step: `nb tw add` (hooks on). Gated like /api/tw/note."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user') or not _cb_write_allowed('tw'):
        return jsonify({'error': 'Write access denied'}), 403
    data = request.get_json(silent=True) or {}
    desc, attrs, tags, err = _tw_form_fields(data, editing=False)
    if err:
        return err
    given = data.get('notebook') or ''
    notebook = _safe_notebook(given) if isinstance(given, str) else None
    if given and (not notebook or notebook.startswith('-')):
        return jsonify({'error': 'bad notebook'}), 400
    target = notebook or _TASKNOTES_NB
    if not (NB_DIR / target).is_dir():
        return jsonify({'error': f'no notebook {target}'}), 404
    if not _notebook_in_scope(user, target) or not _can_write(user, None, target):
        return jsonify({'error': 'forbidden'}), 403
    blocked = _locked(NB_DIR / target, note=False)
    if blocked:
        return blocked
    r = run_nb('tw', 'add', desc, *attrs, *[f'+{t}' for t in tags], '--porcelain',
               *(['--notebook', notebook] if notebook else []))
    if r['returncode'] != 0:
        return jsonify({'error': strip_ansi(r['stderr'] or r['stdout']).strip() or 'nb tw add failed'}), 502
    out = dict(line.partition(': ')[::2] for line in strip_ansi(r['stdout']).splitlines() if ': ' in line)
    if not out.get('selector'):
        return jsonify({'error': 'nb tw add printed no selector'}), 502
    return jsonify({'selector': out['selector'].strip(), 'created': out.get('created', '').strip() == 'yes'})


@app.route('/api/tw/note-edit', methods=['POST'])
def api_tw_note_edit():
    """Change one of a task note's own tasks (description, project, due, priority, tags), hooks
    on, then copy it into the note (`nb tw status`). Keyed by the note (invariant 83)."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user') or not _cb_write_allowed('tw'):
        return jsonify({'error': 'Write access denied'}), 403
    data = request.get_json(silent=True) or {}
    path, uuids, err = _task_note(data.get('selector'), write=True)
    if err:
        return err
    uuid = data.get('uuid')
    if not isinstance(uuid, str) or uuid.lower() not in uuids:
        return jsonify({'error': "not one of this note's tasks"}), 400
    uuid = uuid.lower()
    desc, attrs, tags, err = _tw_form_fields(data, editing=True)
    if err:
        return err
    code, out, errtext = _tw_run([f'uuid:{uuid}', 'export'], hooks=False)
    if code == 127:
        return jsonify({'error': TW_MISSING_TASK, 'missing': 'task'}), 503
    try:
        have = set((json.loads(out or '[]') or [{}])[0].get('tags') or [])
    except (json.JSONDecodeError, AttributeError):
        return jsonify({'error': errtext or 'task export failed'}), 502
    changes = attrs + [f'+{t}' for t in tags if t not in have] + [f'-{t}' for t in sorted(have - set(tags))]
    code, _, errtext = _tw_run([f'uuid:{uuid}', 'modify', *changes, '--', desc], hooks=True)
    if code != 0:
        return jsonify({'error': errtext or 'task modify failed'}), 502
    run_nb('tw', 'status', uuid)
    return jsonify({'saved': True, 'uuid': uuid})


# ── tw-nb-interop M6 (d): the task header's data and actions, keyed by the note ────────────

def _tw_run(args, hooks):
    """Run `task <args>` → (returncode, stdout, stderr). Reads run with hooks off; writes with
    hooks on, as tw-web's do (timelog on start/stop, recurrence on done, gittw). stdin is
    empty so a hook that prompts gets EOF instead of hanging the request. No context: a note
    names its task by uuid, and done/start/stop/delete would say "No matches" for a task
    outside the active one (export, info and modify ignore it anyway)."""
    rc = ['rc.confirmation=no', 'rc.abbreviation.minimum=2'] if hooks else list(_TW_RC)
    rc.append('rc.context=none')
    try:
        r = subprocess.run(['task'] + rc + list(args), capture_output=True, text=True, input='',
                           env={**os.environ, 'NO_COLOR': '1', 'TERM': 'dumb'}, timeout=30)
    except FileNotFoundError:
        return 127, '', 'taskwarrior not found'
    except subprocess.TimeoutExpired:
        return 124, '', 'task timed out'
    # task announces its rc file and every rc. word on stderr: not part of what went wrong
    err = [l for l in strip_ansi(r.stderr).splitlines()
           if not re.match(r'(TASKRC|TASKDATA|Configuration) override', l)]
    return r.returncode, r.stdout, '\n'.join(err).strip()


def _task_note(selector, write):
    """(path, uuids, None) for a readable (write=True: writable, unlocked) type: task note,
    else (None, None, error response). The uuids come from the note's own `tw:` (a uuid or a
    list), each checked to be exactly a uuid."""
    user = session.get('user', {})
    if not isinstance(selector, str) or not selector or '..' in selector.split(':', 1)[-1].split('/'):
        return None, None, (jsonify({'error': 'selector required'}), 400)
    path = _resolve_to_nb_path(selector)
    if path is None or not path.is_file():
        return None, None, (jsonify({'error': 'no such note'}), 404)
    nb = path.relative_to(NB_DIR).parts[0]
    allowed = (_can_write(user, selector) if write else _can_access_abs_path(user, path)) \
        and _notebook_in_scope(user, nb)
    if not allowed:
        return None, None, (jsonify({'error': 'forbidden'}), 403)
    meta, _ = parse_frontmatter(path.read_text(errors='replace'))
    if str(meta.get('type', '')).strip().lower() != 'task':
        return None, None, (jsonify({'error': 'not a task note'}), 400)
    if write:
        blocked = _locked(path)
        if blocked:
            return None, None, blocked
    tw = meta.get('tw')
    tw = tw if isinstance(tw, list) else [tw]
    uuids = [u.lower() for u in tw if isinstance(u, str) and _UUID_RE.fullmatch(u.lower())]
    return path, uuids, None


@app.route('/api/tw/note-tasks')
def api_tw_note_tasks():
    """The tasks a task note names (`tw:`), exported, for its header."""
    _, uuids, err = _task_note(request.args.get('selector', ''), write=False)
    if err:
        return err
    if not uuids:
        return jsonify({'tasks': [], 'uuids': []})
    filt = []
    for u in uuids:
        filt += (['or'] if filt else []) + [f'uuid:{u}']
    code, out, errtext = _tw_run(filt + ['export'], hooks=False)
    if code == 127:   # no task here: not "no such task" (every note looked orphaned, M7 a)
        return jsonify({'error': TW_MISSING_TASK, 'missing': 'task'}), 503
    if code not in (0, 1):   # nor is an error: "gone" offers to delete the note (1: no matches)
        return jsonify({'error': errtext or 'task export failed'}), 502
    try:
        tasks = json.loads(out or '[]')
    except json.JSONDecodeError:
        return jsonify({'error': errtext or 'task export failed'}), 502
    return jsonify({'tasks': tasks, 'uuids': uuids})


def _path_selector(path):
    """`notebook:rel/path` for a file under NB_DIR, or None."""
    try:
        rel = Path(path).relative_to(NB_DIR)
    except ValueError:
        return None
    return f'{rel.parts[0]}:' + '/'.join(rel.parts[1:]) if len(rel.parts) > 1 else None


def _relink_task_note(old_path, new_path):
    """After a move or rename, point a type: task note's task(s) at its new path and drop the
    old annotation (`nb tw link <new> <uuid> --from <old>`). Returns how many relinked; never
    raises (the move itself already succeeded)."""
    try:
        meta, _ = parse_frontmatter(Path(new_path).read_text(errors='replace'))
    except OSError:
        return 0
    if str(meta.get('type', '')).strip().lower() != 'task':
        return 0
    old_sel, new_sel = _path_selector(old_path), _path_selector(new_path)
    if not old_sel or not new_sel:
        return 0
    tw = meta.get('tw')
    tw = tw if isinstance(tw, list) else [tw]
    n = 0
    for u in tw:
        if isinstance(u, str) and _UUID_RE.fullmatch(u.lower()):
            n += run_nb('tw', 'link', new_sel, u.lower(), '--from', old_sel)['returncode'] == 0
    return n


# delete and unlink: asked by nb-web's Delete on a task note (djp 2026-11-04), whose task was
# otherwise left linked to nothing. unlink is the plugin's (`nb tw unlink`: the link goes, a
# note kept becomes a plain one), not a task command.
# undelete: from the header of an orphan (its task deleted elsewhere), only for a deleted task.
_NOTE_TASK_ACTIONS = ('done', 'start', 'stop', 'delete', 'unlink', 'undelete')


@app.route('/api/tw/note-info')
def api_tw_note_info():
    """`task info` for one of a task note's own tasks (the header's ID, djp 2026-11-04). Read
    access to the note is enough; hooks off; keyed by the note (invariant 83)."""
    _, uuids, err = _task_note(request.args.get('selector', ''), write=False)
    if err:
        return err
    uuid = request.args.get('uuid', '')
    if uuid.lower() not in (uuids or []):
        return jsonify({'error': "not one of this note's tasks"}), 400
    code, out, errtext = _tw_run([f'uuid:{uuid.lower()}', 'info'], hooks=False)
    if code == 127:
        return jsonify({'error': TW_MISSING_TASK, 'missing': 'task'}), 503
    if code != 0:
        return jsonify({'error': errtext or 'task info failed'}), 502
    return jsonify({'text': out})


@app.route('/api/tw/note-action', methods=['POST'])
def api_tw_note_action():
    """done / start / stop / delete on one of a task note's own tasks, then mirror its status
    into the note with `nb tw status`; or unlink it (`nb tw unlink`). Gates: user floor, tw
    write level, note write access, lock."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user') or not _cb_write_allowed('tw'):
        return jsonify({'error': 'Write access denied'}), 403
    data = request.get_json(silent=True) or {}
    action = data.get('action')
    if action not in _NOTE_TASK_ACTIONS:
        return jsonify({'error': 'action must be done, start or stop'}), 400
    path, uuids, err = _task_note(data.get('selector'), write=True)
    if err:
        return err
    uuid = data.get('uuid')
    if not isinstance(uuid, str) or uuid.lower() not in uuids:
        return jsonify({'error': "not one of this note's tasks"}), 400
    uuid = uuid.lower()
    if action == 'unlink':
        r = run_nb('tw', 'unlink', uuid, '--note', _path_selector(path) or data.get('selector'))
        if r['returncode'] != 0:
            return jsonify({'error': strip_ansi(r['stderr']).strip() or 'nb tw unlink failed'}), 502
        return jsonify({'success': True})
    if action == 'undelete':
        code, out, errtext = _tw_run([f'uuid:{uuid}', 'export'], hooks=False)
        try:
            st = (json.loads(out or '[]') or [{}])[0].get('status')
        except (json.JSONDecodeError, AttributeError):
            st = None
        if st != 'deleted':
            return jsonify({'error': f'the task is {st or "not here"}, not deleted'}), 409
        args = [f'uuid:{uuid}', 'modify', 'status:pending']
    else:
        args = [f'uuid:{uuid}', action]
    code, _, errtext = _tw_run(args, hooks=True)
    if code != 0:
        return jsonify({'error': errtext or f'task {action} failed'}), 502
    r = run_nb('tw', 'status', uuid)
    return jsonify({'success': True, 'mirrored': r['returncode'] == 0})

_HLEDGER_READ_CMDS = {
    'balance','bal','b',
    'register','reg','r',
    'incomestatement','is',
    'balancesheet','bs',
    'balancesheetequity','bse',
    'cashflow','cf',
    'aregister','areg',
    'accounts','acc','a',
    'prices','commodities','stats','tags','files',
    'check','payees','notes','activity',
    'roi',
}

# Commands that produce plain text only — never append --output-format json.
_HLEDGER_TEXT_CMDS = {'check', 'stats', 'tags', 'commodities', 'files',
                      'accounts', 'acc', 'a', 'prices', 'payees', 'notes',
                      'activity'}

# hledger writes its report to a file with -o/--output-file, so a read-only report block could
# create or overwrite any file the server can write. Refuse those options on every user-supplied
# query (2026-10-13; sibling of the tw command-injection fix). --output-format (-O) only names a
# format and is safe; -f/--file is confined to $HOME by _hledger_resolve_file.
def _hledger_reject_output(args):
    """Raise ValueError if args carry an output-file option."""
    for a in args:
        if a in ('-o', '--output-file') or a.startswith('--output-file=') or (a.startswith('-o') and len(a) > 2):
            raise ValueError('output-file option not allowed')


# Cache: (args_tuple, journal_mtime) → (stdout, stderr, returncode)
# Keyed on full arg list so different queries never collide.
# Invalidated automatically when journal mtime changes (e.g. after adding a transaction).
_hledger_cache: dict = {}

def _hledger_cached_run(cmd_args, journal_path=None):
    """Run hledger subprocess with mtime-keyed cache. Returns (stdout, stderr, returncode)."""
    mtime = 0.0
    if journal_path:
        try:
            mtime = journal_path.stat().st_mtime
        except OSError:
            pass

    key = (tuple(cmd_args), mtime)
    if key in _hledger_cache:
        return _hledger_cache[key]

    # Evict if cache grows large (shouldn't happen in practice — queries are finite)
    if len(_hledger_cache) > 500:
        _hledger_cache.clear()

    r = subprocess.run(
        ['hledger'] + list(cmd_args),
        capture_output=True, text=True,
        env={**os.environ, 'NO_COLOR': '1', 'TERM': 'dumb'},
        timeout=15,
    )
    _hledger_cache[key] = (r.stdout, r.stderr.strip(), r.returncode)
    return _hledger_cache[key]


def _hledger_resolve_file(path_str):
    """Resolve and validate a ledger file path; returns Path or raises ValueError."""
    resolved = Path(os.path.expanduser(path_str)).resolve()
    if not resolved.is_relative_to(Path.home()):
        raise ValueError('File path must be within home directory')
    return resolved


def _iq_strip(text):
    """Strip hledger output to inline-friendly plain text.
    Removes separator lines (----, ====), blank lines; joins with ' · '."""
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or re.match(r'^[-=]+$', s):
            continue
        lines.append(s)
    return ' · '.join(lines) if lines else ''


@app.route('/api/inline-query')
def api_inline_query():
    """Resolve a {{provider: query}} inline query; returns {result} or {error}."""
    provider = request.args.get('provider', '').strip().lower()
    query    = request.args.get('query',    '').strip()
    notebook = request.args.get('notebook', '').strip()
    selector = request.args.get('selector', '').strip()

    # date/day/mtime/weather all have sensible behavior with an empty query
    # (default format, default location) — everything else needs a real command.
    _QUERY_OPTIONAL = {'date', 'day', 'mtime', 'weather'}
    if not provider:
        return jsonify({'error': 'provider required'}), 400
    if not query and provider not in _QUERY_OPTIONAL:
        return jsonify({'error': 'provider and query required'}), 400

    try:
        if provider == 'hledger':
            try:
                _hledger_reject_output(shlex.split(query))
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            # Note-level journal: FM key overrides notebook config when selector provided
            journal = None
            if selector:
                try:
                    _np = _resolve_to_nb_path(selector)
                    if _np and _np.exists():
                        _m, _ = parse_frontmatter(_np.read_text(errors='replace'))
                        _jkey = _m.get('journal', '').strip()
                        if _jkey:
                            journal = Path(os.path.expanduser(_jkey))
                except Exception:
                    pass
            if not journal or not journal.exists():
                config  = _hledger_config_for_notebook(notebook)
                journal = _hledger_journal_path(config)
            if not journal or not journal.exists():
                return jsonify({'error': 'journal not found'}), 404
            args = shlex.split(query)
            if not args or args[0] not in (_HLEDGER_READ_CMDS | _HLEDGER_TEXT_CMDS):
                return jsonify({'error': f'hledger command not allowed: {args[0] if args else ""}'}), 400
            stdout, stderr, returncode = _hledger_cached_run(
                ['-f', str(journal)] + args, journal_path=journal
            )
            if returncode != 0:
                return jsonify({'error': stderr or 'hledger error'}), 500
            resp = {'result': _iq_strip(stdout)}
            regen = config.get('regen_script', '').strip()
            if regen and notebook:
                resp['regen'] = {'notebook': notebook, 'script': regen}
            return jsonify(resp)

        elif provider == 'tw':
            safe_cmds = {'count', 'ids', 'uuids'}
            args = shlex.split(query)
            if not args:
                return jsonify({'error': 'empty tw query'}), 400
            # `count <filter>` or a bare filter (counted); the command always goes last
            cmd, words = (args[0], args[1:]) if args[0] in safe_cmds else ('count', args)
            try:
                words = _tw_filter_args(words)
            except ValueError as e:
                return jsonify({'error': f'Only a filter is allowed ({e})'}), 400
            r = subprocess.run(
                ['task'] + _TW_RC + words + [cmd],
                capture_output=True, text=True, timeout=5,
                env={**os.environ, 'NO_COLOR': '1'},
            )
            return jsonify({'result': r.stdout.strip()})

        elif provider == 'nb':
            safe_cmds = {'count', 'list', 'notebooks', 'show'}
            args = shlex.split(query)
            if not args or args[0] not in safe_cmds:
                return jsonify({'error': f'nb command not allowed: {args[0] if args else ""}'}), 400
            r = run_nb(*args)
            if not nb_ok(r):
                return jsonify({'error': r['stderr'].strip() or 'nb error'}), 500
            return jsonify({'result': r['stdout'].strip()})

        elif provider == 'fm':
            args = query.strip().split(None, 1)
            if args and args[0] == 'count':
                nb_list, folder_list, iq_filters, iq_sort, iq_limit = _parse_fm_scope(
                    args[1] if len(args) > 1 else '', selector)
                iq_user = session.get('user', {})
                results, err = _run_front_query(iq_user, nb_list, folder_list, iq_filters, limit=500)
                if err:
                    message, status = err
                    return jsonify({'error': message}), status
                results = _fm_sort_limit(results, iq_sort, iq_limit)
                return jsonify({'result': str(len(results))})
            elif len(args) == 1 and args[0]:
                # Single-token query: read that field from the CURRENT note's own frontmatter.
                field = args[0]
                if not selector:
                    return jsonify({'error': 'fm field mode requires a note selector'}), 400
                _np = _resolve_to_nb_path(selector)
                if not _np or not _np.exists():
                    return jsonify({'error': 'note not found'}), 404
                # read nothing the account can't open (no check at all before 2026-10-13)
                if not _can_access_abs_path(session.get('user', {}), Path(_np)):
                    return jsonify({'error': 'forbidden'}), 403
                meta, _ = parse_frontmatter(_np.read_text(errors='replace'))
                if field not in meta:
                    return jsonify({'error': f'field not found: {field}'}), 404
                val = meta[field]
                result = ', '.join(str(v) for v in val) if isinstance(val, list) else str(val or '')
                return jsonify({'result': result})
            else:
                return jsonify({'error': (
                    "fm inline query supports 'count ...' or a single field name — e.g. "
                    '"count Takeout:storylines/film-school/ type:story" or "tags"'
                )}), 400

        elif provider == 'date':
            fmt = query.strip() or '%Y-%m-%d'
            from datetime import datetime
            return jsonify({'result': datetime.now().strftime(fmt)})

        elif provider == 'day':
            fmt = query.strip() or '%A, %B %-d, %Y'   # same default as the template placeholder
            from datetime import datetime
            return jsonify({'result': datetime.now().strftime(fmt)})

        elif provider == 'mtime':
            if not selector:
                return jsonify({'error': 'mtime requires a note selector'}), 400
            _np = _resolve_to_nb_path(selector)
            if not _np or not _np.exists():
                return jsonify({'error': 'note not found'}), 404
            fmt = query.strip() or '%Y-%m-%d %H:%M'
            from datetime import datetime
            return jsonify({'result': datetime.fromtimestamp(_np.stat().st_mtime).strftime(fmt)})

        elif provider == 'weather':
            place = query.strip()
            if place and notebook:
                resolved = _resolve_location_address(notebook, place)
                if resolved:
                    place = resolved
            if not place and notebook:
                place = (_notebook_config(notebook).get('weather_location') or '').strip()
            return jsonify({'result': _fetch_weather(place)})

        else:
            return jsonify({'error': f'unknown provider: {provider}'}), 400

    except subprocess.TimeoutExpired:
        return jsonify({'error': f'{provider} timed out'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/hledger-query')
def api_hledger_query():
    """Run a read-only hledger report and return JSON or plain text."""
    q        = request.args.get('q', '').strip()
    notebook = request.args.get('notebook', '').strip()
    args = shlex.split(q) if q else ['balance']
    try:
        _hledger_reject_output(args)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    # Positional file path: first token starting with ~ or / is the ledger file.
    file_path = None
    if args and (args[0].startswith('~') or args[0].startswith('/')):
        try:
            file_path = _hledger_resolve_file(args[0])
        except ValueError as e:
            return jsonify({'error': str(e)}), 403
        args = args[1:] or ['balance']

    # Notebook-scoped default: use .nb-hledger.json journal when no explicit file.
    if not file_path and notebook:
        cfg = _hledger_config_for_notebook(notebook)
        file_path = _hledger_journal_path(cfg) or file_path

    cmd = args[0].lower()
    if cmd not in _HLEDGER_READ_CMDS:
        return jsonify({'error': f'Command not allowed: {args[0]}'}), 400

    # Expand ~ in -f / --file args so codeblocks can reference home-dir paths.
    expanded = [args[0]]
    i = 1
    while i < len(args):
        a = args[i]
        if a in ('-f', '--file') and i + 1 < len(args):
            try:
                resolved = _hledger_resolve_file(args[i + 1])
            except ValueError as e:
                return jsonify({'error': str(e)}), 403
            expanded.append(a)
            expanded.append(str(resolved))
            i += 2
        elif a.startswith('--file='):
            try:
                resolved = _hledger_resolve_file(a[7:])
            except ValueError as e:
                return jsonify({'error': str(e)}), 403
            expanded.append(f'--file={resolved}')
            i += 1
        else:
            expanded.append(a)
            i += 1

    # Inject positional file path as -f (before other args, after command).
    if file_path:
        expanded = [expanded[0], '-f', str(file_path)] + expanded[1:]

    use_json_fmt = cmd not in _HLEDGER_TEXT_CMDS and request.args.get('format') != 'text'
    final_args = expanded + (['--output-format', 'json'] if use_json_fmt else [])
    # Derive journal path for cache invalidation from -f flag or positional file_path
    cache_journal = file_path
    if not cache_journal:
        for i, a in enumerate(expanded):
            if a in ('-f', '--file') and i + 1 < len(expanded):
                cache_journal = Path(expanded[i + 1])
                break
    try:
        stdout, stderr, returncode = _hledger_cached_run(final_args, cache_journal)
        if returncode != 0:
            return jsonify({'error': stderr or 'hledger error'}), 500
        _hl_cmd      = _settings.get('hledger_web_cmd', '').strip()
        _hl_terminal = _settings.get('hledger_terminal', False)
        if _hl_cmd and _hl_terminal:
            extra = {'terminalMode': True, 'launchCmd': _hl_cmd}
        elif _hl_cmd:
            _hl_h, _hl_p = _hledger_web_parse_host_port(_hl_cmd)
            web_url = os.environ.get('HLEDGER_WEB_URL', '').rstrip('/') or f'http://{_hl_h}:{_hl_p}'
            extra = {'webUrl': web_url}
        else:
            extra = {}
        if file_path:
            extra['file'] = str(file_path)
        # Always report which journal was used + nb selector if inside NB_DIR
        _jpath = file_path or Path('~/.hledger.journal').expanduser()
        extra['journal'] = str(_jpath)
        try:
            _jrel  = Path(_jpath).resolve().relative_to(NB_DIR)
            extra['journalSelector'] = _jrel.parts[0] + ':' + '/'.join(_jrel.parts[1:])
        except ValueError:
            extra['journalSelector'] = None
        try:
            data = json.loads(stdout or 'null')
            return jsonify({'cmd': cmd, 'data': data, **extra})
        except json.JSONDecodeError:
            return jsonify({'cmd': cmd, 'text': stdout.strip(), **extra})
    except FileNotFoundError:
        return jsonify({'error': 'hledger not found — is it installed?'}), 500
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'hledger timed out'}), 500


def _parse_web_host_port(cmd_str, default_port=5000):
    """Return (host, port) from a web-server launch command string."""
    try:
        tokens = shlex.split(cmd_str)
    except ValueError:
        tokens = cmd_str.split()
    host, port = 'localhost', default_port
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == '--port' and i + 1 < len(tokens):
            try: port = int(tokens[i + 1]); i += 1
            except ValueError: pass
        elif t.startswith('--port='):
            try: port = int(t.split('=', 1)[1])
            except ValueError: pass
        elif t == '--host' and i + 1 < len(tokens):
            host = tokens[i + 1]; i += 1
        elif t.startswith('--host='):
            host = t.split('=', 1)[1]
        i += 1
    return host, port

def _hledger_web_parse_host_port(cmd_str):
    return _parse_web_host_port(cmd_str, default_port=5000)


def _run_regen_script(notebook, script, args=None):
    """Shared core: run a .tools/*.py script in a notebook to regenerate
    whatever derived artifact it produces. Returns (message, error) -- exactly
    one is None. Caller owns auth/permission checks and any of its own
    cache invalidation; this function only validates the script path and
    runs it.

    `notebook` must already be `_safe_notebook`-validated by the caller --
    this function trusts it (both current callers validate before calling).
    `args`, if given, are passed through as plain positional CLI args (e.g.
    gen-org.py's own required `<name>`) -- subprocess.run's list form, never
    a shell string, so nothing here needs escaping."""
    # Script must live inside .tools/ and be a .py file — no path traversal.
    script_path = Path(script)
    if script_path.parent.name != '.tools' or script_path.suffix != '.py':
        return None, 'script must be a .tools/*.py file'

    nb_path     = NB_DIR / notebook
    full_script = nb_path / script_path
    if not full_script.exists():
        return None, f'{script} not found in {notebook}'

    try:
        r = subprocess.run(
            ['python3', str(full_script), *(args or [])],
            capture_output=True, text=True, timeout=30, cwd=str(nb_path),
        )
        if r.returncode != 0:
            return None, r.stderr.strip() or 'script error'
        return (r.stdout.strip().splitlines()[-1] if r.stdout.strip() else 'done'), None
    except subprocess.TimeoutExpired:
        return None, 'script timed out'


_ORG_SOURCE_RE = re.compile(r'^\.([\w-]+)-org\.md$')


def _maybe_auto_regen_org_source(note_path, nb_root):
    """Saving a `.{name}-org.md` file (the org-source dotfile `cine org` and
    any sibling plugin reads, per its own `org <name>` codeblock arg)
    re-runs `.tools/gen-org.py <name>` immediately, so the cache never sits
    stale between an edit and the next render. Keyed off the filename
    pattern itself, not an opt-in FM flag -- the naming convention is
    already the real signal here, nothing to remember to turn on. Returns
    the regenerated cache's relative path if one was produced (so the
    caller can fold it into the same git commit as the source edit), or
    None if this wasn't an org-source save or the regen script is missing/
    failed. Best-effort either way: a failed/missing regen just means the
    next render falls back to live per-node resolution, same as today."""
    if note_path.parent != nb_root:
        return None
    m = _ORG_SOURCE_RE.match(note_path.name)
    if not m:
        return None
    name = m.group(1)
    if not (nb_root / '.tools' / 'gen-org.py').is_file():
        return None
    _message, _error = _run_regen_script(nb_root.name, '.tools/gen-org.py', args=[name])
    cache_rel = f'.{name}-org-cache.json'
    return cache_rel if (nb_root / cache_rel).exists() else None


def _regen_error_status(error):
    """Map _run_regen_script's error strings to the same status codes this
    endpoint pair has always returned (400 bad script path, 404 script
    missing, 500 the script itself failed/timed out)."""
    if 'must be' in error:
        return 400
    if 'not found' in error:
        return 404
    return 500


@app.route('/api/regen', methods=['POST'])
def api_regen():
    """Generic sibling of /api/hledger/regen -- any plugin can point a manual
    regen button or an auto-on-save hook at this, not just hledger. Gate is
    real write access to the target notebook (its own configured `access:`,
    floor 'user' regardless -- running a script is more sensitive than plain
    content edits, same floor precedent as other routine content-generating
    endpoints), not a specific plugin's own codeblock_access gate.

    First consumer: nbweb-cine's `.{name}-org.md` cache (manual regen button
    + auto-regen on save of a matching filename)."""
    data     = request.get_json() or {}
    notebook = _safe_notebook(data.get('notebook', '').strip())
    script   = data.get('script', '').strip()
    args_raw = data.get('args') or []
    if not notebook or not script:
        return jsonify({'error': 'notebook and script required'}), 400
    if not isinstance(args_raw, list) or not all(isinstance(a, str) for a in args_raw):
        return jsonify({'error': 'args must be a list of strings'}), 400

    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'user') or not _can_access(user, {}, _notebook_config(notebook)):
        return jsonify({'error': 'not permitted'}), 403

    message, error = _run_regen_script(notebook, script, args=args_raw)
    if error:
        status = _regen_error_status(error)
        return jsonify({'error': error}), status
    return jsonify({'message': message})


@app.route('/api/hledger/regen', methods=['POST'])
def api_hledger_regen():
    """hledger's own regen button -- thin wrapper over the shared
    _run_regen_script, plus hledger's own report-cache invalidation (cached
    separately from the regen script's own file output, so a generic caller
    wouldn't know to clear it)."""
    if not _cb_write_allowed('hledger'):
        return jsonify({'error': 'hledger write not permitted'}), 403
    data     = request.get_json() or {}
    notebook = _safe_notebook(data.get('notebook', '').strip())
    script   = data.get('script', '').strip()
    if not notebook or not script:
        return jsonify({'error': 'notebook and script required'}), 400

    _hledger_cache.clear()   # clear before run so stale entries can't be served
    message, error = _run_regen_script(notebook, script)
    _hledger_cache.clear()   # clear again after run to drop any entries added during script
    if error:
        status = _regen_error_status(error)
        return jsonify({'error': error}), status
    return jsonify({'message': message})


# ── .lib barblock extras ──────────────────────────────────────────────────────
# Naming convention: help-block-{lang}-{access}.md  and  open-block-{lang}-{access}.sh
# {access} is the minimum access level required to see the button.
# Files are gated identically to other .lib files — non-qualifying users get no entry.

@app.route('/api/lib/block-extras')
def api_lib_block_extras():
    user       = session.get('user', {})
    user_level = user.get('level', 'guest')
    lib_dir    = NB_DIR / '.lib'
    # help-block-*.md was dropped 2026-10-08: block help is topic notes (help_for: block:<lang>)
    result     = {'open': {}}

    if not lib_dir.is_dir():
        return jsonify(result)

    # Parse open-block-{lang}-{access}.sh
    for p in sorted(lib_dir.glob('open-block-*.sh')):
        parts = p.stem.split('-')
        if len(parts) < 3:
            continue
        lang   = parts[2]
        access = parts[3] if len(parts) > 3 else 'guest'
        if access not in LEVELS:
            continue
        if _level_gte(user_level, access):
            result['open'][lang] = f'.lib:{p.name}'

    return jsonify(result)


@app.route('/api/lib/csv-template')
def api_lib_csv_template():
    name = request.args.get('name', '')
    if not re.match(r'^[\w-]+$', name):
        return jsonify({'error': 'invalid name'}), 400
    path = NB_DIR / '.lib' / f'{name}.csv'
    if not path.is_file():
        return jsonify({'error': f'template not found: {name}.csv'}), 404
    return jsonify({'content': path.read_text(errors='replace'), 'path': str(path)})

@app.route('/api/csv/source')
def api_csv_source():
    """Walk up the folder tree from notebook:folder looking for a note with type: <token>.
    Returns {found, selector} or {found: false}.
    Used by specialty note renderers to locate root-level catalog files (materials, tools, transport).
    """
    notebook = request.args.get('notebook', '').strip()
    folder   = request.args.get('folder', '').strip()
    token    = request.args.get('token', '').strip()
    if not _safe_notebook(notebook) or not re.match(r'^[\w-]+$', token):
        return jsonify({'error': 'invalid params'}), 400
    nb_path = nb_dir_for(notebook)
    parts = [p for p in folder.replace('\\', '/').split('/') if p and not p.startswith('.')]
    while True:
        current = nb_path.joinpath(*parts) if parts else nb_path
        if current.is_dir():
            for md in sorted(current.glob('*.md')):
                if md.name.startswith('.'):
                    continue
                try:
                    meta, _ = parse_frontmatter(md.read_text(errors='replace'))
                    if meta.get('type') == token:
                        rel = md.relative_to(nb_path).as_posix()
                        return jsonify({'found': True, 'selector': f'{notebook}:{rel}'})
                except Exception:
                    continue
        if not parts:
            break
        parts.pop()
    return jsonify({'found': False})

@app.route('/api/lib/block-open', methods=['POST'])
def api_lib_block_open():
    user       = session.get('user', {})
    user_level = user.get('level', 'guest')
    data       = request.get_json(silent=True) or {}
    lang       = data.get('lang', '').strip()
    notebook   = data.get('notebook', '').strip()
    journal    = data.get('journal', '').strip()
    if not lang or not re.match(r'^[a-z0-9_]+$', lang):
        return jsonify({'error': 'invalid lang'}), 400

    lib_dir = NB_DIR / '.lib'
    script  = None
    access  = 'guest'
    for p in sorted(lib_dir.glob(f'open-block-{lang}-*.sh')):
        parts = p.stem.split('-')
        lvl = parts[3] if len(parts) > 3 else 'guest'
        if lvl in LEVELS and _level_gte(user_level, lvl):
            script = p
            access = lvl
            break

    if not script or not script.exists():
        return jsonify({'error': 'not found'}), 404

    try:
        r = subprocess.run(
            [str(script)],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, 'NB_DIR': str(NB_DIR),
                 'NB_NOTEBOOK': notebook, 'NB_JOURNAL': journal,
                 # where the browser reaches tw-web, for open-block-tw-*.sh (M7)
                 'NB_TW_WEB_URL': _load_settings().get('tw_web_url') or ''},
        )
        stdout = r.stdout.strip()
        return jsonify({'output': stdout,
                        'error': r.stderr.strip() if r.returncode else ''})
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'script timed out'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/hledger/launch', methods=['POST'])
def api_hledger_launch():
    """Start hledger-web if not running, return its URL."""
    cmd_str = _settings.get('hledger_web_cmd', '').strip()
    if not cmd_str:
        return jsonify({'error': 'hledger_web_cmd not configured'}), 400

    host, port = _hledger_web_parse_host_port(cmd_str)
    url = f'http://{host}:{port}'

    def _is_up():
        with socket.socket() as s:
            s.settimeout(0.3)
            return s.connect_ex((host, port)) == 0

    if not _is_up():
        try:
            tokens = shlex.split(cmd_str)
        except ValueError:
            tokens = cmd_str.split()
        subprocess.Popen(tokens, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 6
        while time.time() < deadline:
            time.sleep(0.25)
            if _is_up():
                break

    return jsonify({'url': url})


@app.route('/api/tw/launch', methods=['POST'])
def api_tw_launch():
    """Start tw-web if not running, return its URL. With tw_web_url set, that's the answer
    and nothing is started: the browser's address is known, and starting a desktop program
    can't work from the container (tw-nb-interop M7)."""
    url = _load_settings().get('tw_web_url') or ''
    if url:
        return jsonify({'url': url})
    cmd_str = _settings.get('tw_web_cmd', '').strip()
    if not cmd_str:
        return jsonify({'error': 'tw_web_cmd not configured'}), 400

    host, port = _parse_web_host_port(cmd_str, default_port=3000)
    url = f'http://{host}:{port}'

    def _is_up():
        with socket.socket() as s:
            s.settimeout(0.3)
            return s.connect_ex((host, port)) == 0

    if not _is_up():
        try:
            tokens = shlex.split(cmd_str)
        except ValueError:
            tokens = cmd_str.split()
        subprocess.Popen(tokens, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 6
        while time.time() < deadline:
            time.sleep(0.25)
            if _is_up():
                break

    return jsonify({'url': url})


def _tw_launch_info():
    """How a tw block's "task" title opens Taskwarrior: the terminal command when the user
    chose terminal mode, else tw-web at tw_web_url (the browser's address for it, maybe behind
    the bundle's /tw), else the host:port in tw_web_cmd. Read per request, like
    /api/tw/embed-url, so `bundle.sh settings apply` needs no restart (tw-nb-interop M7)."""
    st = _load_settings()
    tw_cmd = (st.get('tw_web_cmd') or '').strip()
    if tw_cmd and st.get('tw_terminal'):
        return {'twTerminalMode': True, 'twLaunchCmd': tw_cmd}
    if st.get('tw_web_url'):
        return {'twWebUrl': st['tw_web_url']}
    if tw_cmd:
        tw_h, tw_p = _parse_web_host_port(tw_cmd, 3000)
        return {'twWebUrl': f'http://{tw_h}:{tw_p}'}
    return {}


@app.route('/api/hledger-add', methods=['POST'])
def api_hledger_add():
    """Append a new transaction to the ledger file; validates and rolls back on error."""
    if not _cb_write_allowed('hledger'):
        return jsonify({'error': 'Write access denied'}), 403
    data      = request.get_json(silent=True) or {}
    date      = data.get('date', '').strip()
    desc      = data.get('description', '').strip()
    postings  = [p for p in data.get('postings', [])
                 if str(p.get('account', '')).strip()]

    if not date or not desc:
        return jsonify({'error': 'Date and description are required'}), 400
    if not postings:
        return jsonify({'error': 'At least one posting is required'}), 400

    # File resolution priority: codeblock path > LEDGER_FILE env > hledger default.
    file_param = data.get('file', '').strip()
    if file_param:
        try:
            ledger_path = _hledger_resolve_file(file_param)
        except ValueError as e:
            return jsonify({'error': str(e)}), 403
    else:
        ledger_env = os.environ.get('LEDGER_FILE', '')
        ledger_path = Path(os.path.expanduser(ledger_env)) if ledger_env \
                      else Path.home() / '.hledger.journal'
    if not ledger_path.exists():
        return jsonify({'error': f'Ledger file not found: {ledger_path}'}), 400

    comment = data.get('comment', '').strip()

    # Build journal entry text
    desc_line = f'{date} {desc}'
    if comment:
        desc_line += f'  ; {comment}'
    lines = [desc_line]
    for p in postings:
        account = str(p.get('account', '')).strip()
        amount  = str(p.get('amount',  '')).strip()
        lines.append(f'    {account}    {amount}' if amount else f'    {account}')
    entry = '\n'.join(lines) + '\n'

    original_size = ledger_path.stat().st_size
    try:
        with open(ledger_path, 'a') as f:
            f.write('\n' + entry)

        result = subprocess.run(
            ['hledger', '-f', str(ledger_path), 'check'],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            with open(ledger_path, 'r+') as f:
                f.truncate(original_size)
            return jsonify({'error': result.stderr.strip() or 'Validation failed'}), 400

        return jsonify({'ok': True})
    except Exception as e:
        try:
            with open(ledger_path, 'r+') as f:
                f.truncate(original_size)
        except Exception:
            pass
        return jsonify({'error': str(e)}), 500


def _hledger_notebook_path(notebook):
    """Return Path to notebook dir, or None if invalid."""
    if not notebook or '/' in notebook or notebook.startswith('.'):
        return None
    p = Path.home() / '.nb' / notebook
    return p if p.is_dir() else None


def _hledger_config_for_notebook(notebook):
    """Return hledger config for notebook.

    Checks in order:
      1. .nb-hledger.json  — legacy JSON file, takes precedence
      2. hledger: section in .<notebook>.md  — notebook manifest
    Relative journal paths in the manifest are resolved against notebook root.
    """
    nb_path = _hledger_notebook_path(notebook)
    if not nb_path:
        return None
    cfg_file = nb_path / '.nb-hledger.json'
    if cfg_file.exists():
        try:
            return json.loads(cfg_file.read_text())
        except Exception:
            pass
    # Fallback: hledger: section from notebook manifest
    nb_cfg = _notebook_config(notebook)
    hledger = nb_cfg.get('hledger')
    if hledger and isinstance(hledger, dict):
        hledger = dict(hledger)
        journal = hledger.get('journal', '')
        if journal and not os.path.isabs(journal) and not journal.startswith('~'):
            hledger['journal'] = str(nb_path / journal)
        return hledger
    return None


def _hledger_journal_path(config):
    """Resolve the journal path from a hledger config dict."""
    journal = (config or {}).get('journal', '')
    if not journal:
        env = os.environ.get('LEDGER_FILE', '')
        journal = env if env else str(Path.home() / '.hledger.journal')
    try:
        return _hledger_resolve_file(journal)
    except ValueError:
        return None


@app.route('/api/hledger/config')
def api_hledger_config():
    """Return .nb-hledger.json for a notebook, plus resolved journal path."""
    notebook = request.args.get('notebook', '').strip()
    config   = _hledger_config_for_notebook(notebook)
    if config is None:
        return jsonify({'error': 'No hledger config found for notebook'}), 404
    journal_path = _hledger_journal_path(config)
    return jsonify({
        'config':     config,
        'journal':    str(journal_path) if journal_path else None,
        'journal_ok': journal_path is not None and journal_path.exists(),
    })


@app.route('/api/hledger/resolve-include')
def api_hledger_resolve_include():
    """Resolve an hledger include path relative to the current journal note.

    Returns {selector, exists} where selector is an nb selector string if the
    target file lives inside NB_DIR, or null if it's outside (e.g. absolute
    path to a system file).
    """
    selector = request.args.get('selector', '').strip()
    inc_path = request.args.get('path', '').strip()
    if not selector or not inc_path:
        return jsonify({'selector': None, 'exists': False})

    base_path = _resolve_to_nb_path(selector)
    if not base_path:
        return jsonify({'selector': None, 'exists': False})

    try:
        resolved = (base_path.parent / Path(inc_path).expanduser()).resolve()
        resolved.relative_to(NB_DIR)   # guard — must stay inside NB_DIR
    except (ValueError, OSError):
        return jsonify({'selector': None, 'exists': resolved.exists() if 'resolved' in dir() else False})

    parts = resolved.relative_to(NB_DIR).parts   # e.g. ('accts', 'accounts.journal')
    nb_sel = parts[0] + ':' + '/'.join(parts[1:])
    return jsonify({'selector': nb_sel, 'exists': resolved.exists()})


@app.route('/api/hledger/path-selector')
def api_hledger_path_selector():
    """Convert an absolute filesystem path to an nb selector if it lives inside NB_DIR."""
    path = request.args.get('path', '').strip()
    if not path:
        return jsonify({'selector': None, 'exists': False})
    try:
        p = Path(path).expanduser().resolve()
        rel = p.relative_to(NB_DIR)
        sel = rel.parts[0] + ':' + '/'.join(rel.parts[1:])
        return jsonify({'selector': sel, 'exists': p.exists()})
    except (ValueError, OSError):
        return jsonify({'selector': None, 'exists': Path(path).expanduser().exists()})


@app.route('/api/fs/list')
def api_fs_list():
    """List a directory that is inside NB_DIR (including hidden dirs like .checks)."""
    path = request.args.get('path', '').strip()
    if not path:
        return jsonify({'error': 'no path'}), 400
    p = Path(path).expanduser().resolve()
    try:
        rel = p.relative_to(NB_DIR)
    except ValueError:
        return jsonify({'error': 'path outside NB_DIR'}), 403
    # Gate by destination — same logic as notebook/note access elsewhere
    parts = rel.parts
    user = session.get('user', {})
    if parts:
        top = parts[0]
        if top.startswith('.'):
            # Dotfolder: open set is world-readable; everything else is admin+
            if top not in _DOT_OPEN and not _level_gte(user.get('level', ''), 'admin'):
                return jsonify({'error': 'forbidden'}), 403
        elif _safe_notebook(top):
            # Regular notebook: check notebook config access:
            nb_meta = _notebook_config(top)
            required = str(nb_meta.get('access') or 'user')
            if not _level_gte(user.get('level', ''), required):
                return jsonify({'error': 'forbidden'}), 403
    if not p.is_dir():
        return jsonify({'error': 'not a directory'}), 404
    entries = sorted(
        [{'name': c.name, 'isDir': c.is_dir(), 'path': str(c)} for c in p.iterdir()],
        key=lambda e: (not e['isDir'], e['name'].lower()),
    )
    return jsonify({'entries': entries, 'path': str(p)})


@app.route('/api/hledger/accounts')
def api_hledger_accounts():
    """Return all account names from the notebook's journal (for autocomplete)."""
    notebook = request.args.get('notebook', '').strip()
    config   = _hledger_config_for_notebook(notebook)
    journal  = _hledger_journal_path(config)
    if not journal or not journal.exists():
        return jsonify({'accounts': []})
    try:
        result = subprocess.run(
            ['hledger', '-f', str(journal), 'accounts', '--flat'],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, 'NO_COLOR': '1'},
        )
        accounts = [l.strip() for l in result.stdout.splitlines() if l.strip()]
        return jsonify({'accounts': accounts})
    except Exception as e:
        return jsonify({'error': str(e), 'accounts': []}), 500


_HLEDGER_TYPE_MAP = {'asset': 'A', 'liability': 'L', 'equity': 'E', 'income': 'R', 'expense': 'X'}


@app.route('/api/hledger/coa-generate', methods=['POST'])
def api_hledger_coa_generate():
    """Write accounts.journal next to the main journal from a provided account list."""
    data     = request.get_json(silent=True) or {}
    notebook = data.get('notebook', '').strip()
    accounts = data.get('accounts', [])   # [{account, type, desc, cra_t1, cra_t2125}]
    header   = data.get('header', '')

    if not notebook or not accounts:
        return jsonify({'error': 'notebook and accounts are required'}), 400

    config       = _hledger_config_for_notebook(notebook)
    journal_path = _hledger_journal_path(config)
    if not journal_path:
        return jsonify({'error': 'Could not resolve journal path'}), 400

    out_path = journal_path.parent / 'accounts.journal'
    lines = []
    if header:
        for line in header.splitlines():
            lines.append(f'; {line}' if line.strip() else ';')
        lines.append('')

    for entry in accounts:
        name = str(entry.get('account', '')).strip()
        if not name:
            continue
        acc_type  = str(entry.get('type', '')).strip().lower()
        desc = str(entry.get('desc', '')).strip()
        cra  = str(entry.get('cra_t1', '') or entry.get('cra_t2125', '')).strip()
        comment_parts = []
        if desc: comment_parts.append(desc)
        if cra:  comment_parts.append(f'CRA line {cra}')
        if comment_parts:
            lines.append(f'; {" — ".join(comment_parts)}')
        type_code  = _HLEDGER_TYPE_MAP.get(acc_type, '')
        is_toplevel = ':' not in name
        if type_code and is_toplevel:
            lines.append(f'account {name}  ; type:{type_code}')
        else:
            lines.append(f'account {name}')
        lines.append('')

    try:
        out_path.write_text('\n'.join(lines))
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    # Resolve each `include` directive to an absolute path and compare against
    # out_path directly — a substring check on the literal text "accounts.journal"
    # false-positives whenever the main journal mentions a *different*
    # accounts.journal (e.g. a hand-written one at another location predating
    # a wizard regen), silently leaving the newly-generated file uncredited.
    include_needed = True
    if journal_path.exists():
        for line in journal_path.read_text(errors='replace').splitlines():
            m = re.match(r'\s*include\s+(\S+)', line)
            if not m:
                continue
            inc = Path(m.group(1).split(';')[0].strip()).expanduser()
            if not inc.is_absolute():
                inc = journal_path.parent / inc
            try:
                if inc.resolve() == out_path.resolve():
                    include_needed = False
                    break
            except OSError:
                continue

    return jsonify({
        'ok':             True,
        'path':           str(out_path),
        'include_needed': include_needed,
        'include_line':   f'include {out_path.name}',
    })


@app.route('/api/hledger/aliases', methods=['GET'])
def api_hledger_aliases_get():
    """Return parsed alias directives from aliases.journal."""
    notebook = request.args.get('notebook', '').strip()
    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    config       = _hledger_config_for_notebook(notebook)
    journal_path = _hledger_journal_path(config)
    if not journal_path:
        return jsonify({'error': 'Could not resolve journal path'}), 400

    aliases_path = journal_path.parent / 'aliases.journal'
    aliases = []
    if aliases_path.exists():
        for line in aliases_path.read_text(errors='replace').splitlines():
            stripped = line.strip()
            if stripped.startswith('alias ') and '=' in stripped:
                rest = stripped[6:].strip()
                parts = rest.split('=', 1)
                aliases.append({'pattern': parts[0].strip(), 'account': parts[1].strip()})

    include_needed = True
    if journal_path.exists():
        if 'aliases.journal' in journal_path.read_text(errors='replace'):
            include_needed = False

    return jsonify({
        'aliases':        aliases,
        'path':           str(aliases_path),
        'include_needed': include_needed,
        'include_line':   'include aliases.journal',
    })


@app.route('/api/hledger/aliases', methods=['POST'])
def api_hledger_aliases_set():
    """Write alias directives to aliases.journal."""
    data     = request.get_json(silent=True) or {}
    notebook = data.get('notebook', '').strip()
    aliases  = data.get('aliases', [])   # [{pattern, account}]

    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    config       = _hledger_config_for_notebook(notebook)
    journal_path = _hledger_journal_path(config)
    if not journal_path:
        return jsonify({'error': 'Could not resolve journal path'}), 400

    aliases_path = journal_path.parent / 'aliases.journal'
    lines = ['; aliases.journal — payee / account pattern mappings for CSV import', '']
    for entry in aliases:
        pattern = str(entry.get('pattern', '')).strip()
        account = str(entry.get('account', '')).strip()
        if pattern and account:
            lines.append(f'alias {pattern} = {account}')
    lines.append('')

    try:
        aliases_path.write_text('\n'.join(lines))
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    include_needed = True
    if journal_path.exists():
        if 'aliases.journal' in journal_path.read_text(errors='replace'):
            include_needed = False

    return jsonify({
        'ok':             True,
        'path':           str(aliases_path),
        'include_needed': include_needed,
        'include_line':   'include aliases.journal',
    })


# ---------------------------------------------------------------------------
# API: t timeclock (time tracking)
# ---------------------------------------------------------------------------

def _t_tc_file(override: str | None = None) -> Path:
    """Return Path to the active timeclock file (override > rc > default)."""
    if override:
        return Path(os.path.expanduser(override.strip()))
    rc = Path.home() / '.task/config/timelog.rc'
    default = Path.home() / '.task/time/tw.timeclock'
    if not rc.exists():
        return default
    for line in rc.read_text().splitlines():
        if line.startswith('timelog.file'):
            val = line.split('=', 1)[1].strip()
            return Path(os.path.expanduser(val))
    return default


_TIME_FILE_SUFFIXES = ('.timedot', '.journal', '.timeclock')


def _time_file_refusal(user, override, write=False):
    """None if `user` may read (write) the time file a request names with `file=`, else a 403.
    No override means the configured default file. tech may name any path (the owner, who has a
    shell anyway: ~/freelance/time.timedot keeps working). Anyone else: a .timedot/.journal/
    .timeclock inside a notebook in their scope whose folder they can open, symlinks not
    followed out. Until 2026-10-08 `file=` was any path: /api/t/timedot/content read any file
    and /api/t/timedot/write wrote any, .users/<name>.md included (test_path_endpoints.py)."""
    level = user.get('level', '')
    forbidden = (jsonify({'success': False, 'error': 'forbidden'}), 403)
    if write and not _level_gte(level, 'user'):
        return forbidden
    if not (override or '').strip() or level == 'tech':
        return None
    p = Path(os.path.normpath(os.path.expanduser(override.strip())))
    if not p.is_absolute() or p.suffix not in _TIME_FILE_SUFFIXES:
        return forbidden
    try:
        parts = p.relative_to(os.path.normpath(NB_DIR)).parts
        p.resolve().relative_to(NB_DIR.resolve())
    except (ValueError, OSError):
        return forbidden
    nb = _safe_notebook(parts[0]) if len(parts) > 1 else None
    if not nb or not (NB_DIR / nb).is_dir() or not _notebook_in_scope(user, nb) \
            or not _can_access(user, {}, _folder_config(nb, p.parent)):
        return forbidden
    return None


def _time_file_gate(write=False):
    """Route decorator: refuse a `file=` (query or JSON body) the user may not use."""
    def deco(f):
        @functools.wraps(f)
        def inner(*a, **k):
            body = request.get_json(silent=True) if request.method != 'GET' else None
            override = request.args.get('file') or (body.get('file') if isinstance(body, dict) else None)
            refused = _time_file_refusal(session.get('user', {}), override, write=write)
            return refused or f(*a, **k)
        return inner
    return deco


def _t_td_file(override: str | None = None) -> Path:
    """Return Path to the active timedot file (override > rc > default)."""
    if override:
        return Path(os.path.expanduser(override.strip()))
    rc = Path.home() / '.task/config/timelog.rc'
    default = _t_tc_file().parent / 'tw.timedot'
    if not rc.exists():
        return default
    for line in rc.read_text().splitlines():
        if line.startswith('timelog.timedot_file'):
            val = line.split('=', 1)[1].strip()
            return Path(os.path.expanduser(val))
    return default


def _t_timedot_last(td_file: Path) -> dict:
    """Return last entry info from a timedot file."""
    if not td_file.exists():
        return {'state': 'none'}
    last_date = last_acct = last_time = None
    for line in td_file.read_text().splitlines():
        t = line.strip()
        if not t or t.startswith((';', '#', '*', '//')):
            continue
        dm = re.match(r'^(\d{4})[/-](\d{2})[/-](\d{2})', t)
        if dm:
            last_date = f'{dm.group(1)}-{dm.group(2)}-{dm.group(3)}'
            continue
        em = re.match(r'^(.+?)\s{2,}([.\s\d]+[hm]?)\s*(?:;.*)?$', t)
        if em:
            last_acct = em.group(1).rstrip()
            last_time = em.group(2).strip()
    if last_acct:
        return {'state': 'has_entries', 'account': last_acct,
                'time': last_time, 'date': last_date}
    return {'state': 'empty'}


def _t_period_bounds(period, today):
    """(start_date, end_date|None) for a report period; end is exclusive, None means up to now.
    Periods: today, thisweek/week, thismonth/month, lastweek, lastmonth; anything else is today."""
    from datetime import timedelta as _td
    monday = today - _td(days=today.weekday())
    month1 = today.replace(day=1)
    if period in ('thisweek', 'week'):
        return monday, None
    if period in ('thismonth', 'month'):
        return month1, None
    if period == 'lastweek':
        return monday - _td(days=7), monday
    if period == 'lastmonth':
        prev_end = month1                      # exclusive end = first of this month
        prev_start = (month1 - _td(days=1)).replace(day=1)
        return prev_start, prev_end
    return today, None                         # today, '', or unknown


def _t_timedot_parse_report(td_file: Path, period: str) -> dict:
    """Parse a timedot file and return hours-by-account for the period."""
    from datetime import date as _date, timedelta as _td
    if not td_file.exists():
        return {'rows': [], 'total_hours': 0}
    cutoff, end = _t_period_bounds(period, _date.today())

    by_account: dict = {}
    cur_date = None
    for line in td_file.read_text().splitlines():
        t = line.strip()
        if not t or t.startswith((';', '#', '*', '//')):
            continue
        dm = re.match(r'^(\d{4})[/-](\d{2})[/-](\d{2})', t)
        if dm:
            from datetime import date as _date2
            try:
                cur_date = _date2(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
            except ValueError:
                cur_date = None
            continue
        if cur_date is None or cur_date < cutoff or (end and cur_date >= end):
            continue
        em = re.match(r'^(.+?)\s{2,}([.\s\d]+[hm]?)\s*(?:;.*)?$', t)
        if not em:
            continue
        acct = em.group(1).rstrip()
        raw  = em.group(2).strip()
        # Parse time: dots=0.25h each, Nh, Nm, decimal
        if raw.endswith('h'):
            hrs = float(raw[:-1]) if raw[:-1] else 0
        elif raw.endswith('m'):
            hrs = float(raw[:-1]) / 60 if raw[:-1] else 0
        elif re.match(r'^\d+(\.\d+)?$', raw):
            hrs = float(raw)
        else:
            hrs = raw.count('.') * 0.25
        if hrs > 0:
            by_account[acct] = by_account.get(acct, 0) + hrs

    rows = sorted([{'account': k, 'hours': round(v, 4)} for k, v in by_account.items()],
                  key=lambda r: r['account'])
    return {'rows': rows, 'total_hours': round(sum(r['hours'] for r in rows), 4)}


def _t_parse_status(tc_file: Path) -> dict:
    """Read timeclock file and return current state dict."""
    if not tc_file.exists():
        return {'state': 'none'}
    last_i = last_o = last_kind = None
    for line in tc_file.read_text().splitlines():
        if line.startswith('i '):
            last_i = line; last_kind = 'i'
        elif line.startswith('o '):
            last_o = line; last_kind = 'o'
    if last_kind is None:
        return {'state': 'none'}

    parts_i = (last_i or '').split()
    account = parts_i[3] if len(parts_i) > 3 else ''
    raw_desc = ' '.join(parts_i[4:]) if len(parts_i) > 4 else ''
    desc = raw_desc.split(';')[0].strip()

    if last_kind == 'i':
        try:
            dt_str = f"{parts_i[1]} {parts_i[2]}"
            start = datetime.strptime(dt_str, '%Y/%m/%d %H:%M:%S')
            elapsed = int((datetime.now() - start).total_seconds())
        except Exception:
            elapsed = 0
        return {'state': 'in', 'account': account, 'desc': desc,
                'since': parts_i[2] if len(parts_i) > 2 else '',
                'elapsed_seconds': max(0, elapsed)}
    else:
        out_parts = (last_o or '').split()
        return {'state': 'out', 'account': account,
                'last_out': out_parts[2] if len(out_parts) > 2 else ''}


def _t_parse_report(tc_file: Path, period: str) -> dict:
    """Parse timeclock entries and return seconds-by-account for the given period."""
    from datetime import datetime as _dt, date as _date, timedelta as _td
    if not tc_file.exists():
        return {'rows': [], 'total_seconds': 0}
    start_d, end_d = _t_period_bounds(period, _date.today())
    cutoff = _dt(start_d.year, start_d.month, start_d.day)
    end    = _dt(end_d.year, end_d.month, end_d.day) if end_d else None

    by_account: dict = {}
    last_i: dict | None = None
    for line in tc_file.read_text().splitlines():
        if line.startswith('i '):
            parts = line.split()
            try:
                dt = _dt.strptime(f"{parts[1]} {parts[2]}", '%Y/%m/%d %H:%M:%S')
                last_i = {'dt': dt, 'account': parts[3] if len(parts) > 3 else 'unknown'}
            except Exception:
                last_i = None
        elif line.startswith('o ') and last_i:
            parts = line.split()
            try:
                dt_out = _dt.strptime(f"{parts[1]} {parts[2]}", '%Y/%m/%d %H:%M:%S')
                if (last_i['dt'] >= cutoff or dt_out > cutoff) and (end is None or last_i['dt'] < end):
                    # Clip to the [cutoff, end) window
                    start   = max(last_i['dt'], cutoff)
                    dt_stop = min(dt_out, end) if end else dt_out
                    secs    = max(0, int((dt_stop - start).total_seconds()))
                    acct    = last_i['account']
                    by_account[acct] = by_account.get(acct, 0) + secs
                last_i = None
            except Exception:
                last_i = None
    # Add open entry (only for an open-ended period — a past window has a fixed end)
    if last_i and end is None and last_i['dt'] >= cutoff:
        start = max(last_i['dt'], cutoff)
        secs  = max(0, int((_dt.now() - start).total_seconds()))
        acct  = last_i['account']
        by_account[acct] = by_account.get(acct, 0) + secs

    rows = sorted([{'account': k, 'seconds': v} for k, v in by_account.items()],
                  key=lambda r: r['account'])
    return {'rows': rows, 'total_seconds': sum(r['seconds'] for r in rows)}


@app.route('/api/hledger/clear-account-notes', methods=['POST'])
def api_hledger_clear_account_notes():
    """Delete the accounts/ folder from a notebook (full rebuild target)."""
    data     = request.get_json(silent=True) or {}
    notebook = data.get('notebook', '').strip()
    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    nb_root = NB_DIR / notebook
    if not nb_root.is_dir():
        return jsonify({'error': f'notebook {notebook!r} not found'}), 404

    accounts_dir = nb_root / 'accounting' / 'accounts'
    files = []
    if accounts_dir.is_dir():
        files = [f.name for f in accounts_dir.glob('*.md') if not f.name.startswith('.')]
        try:
            for f in accounts_dir.glob('*.md'):
                if not f.name.startswith('.'):
                    f.unlink()
            index_path = accounts_dir / '.index'
            if index_path.exists():
                index_path.write_text('')
        except OSError as e:
            return jsonify({'error': str(e)}), 500

    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add', '-A'], cwd=str(nb_root), capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', '[nb] Clear accounts/ for rebuild'],
                   cwd=str(nb_root), capture_output=True, env=env)

    return jsonify({'deleted': len(files), 'files': files})


# ---------------------------------------------------------------------------
# hledger daily-note import / export
# ---------------------------------------------------------------------------

def _parse_journal_by_date(content, date_from='', date_to=''):
    """Return {date_str: [txn_block, ...]} from hledger journal text."""
    date_re = re.compile(r'^(\d{4}[-/]\d{2}[-/]\d{2})\b')
    result  = {}
    for block in re.split(r'\n\s*\n', content):
        block = block.strip()
        if not block:
            continue
        m = date_re.match(block.split('\n')[0])
        if not m:
            continue
        ds = m.group(1).replace('/', '-')
        if date_from and ds < date_from:
            continue
        if date_to and ds > date_to:
            continue
        result.setdefault(ds, []).append(block)
    return result


@app.route('/api/hledger/export-daily', methods=['POST'])
def api_hledger_export_daily():
    """Extract hledger blocks from daily notes → journal file.

    Scans both flat YYYYMMDD.md (nb daily convention) and hierarchical
    YYYY-MM/YYYY-MM-DD.md (obsidian_hledger convention) layouts.
    """
    data      = request.get_json(silent=True) or {}
    notebook  = data.get('notebook', '').strip()
    date_from = data.get('from', '')
    date_to   = data.get('to', '')
    output    = data.get('output', '').strip()
    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'error': f'notebook {notebook!r} not found'}), 404

    fence_re = re.compile(r'```hledger\n(.*?)```', re.DOTALL)
    blocks   = []
    for fpath in sorted(nb_path.rglob('*.md')):
        stem = fpath.stem
        if re.match(r'^\d{8}$', stem):
            ds = f'{stem[:4]}-{stem[4:6]}-{stem[6:]}'
        elif re.match(r'^\d{4}-\d{2}-\d{2}$', stem):
            ds = stem
        else:
            continue
        if date_from and ds < date_from:
            continue
        if date_to and ds > date_to:
            continue
        _, body = parse_frontmatter(fpath.read_text(errors='replace'))
        for blk in fence_re.findall(body):
            stripped = blk.strip()
            if stripped:
                blocks.append(stripped)

    content = '\n\n'.join(blocks) + ('\n' if blocks else '')
    if output:
        try:
            out_path = Path(os.path.expanduser(output))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if out_path.exists():
                base, ext = out_path.stem, out_path.suffix
                i = 1
                while out_path.exists():
                    out_path = out_path.with_name(f'{base}_{i}{ext}')
                    i += 1
            out_path.write_text(content)
        except OSError as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'ok': True, 'path': str(out_path), 'blocks': len(blocks)})
    return jsonify({'ok': True, 'content': content, 'blocks': len(blocks)})


@app.route('/api/hledger/import-daily', methods=['POST'])
def api_hledger_import_daily():
    """Import hledger journal transactions into YYYYMMDD.md daily notes."""
    data      = request.get_json(silent=True) or {}
    notebook  = data.get('notebook', '').strip()
    file_path = data.get('file', '').strip()
    date_from = data.get('from', '')
    date_to   = data.get('to', '')
    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    if not file_path:
        return jsonify({'error': 'file required'}), 400
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'error': f'notebook {notebook!r} not found'}), 404
    try:
        jpath = Path(os.path.expanduser(file_path))
        if not jpath.exists():
            return jsonify({'error': f'file not found: {file_path}'}), 404
        journal_text = jpath.read_text(errors='replace')
    except OSError as e:
        return jsonify({'error': str(e)}), 400

    txns    = _parse_journal_by_date(journal_text, date_from, date_to)
    created = updated = 0
    errors  = []
    _fence_re = re.compile(r'(```hledger\n)(.*?)(```)', re.DOTALL)
    for ds, blocks in sorted(txns.items()):
        stem      = ds.replace('-', '')
        note_path = nb_path / f'{stem}.md'
        new_txns  = '\n\n'.join(blocks)
        try:
            if note_path.exists():
                existing = note_path.read_text(errors='replace')
                m = _fence_re.search(existing)
                if m:
                    inner = m.group(2).rstrip('\n')
                    new_inner = inner + ('\n\n' if inner else '') + new_txns
                    note_path.write_text(
                        existing[:m.start()] + f'```hledger\n{new_inner}\n```' + existing[m.end():]
                    )
                else:
                    note_path.write_text(existing.rstrip() + '\n\n```hledger\n' + new_txns + '\n```\n')
                updated += 1
            else:
                note_path.write_text(f'---\ntitle: "{ds}"\ntype: note\n---\n\n# {ds}\n\n```hledger\n{new_txns}\n```\n')
                idx_path = nb_path / '.index'
                if idx_path.exists():
                    idx = idx_path.read_text().splitlines()
                    if note_path.name not in idx:
                        idx_path.write_text('\n'.join(idx + [note_path.name]) + '\n')
                created += 1
        except OSError as e:
            errors.append(f'{ds}: {e}')

    env_ = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add', '-A'], cwd=str(nb_path), capture_output=True, env=env_)
    subprocess.run(['git', 'commit', '-m',
                    f'[nb] Import hledger transactions ({created} created, {updated} updated)'],
                   cwd=str(nb_path), capture_output=True, env=env_)

    return jsonify({'ok': True, 'created': created, 'updated': updated, 'errors': errors})


def _parse_hl_amount(s):
    """Parse a hledger amount string like '£1,234.56' or '-5.00' to float."""
    if not s or s.strip() in ('', '0'):
        return 0.0
    cleaned = re.sub(r'[^\d.\-]', '', s.replace(',', ''))
    try:
        return float(cleaned) if cleaned not in ('', '-') else 0.0
    except ValueError:
        return 0.0


def _hl_bal_csv(text):
    """Parse hledger bal --output-format=csv output.

    Returns (month_labels, [(account, [float])]).
    Skips title rows, section markers, and the Total row.
    Handles both plain bal (no title row) and is/bs format (title row present).
    """
    reader = csv.reader(text.splitlines())
    header = None
    rows = []
    for row in reader:
        if not row:
            continue
        if all(v.strip() == '' for v in row[1:]):
            continue
        if header is None:
            header = row
            continue
        rows.append(row)

    if not header:
        return [], []

    month_indices = []
    month_labels  = []
    for i, col in enumerate(header[1:], 1):
        col = col.strip()
        if col.lower() == 'total':
            continue
        month_labels.append(col)
        month_indices.append(i)

    accounts = []
    for row in rows:
        account = row[0].strip()
        if account.lower() in ('total', ''):
            continue
        amounts = [_parse_hl_amount(row[i] if i < len(row) else '') for i in month_indices]
        accounts.append((account, amounts))

    return month_labels, accounts


def _sum_amounts(accounts, n):
    totals = [0.0] * n
    for _, amounts in accounts:
        for i, v in enumerate(amounts[:n]):
            totals[i] += v
    return totals


@app.route('/api/hledger/chart')
def api_hledger_chart():
    notebook = request.args.get('notebook', '').strip()
    report   = request.args.get('report', 'cashflow').strip()
    period   = request.args.get('period', 'thisyear').strip()

    config  = _hledger_config_for_notebook(notebook) if notebook else None
    jpath   = _hledger_journal_path(config)
    if not jpath:
        return jsonify({'error': 'no journal configured'}), 400

    depth = request.args.get('depth', '2').strip()

    def run_bal(type_code, extra_args='', monthly=True):
        cmd = ['hledger', '-f', str(jpath), 'bal', f'type:{type_code}',
               '-N', '--output-format=csv', '-p', period]
        if monthly:
            cmd.append('--monthly')
        if extra_args:
            cmd += shlex.split(extra_args)
        r = subprocess.run(cmd, capture_output=True, text=True)
        return r.stdout

    def run_pie(type_code):
        _, accts = _hl_bal_csv(run_bal(type_code, f'--depth {shlex.quote(depth)}', monthly=False))
        labels = [a for a, _ in accts]
        values = [round(abs(v[0]), 2) if v else 0.0 for _, v in accts]
        return labels, values

    try:
        if report == 'cashflow':
            rev_labels, rev_accts = _hl_bal_csv(run_bal('R'))
            exp_labels, exp_accts = _hl_bal_csv(run_bal('X'))
            labels = rev_labels or exp_labels
            n      = len(labels)
            income   = [-v for v in _sum_amounts(rev_accts, n)]
            expenses = _sum_amounts(exp_accts, n)
            cur = 0.0
            cumulative = []
            for inc, exp in zip(income, expenses):
                cur += inc - exp
                cumulative.append(round(cur, 2))
            return jsonify({
                'report': 'cashflow', 'labels': labels,
                'income':     [round(v, 2) for v in income],
                'expenses':   [round(v, 2) for v in expenses],
                'cumulative': cumulative,
            })

        elif report == 'networth':
            ast_labels, ast_accts = _hl_bal_csv(run_bal('A'))
            lib_labels, lib_accts = _hl_bal_csv(run_bal('L'))
            labels = ast_labels or lib_labels
            n      = len(labels)
            assets      = _sum_amounts(ast_accts, n)
            liabilities = _sum_amounts(lib_accts, n)
            networth    = [round(a - abs(l), 2) for a, l in zip(assets, liabilities)]
            return jsonify({
                'report': 'networth', 'labels': labels,
                'assets':      [round(v, 2) for v in assets],
                'liabilities': [round(abs(v), 2) for v in liabilities],
                'networth':    networth,
            })

        elif report == 'expenses':
            labels, accts = _hl_bal_csv(run_bal('X', f'--depth {shlex.quote(depth)}'))
            n = len(labels)
            series = [{'label': acct, 'data': [round(v, 2) for v in amounts[:n]]}
                      for acct, amounts in accts]
            return jsonify({'report': 'expenses', 'labels': labels, 'series': series})

        elif report == 'expenses-pie':
            labels, values = run_pie('X')
            return jsonify({'report': 'expenses-pie', 'labels': labels, 'values': values})

        elif report == 'assets-pie':
            labels, values = run_pie('A')
            return jsonify({'report': 'assets-pie', 'labels': labels, 'values': values})

        elif report == 'income-pie':
            labels, values = run_pie('R')
            return jsonify({'report': 'income-pie', 'labels': labels, 'values': values})

        else:
            return jsonify({'error': f'unknown report: {report}'}), 400

    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/hledger/cbql-query', methods=['POST'])
def api_hledger_cbql_query():
    """Run a hledger query against timedot content extracted from a CBQL source note.

    Body: { timedot, query, rate, commodity }
      timedot   — raw timedot (pre-sliced to timeframe; accounts already expanded)
      query     — hledger command + args (e.g. 'bal' or 'reg --daily')
      rate      — hourly rate as float; 0 = no price conversion
      commodity — currency code (e.g. 'CAD')
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'guest'):
        return jsonify(error='forbidden'), 403

    data         = request.get_json(force=True) or {}
    journal_file = (data.get('journalFile') or '').strip()  # path to real journal (preferred)
    journal      = (data.get('journal') or '').strip()       # inline journal content
    timedot      = (data.get('timedot') or '').strip()       # inline timedot content
    query        = (data.get('query') or 'bal').strip()

    args = shlex.split(query)
    if not args or args[0] not in (_HLEDGER_READ_CMDS | _HLEDGER_TEXT_CMDS):
        return jsonify({'error': f'command not allowed: {args[0] if args else ""}'}), 400

    if journal_file:
        # Query a real journal file directly — no temp files, journals are complete records
        jpath = Path(os.path.expanduser(journal_file)).resolve()
        try:
            rel = jpath.relative_to(NB_DIR.resolve())
        except ValueError:
            return jsonify({'error': 'invalid journal path'}), 400
        if not jpath.exists():
            return jsonify({'error': f'journal not found: {journal_file}'}), 404
        notebook = rel.parts[0] if rel.parts else ''
        nb_meta = _notebook_config(notebook) if notebook else {}
        if not _can_access(user, {}, nb_meta):
            return jsonify({'error': 'Access denied'}), 403
        try:
            result = subprocess.run(
                ['hledger', '-f', str(jpath)] + args,
                capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                return jsonify({'error': result.stderr or 'hledger error'}), 500
            return jsonify({'result': result.stdout})
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # Inline content path (timedot CBQL blocks, etc.)
    content = journal or timedot
    if not content:
        return jsonify({'result': ''}), 200

    suffix = '.journal' if journal else '.timedot'
    import tempfile as _tf, os as _os2
    tf_path = None
    try:
        with _tf.NamedTemporaryFile(mode='w', suffix=suffix, delete=False, prefix='nb-cbql-') as tf:
            tf.write(content + '\n')
            tf_path = tf.name
        result = subprocess.run(
            ['hledger', '-f', tf_path] + args,
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            return jsonify({'error': result.stderr or 'hledger error'}), 500
        return jsonify({'result': result.stdout})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if tf_path:
            try: _os2.unlink(tf_path)
            except: pass


@app.route('/api/t/status')
@_time_file_gate(write=False)
def api_t_status():
    return jsonify(_t_parse_status(_t_tc_file(request.args.get('file'))))


@app.route('/api/t/report')
@_time_file_gate(write=False)
def api_t_report():
    period = request.args.get('period', 'today').strip()
    return jsonify(_t_parse_report(_t_tc_file(request.args.get('file')), period))


@app.route('/api/t/accounts')
@_time_file_gate(write=False)
def api_t_accounts():
    tc = _t_tc_file(request.args.get('file'))
    if not tc.exists():
        return jsonify({'accounts': []})
    accounts = sorted({l.split()[3] for l in tc.read_text().splitlines()
                       if l.startswith('i ') and len(l.split()) > 3})
    return jsonify({'accounts': accounts})


@app.route('/api/t/in', methods=['POST'])
@_time_file_gate(write=True)
def api_t_in():
    data    = request.get_json(silent=True) or {}
    account = data.get('account', '').strip()
    desc    = data.get('desc', '').strip()
    if not account:
        return jsonify({'success': False, 'error': 'account required'}), 400
    tc = _t_tc_file(data.get('file'))
    tc.parent.mkdir(parents=True, exist_ok=True)
    if not tc.exists():
        tc.touch()
    status = _t_parse_status(tc)
    if status['state'] == 'in':
        if status['account'] == account:
            return jsonify({'success': False, 'error': f'Already clocked in to {account}'}), 409
        now_str = datetime.now().strftime('%Y/%m/%d %H:%M:%S')
        with open(tc, 'a') as f:
            f.write(f'o {now_str}\n')
    now_str = datetime.now().strftime('%Y/%m/%d %H:%M:%S')
    entry = f'i {now_str} {account}'
    if desc:
        entry += f'  {desc}'
    with open(tc, 'a') as f:
        f.write(f'\n{entry}\n')
    return jsonify({'success': True})


@app.route('/api/t/out', methods=['POST'])
@_time_file_gate(write=True)
def api_t_out():
    data = request.get_json(silent=True) or {}
    tc = _t_tc_file(data.get('file'))
    status = _t_parse_status(tc)
    if status['state'] != 'in':
        return jsonify({'success': False, 'error': 'Not clocked in'}), 409
    now_str = datetime.now().strftime('%Y/%m/%d %H:%M:%S')
    with open(tc, 'a') as f:
        f.write(f'o {now_str}\n')
    return jsonify({'success': True})


@app.route('/api/t/timedot/status')
@_time_file_gate(write=False)
def api_t_timedot_status():
    return jsonify(_t_timedot_last(_t_td_file(request.args.get('file'))))


@app.route('/api/t/timedot/report')
@_time_file_gate(write=False)
def api_t_timedot_report():
    period = request.args.get('period', 'today').strip()
    return jsonify(_t_timedot_parse_report(_t_td_file(request.args.get('file')), period))


@app.route('/api/t/timedot/content')
@_time_file_gate(write=False)
def api_t_timedot_content():
    td = _t_td_file(request.args.get('file'))
    if not td.exists():
        return jsonify({'content': '', 'exists': False, 'path': str(td)})
    return jsonify({'content': td.read_text(), 'exists': True, 'path': str(td)})


@app.route('/api/t/timedot/append', methods=['POST'])
@_time_file_gate(write=True)
def api_t_timedot_append():
    data  = request.get_json(silent=True) or {}
    td    = _t_td_file(data.get('file'))
    lines = (data.get('lines') or '').strip()
    if not lines:
        return jsonify({'success': False, 'error': 'lines required'}), 400
    td.parent.mkdir(parents=True, exist_ok=True)
    with open(td, 'a') as f:
        f.write('\n' + lines + '\n')
    return jsonify({'success': True, 'path': str(td)})


def _nb_index_add(file_path: Path):
    """Add file_path to its notebook's .index if not already listed (walk-up search)."""
    p = Path(file_path).resolve()
    candidate = p.parent
    while candidate != candidate.parent:
        idx = candidate / '.index'
        if idx.exists():
            rel = str(p.relative_to(candidate))
            lines = idx.read_text(errors='replace').splitlines()
            if rel not in lines:
                with open(idx, 'a') as f:
                    f.write(rel + '\n')
            return
        candidate = candidate.parent


def _ensure_journal_stubs(journal_path: Path, project: bool = True):
    """Ensure a project's master journal exists, creating it (with
    `include` lines for every real {stem}-gen.*.journal sibling already on
    disk) if it's missing entirely — then, as before, touch any file named
    in an existing master's own `include` directive that doesn't exist yet.

    The add:org wizard's project-dotfile template only ever sets the
    journal: frontmatter *pointer* — every step in its grammar
    (KIND: notebook|folder|note|contact|today, invariant 40) that writes a
    file writes a real note with frontmatter, and a plain hledger journal
    isn't one, so nothing in the wizard ever creates the actual .journal
    file. Confirmed live 2026-09-01: djp:projects/Johnson/Aarons-house's
    master journal had never existed despite three real -gen.*.journal
    siblings already existing from genuine timedot/csv activity — every
    hl/CBQL query against it failed with "data file was not found." This
    function is already called on every timedot-block save
    (api_t_timedot_write), so closing the gap here makes it self-healing
    for both newly-scaffolded and already-broken projects alike, without
    needing a wizard grammar change or manual intervention.

    Deliberately does NOT touch an already-existing master journal's own
    content/include list — unlike the `-gen.*` files themselves (house
    rule: generated, never hand-edited), the master journal is the one
    hledger artifact in this system a person might reasonably
    hand-maintain (account declarations, extra includes, opening
    balances).

    A new project master always includes the labour and materials journals, written
    yet or not: it is created by the .timedot save, which comes just before the first
    labour journal, so listing only what existed left labour out for good
    (project-journal-includes finds the ones made before 2026-12-27)."""
    if not journal_path:
        return
    if not journal_path.exists():
        stem = journal_path.stem
        siblings = {p.name for p in journal_path.parent.glob(f'{stem}-gen.*.journal')} \
            if journal_path.parent.is_dir() else set()
        if project:
            siblings |= {f'{stem}-gen.labour.journal', f'{stem}-gen.materials.journal'}
        siblings = sorted(siblings)
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f'; {journal_path.stem} — master journal, auto-created', ''] + \
                [f'include {name}' for name in siblings]
        journal_path.write_text('\n'.join(lines) + '\n')
    import re as _re
    text = journal_path.read_text(errors='replace')
    # hledger reads the path to the end of the line, spaces included ((\S+) made a stray
    # `journals/Quanset` from "Quanset hut assembley-gen...", 2026-12-13); a glob is a pattern,
    # not a file to stub.
    for m in _re.finditer(r'^include[ \t]+(.+?)[ \t]*$', text, _re.MULTILINE):
        if any(c in m.group(1) for c in '*?['):
            continue
        inc = (journal_path.parent / m.group(1)).resolve()
        if not inc.exists():
            inc.parent.mkdir(parents=True, exist_ok=True)
            inc.write_text('; stub — populated automatically on first block save\n')


@app.route('/api/t/timedot/write', methods=['POST'])
@_time_file_gate(write=True)
def api_t_timedot_write():
    data    = request.get_json(silent=True) or {}
    td      = _t_td_file(data.get('file'))
    content = data.get('content', '')
    td.parent.mkdir(parents=True, exist_ok=True)
    td.write_text(content)
    master_stem = td.stem.removesuffix('-gen')
    _ensure_journal_stubs(td.parent / f'{master_stem}.journal', project=td.stem.endswith('-gen'))
    _nb_index_add(td)
    _hledger_cache.clear()
    return jsonify({'success': True, 'path': str(td)})


@app.route('/api/t/journal/from-csv', methods=['POST'])
def api_t_journal_from_csv():
    """Generate a domain hledger journal from a named csv block in a note.

    Body: { selector, token }
    Reads journal: + project: + rate: from note FM.
    Derives journal path: dirname(journal:)/{stem}.{token}.journal
    Writes the file and returns { success, path }.
    """
    import csv as _csv, io as _io
    HST = 0.13
    PAD = 46

    data     = request.get_json(silent=True) or {}
    selector = data.get('selector', '').strip()
    token    = data.get('token', '').strip()
    if not selector or not token:
        return jsonify({'success': False, 'error': 'selector and token required'}), 400

    user = session.get('user', {})
    if not _can_write(user, selector):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    note_path = _resolve_to_nb_path(selector)
    if not note_path or not note_path.exists():
        return jsonify({'success': False, 'error': 'note not found'}), 404

    text          = note_path.read_text(errors='replace')
    meta, body    = parse_frontmatter(text)
    notebook      = _notebook_for_path(note_path)
    _fcfg         = _folder_config(notebook, str(note_path))
    project       = meta.get('project', note_path.stem)
    journal_key   = str(meta.get('journal') or _fcfg.get('journal') or '').strip()
    if not journal_key:
        return jsonify({'success': False, 'error': 'journal: FM key not set'}), 400

    journal_path  = Path(os.path.expanduser(journal_key))
    if not re.fullmatch(r'[A-Za-z0-9_-]+', token):
        return jsonify({'success': False, 'error': 'invalid token'}), 400
    out_path      = journal_path.with_name(f'{journal_path.stem}-gen.{token}.journal')
    refused = _time_file_refusal(user, str(out_path), write=True)
    if refused:
        return refused

    # clear=true: block was removed from note — write empty stub so journal is blank
    if data.get('clear'):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(f'; {project} {token} journal — cleared\n; DO NOT HAND EDIT — generated file\n')
        _hledger_cache.clear()
        return jsonify({'success': True, 'cleared': True, 'path': str(out_path)})

    mat_acct      = f'Expenses:{token.capitalize()}:{project}'
    bank_acct     = 'Assets:Bank:Business:Chequing'
    itc_acct      = 'Assets:HST:InputTaxCredits'

    from datetime import date as _date

    # Each block's transaction date is the nearest preceding '## YYYY-MM-DD'
    # diary heading -- mirrors timedot's own date inheritance (_injectDateContext /
    # _timedotExtractFile). Falls back to started:/today only for a block with no
    # heading above it. Without this, every block's entries were dated from the
    # project's started: frontmatter regardless of which diary day they were
    # actually logged under -- so on any project invoiced more than once, a
    # materials block added after the first invoice landed *before* every
    # subsequent invoice's since-last-invoice cutoff and silently never billed.
    default_date = meta.get('started') or str(_date.today())

    # Raw note text has no header row (headers come from .lib/ template); col[0]=name, col[4]=total.
    rows_by_date = _csv_block_rows(body, token, default_date)

    if not rows_by_date:
        return jsonify({'success': False, 'error': f'no csv {token} block found'}), 404

    jlines = [
        f'; {project} {token} journal — DO NOT HAND EDIT',
        f'; Auto-generated from csv block in note. Edit source blocks in nb-web.',
        f'',
        f'account {mat_acct}',
        f'',
    ]
    any_rows = False
    for txn_date in sorted(rows_by_date):
        reader = _csv.reader(_io.StringIO('\n'.join(rows_by_date[txn_date])))
        parsed = [r for r in reader if any(c.strip() for c in r)]

        total      = 0.0
        desc_lines = []
        for row in parsed:
            lt = _csv_row_total(row)
            if lt:
                total += lt
                item = row[0].strip() if row else '?'
                desc_lines.append(f'  ; {item}: ${lt:.2f}')

        if not desc_lines:
            continue
        any_rows = True
        total = round(total, 2)
        hst   = round(total * HST, 2)
        gross = round(total + hst, 2)
        jlines += [f'{txn_date} {project} — {token}'] + desc_lines + [
            f'    {mat_acct:<{PAD}} {total:.2f} CAD',
            f'    {itc_acct:<{PAD}} {hst:.2f} CAD',
            f'    {bank_acct:<{PAD}} {-gross:.2f} CAD',
            f'',
        ]

    if not any_rows:
        return jsonify({'success': False, 'error': f'csv {token} block has no data rows'}), 400

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text('\n'.join(jlines))
    _nb_index_add(out_path)
    _ensure_journal_stubs(journal_path)
    _hledger_cache.clear()
    return jsonify({'success': True, 'path': str(out_path)})


def _marker_cutoff(ref: str) -> str:
    """The last day a billing marker covers: its `thru YYYY-MM-DD`, else (markers from
    before 2026-12-27) its first date, else ''. Twin: _cbqlCutoff (nbweb-codeblocks.js)."""
    m = re.search(r'\bthru\s+(\d{4}-\d{2}-\d{2})', ref) or re.search(r'(\d{4}-\d{2}-\d{2})', ref)
    return m.group(1) if m else ''


def _last_invoice_cutoff(journal_key: str) -> str:
    """Read the project diary alongside the journal and return the cutoff date of the
    last INVOICED marker, or '' if none. Diary lives at ../name.md relative to
    the journals/ folder (e.g. journals/nathan.journal → ../nathan.md)."""
    if not journal_key:
        return ''
    jpath = Path(os.path.expanduser(journal_key))
    diary = jpath.parent.parent / f'{jpath.stem}.md'
    if not diary.exists():
        return ''
    for line in reversed(diary.read_text(errors='replace').splitlines()):
        m = re.search(r'INVOICED:\s+(\S+\s+\d{4}-\d{2}-\d{2}.*)', line)
        if m:
            return _marker_cutoff(m.group(1))
    return ''


def _scope_predicate(scope: str, cutoff: str, today: str):
    """Return fn(entry_date_str) -> bool for the given scope.
    'since_invoice' (default, billing): after the last INVOICED marker — the
    real invoicing behaviour, unchanged.
    'future' (quotes — 'what's left'): strictly after real wall-clock today.
    Never trust marker text for this, only real dates — see project-today-boundary.
    'all' (quotes — 'whole job'): everything, no filter."""
    if scope == 'future':
        return lambda d: d > today
    if scope == 'all':
        return lambda d: True
    return lambda d: (not cutoff) or d > cutoff


def _parse_labour_entries(journal_key: str, scope: str = 'since_invoice', through: str = ''):
    """Parse labour journal into per-entry dicts. Returns (entries, total_cad).
    Each entry: {date, hours, description, amount, journal_rate}
    through: last date to include ('' = no end).
    scope: 'since_invoice' (default, invoicing) | 'future' | 'all' (quotes)."""
    if not journal_key:
        return [], 0.0
    jpath = Path(os.path.expanduser(journal_key))
    labour_j = jpath.with_name(jpath.stem + '-gen.labour.journal')
    if not labour_j.exists():
        return [], 0.0
    from datetime import date as _date
    cutoff  = _last_invoice_cutoff(journal_key) if scope == 'since_invoice' else ''
    include = _scope_predicate(scope, cutoff, str(_date.today()))
    entries, total, cur = [], 0.0, None
    for line in labour_j.read_text(errors='replace').splitlines():
        m = re.match(r'^(\d{4}-\d{2}-\d{2})\s+\S.*?—\s*([\d.]+)h\s*@\s*\$([\d.]+)(?:\s*;\s*(.+))?', line)
        if m:
            entry_date = m.group(1)
            if not include(entry_date) or (through and entry_date > through):
                cur = None
                continue
            cur = {'date': entry_date, 'hours': float(m.group(2)),
                   'description': (m.group(4) or '').strip(), 'amount': 0.0,
                   'journal_rate': float(m.group(3))}
            entries.append(cur)
        elif cur:
            # .*\S, not \S+: an account name may contain spaces ("Acme:Garden shed wall")
            m2 = re.match(r'\s+Assets:AR:.*\S\s+([\d.]+)\s+CAD', line)
            if m2:
                cur['amount'] = float(m2.group(1))
                total += cur['amount']
    return entries, round(total, 2)


def _invoice_journal_totals(journal_key: str, scope: str = 'since_invoice', through: str = ''):
    """Read labour + all csv-token expense journals.
    Returns (labour_total, expense_dict) where expense_dict = {token: (subtotal, gross)}.
    Discovers tokens by globbing {stem}.*.journal, skipping labour.
    scope: 'since_invoice' (default, invoicing) | 'future' | 'all' (quotes).

    NOTE — behaviour change 2026-07-13: expense (materials) entries previously had
    NO date filtering at all here, unlike labour — every invoice summed the entire
    historical materials total, unconditionally. That was latent double-counting
    (the same material purchase could appear on multiple invoices). Now scoped
    the same way labour already was, using each transaction's own date line."""
    _, labour_total = _parse_labour_entries(journal_key, scope, through)
    expense_dict = {}
    if journal_key:
        from datetime import date as _date
        cutoff  = _last_invoice_cutoff(journal_key) if scope == 'since_invoice' else ''
        include = _scope_predicate(scope, cutoff, str(_date.today()))
        jpath = Path(os.path.expanduser(journal_key))
        for p in sorted(jpath.parent.glob(f'{jpath.stem}-gen.*.journal')):
            token = p.name[len(jpath.stem) + 5:].removesuffix('.journal')  # skip '-gen.'
            if token == 'labour':
                continue
            sub = gross = 0.0
            txn_ok = True
            for line in p.read_text(errors='replace').splitlines():
                m0 = re.match(r'^(\d{4}-\d{2}-\d{2})\s+\S', line)
                if m0:
                    txn_ok = include(m0.group(1)) and not (through and m0.group(1) > through)
                    continue
                if not txn_ok:
                    continue
                m = re.match(r'\s+Expenses:.*\S\s+([\d.]+)\s+CAD', line)
                if m: sub += float(m.group(1))
                m2 = re.match(r'\s+Assets:Bank:\S+\s+-([\d.]+)\s+CAD', line)
                if m2: gross += float(m2.group(1))
            if sub > 0:
                expense_dict[token] = (round(sub, 2), round(gross, 2))
    return round(labour_total, 2), expense_dict


# ── Milestone-grouped invoice/quote sections ────────────────────────────────
# > MILESTONE: Name markers (existing display-only chips on the `timeline`
# codeblock, plugins/nbweb-codeblocks.js) get real $ calculation here for the
# first time. An "opening" marker in this codebase's actual usage — content
# following it, until the next MILESTONE marker or end of scope, belongs to
# it. Shared between api_t_invoice_generate and api_t_quote_generate: whichever
# generator's resolved scope happens to contain MILESTONE markers gets grouped
# per-milestone sections instead of one flat table; a scope with none is
# entirely unaffected (existing flat-table code path, untouched).

def _diary_markers(body: str) -> list:
    """List of {type, ref, line} for every '> TYPE: ref' marker line, in
    document order. Python port of _cbqlMarkerLines
    (plugins/nbweb-codeblocks.js:5315) — the relaxed marker regex (digits/
    underscore allowed after the first letter)."""
    markers = []
    for i, line in enumerate(body.split('\n')):
        m = re.match(r'^> ([A-Z][A-Z0-9_]+):[ \t]*(.*)$', line)
        if m:
            markers.append({'type': m.group(1), 'ref': m.group(2).strip(), 'line': i})
    return markers


def _line_for_date_after(lines: list, cutoff_date: str) -> int:
    """Line index of the first '## YYYY-MM-DD' diary heading dated strictly
    after cutoff_date, scanning the WHOLE body — not bounded by any
    marker's own line position. Returns 0 if cutoff_date is empty (no
    cutoff at all), or len(lines) if nothing in the body is dated after it.

    This exists because a `> INVOICED:`/`> CLOSED:` marker's own LINE
    position is not a safe proxy for "everything after this is new,
    unbilled work" — api_t_invoice_generate appends that marker to the
    very END of the file, while new diary content is always inserted
    *before* the `> TODAY:` marker (NbMain.insertBeforeToday, invariant
    42), near the top. Confirmed live 2026-09-02: a real project with one
    real invoice already generated had its `> INVOICED:` marker on line
    134 of 137 — using that LINE as the since_invoice cutoff left a
    since_invoice scope of two lines containing nothing, so every
    subsequent invoice silently billed $0 regardless of how much new work
    had actually been logged since. This mirrors _last_invoice_cutoff's
    own DATE-based approach (already correct, used by the older flat/
    journal invoicing path) instead of _marker_groups' original
    line-position one."""
    if not cutoff_date:
        return 0
    for i, line in enumerate(lines):
        m = re.match(r'^#{1,6}\s+(\d{4}-\d{2}-\d{2})', line)
        if m and m.group(1) > cutoff_date:
            return i
    return len(lines)


def _milestone_summary(lines: list, start: int, end: int) -> str:
    """Prose immediately following a MILESTONE marker: lines up to (not
    including) the first blank line, heading, code fence, or another marker
    line — whichever comes first."""
    out = []
    for line in lines[start:end]:
        s = line.strip()
        if not s or s.startswith('#') or s.startswith('```') or re.match(r'^> [A-Z][A-Z0-9_]+:', line):
            break
        out.append(line)
    return '\n'.join(out).strip()


# Shared scope vocabulary for quote/invoice preflight+generate — kept in
# one place so the four endpoints validating a `scope` request param can
# never drift out of sync with each other or with _marker_groups' own
# branches.
_VALID_BILLING_SCOPES = ('future', 'all', 'since_invoice', 'since_marker', 'until_marker')
# Invoice is a real, one-way billing action -- 'future' (not-yet-done
# work) and 'all' (re-billing already-invoiced work) are real business-
# logic errors there, not just unusual choices, so its own two endpoints
# validate against this narrower set instead of the full vocabulary quote
# gets to offer as a non-binding preview.
_VALID_INVOICE_SCOPES = ('since_invoice', 'since_marker', 'until_marker')


def _marker_groups(body: str, scope: str, marker_type: str = 'MILESTONE', boundary: str = '') -> 'list | None':
    """Return None if no marker of `marker_type` falls inside the resolved
    scope, else a list of {title, summary, line_start, line_end} in document
    order. ACHIEVEMENT-style (backward) attribution: a marker's own range
    runs SINCE the previous marker of the *same type* (or the scope's own
    start), UP TO AND INCLUDING the marker's own line — not forward to the
    next marker, like a heading. This matches how the diary is actually
    written: you log the work, then drop the marker to stamp what you just
    finished, the same shape `> INVOICED:`/`> CLOSED:` already use (appended
    after the fact, closing out what came before) rather than `> RATE:`
    (which governs what follows). Confirmed against real content
    2026-09-01 (djp:projects/Johnson/Aarons-house.md) — every one of its 14
    `> MILESTONE:` markers sits at the end of the block it names; the
    original forward implementation produced a systematic off-by-one where
    every marker's computed content actually matched the *previous*
    marker's label.

    Filtering to `marker_type` happens before segmenting, so other marker
    types interleaved in the same diary (RATE, INVOICED, or an unrelated
    marker vocabulary like a per-unit `> CABIN: 15`) are simply invisible to
    this pass — grouping by a different marker_type over the same body
    gives an independent, orthogonal partition. A label's own text (e.g. a
    leading "10." in "10. Second Bedroom") is opaque and never parsed —
    sequencing is driven purely by diary line position.

    scope: 'since_invoice' (mirrors _last_invoice_cutoff, but by marker LINE
    not date) | 'future' (after TODAY) | 'all' (whole body) | 'since_marker'/
    'until_marker' (relative to a named marker, identified by `boundary` —
    the exact "TYPE: ref" string the timeline codeblock's own timeframe
    dropdown already uses as its option value, see _timelineScope in
    nbweb-codeblocks.js; no separate identifier scheme invented).
    'until_marker' includes the named marker's own group (everything from
    the body's start up to and including its line — achievement-style, the
    named milestone's own work counts as part of "up to and including
    it"). 'since_marker' excludes it (everything strictly after its line,
    matching since_invoice's own "strictly after" semantics — the named
    milestone is considered already accounted for). Returns None if
    `boundary` doesn't match any real marker in the body."""
    lines   = body.split('\n')
    markers = _diary_markers(body)

    if scope == 'future':
        today_m = next((m for m in markers if m['type'] == 'TODAY'), None)
        if not today_m:
            return None
        scope_start, scope_end = today_m['line'] + 1, len(lines)
    elif scope == 'all':
        scope_start, scope_end = 0, len(lines)
    elif scope in ('since_marker', 'until_marker'):
        boundary_m = next((m for m in markers if f"{m['type']}: {m['ref']}" == boundary), None)
        if not boundary_m:
            return None
        if scope == 'since_marker':
            scope_start, scope_end = boundary_m['line'] + 1, len(lines)
        else:
            scope_start, scope_end = 0, boundary_m['line'] + 1
    else:  # since_invoice
        billing = [m for m in markers if m['type'] in ('INVOICED', 'CLOSED')]
        # A marker with no date cuts nothing off, as in _last_invoice_cutoff
        cutoff_date = next((c for m in reversed(billing) if (c := _marker_cutoff(m['ref']))), '')
        scope_start = _line_for_date_after(lines, cutoff_date)
        # Bounded at TODAY when one exists -- "since_invoice" means
        # already-logged work since the last billing event, for either
        # quote or invoice; a MILESTONE marker sitting in the future/
        # not-yet-done section after TODAY (e.g. under an unchecked
        # checklist item) must never bleed into that computation. Falls
        # back to len(lines) (previous behavior, unchanged) for a diary
        # with no TODAY marker at all.
        today_m     = next((m for m in markers if m['type'] == 'TODAY'), None)
        scope_end   = today_m['line'] if today_m else len(lines)

    typed = [m for m in markers
             if m['type'] == marker_type and scope_start <= m['line'] < scope_end]
    if not typed:
        return None

    groups   = []
    prev_end = scope_start
    for m in typed:
        groups.append({
            'title':      m['ref'],
            'summary':    _milestone_summary(lines, m['line'] + 1, scope_end),
            'line_start': prev_end,
            'line_end':   m['line'],
        })
        prev_end = m['line'] + 1
    return groups


def _milestone_groups(body: str, scope: str) -> 'list | None':
    """Thin MILESTONE-specific wrapper over _marker_groups — the shape the
    two billing call sites (api_t_invoice_generate / api_t_quote_generate)
    actually want; see _marker_groups' own docstring for the real logic."""
    return _marker_groups(body, scope, 'MILESTONE')


def _resolve_diary_source(note_path: Path, meta: dict, body: str) -> tuple:
    """Resolve the note whose body actually holds diary/marker content, for
    quote/invoice generation's marker-grouping. Returns (diary_path,
    diary_body, effective_meta).

    Generate Quote/Invoice's real-world entry point is the *reports* page
    (nbweb-hledger.js's _reportsGenQuote/_reportsGenInvoice both POST
    `note.selector` — whatever note is actually open, which in practice is
    always the reports note, never the diary note directly). A `type:
    reports` note's own body has no `> MILESTONE:` markers or timedot/csv
    blocks at all — those live only in the diary/project note it reports
    on, referenced via its own `source: <filename>` frontmatter field
    (bare, same folder) — and a reports note deliberately doesn't duplicate
    `rate:`/`rate_unit:` in its own frontmatter either. Confirmed live
    2026-09-01: every real Generate Quote click against
    djp:projects/Johnson/Aarons-house-reports.md silently fell back to the
    flat (non-grouped) rendering path because of exactly this — the
    grouping engine itself (invariant 45) was already fully correct. The
    journal-based flat path masked this for months: journal_key resolves
    via folder config (identical regardless of which note in the folder
    was selected) and re-derives its own effective rate from real
    historical journal amounts rather than trusting meta['rate'] at all —
    the marker-grouping path has neither luxury.

    effective_meta merges the diary note's own fields in as a fallback
    layer *underneath* whatever the originally-selected note already has
    (its own explicit values always win) — covers rate/rate_unit missing
    from the reports note without needing every individual field lookup
    below to be rewritten with a third fallback."""
    src = str(meta.get('source') or '').strip()
    if meta.get('type') != 'reports' or not src:
        return note_path, body, meta
    candidate = note_path.parent / src
    if not candidate.is_file():
        return note_path, body, meta
    diary_body = candidate.read_text(errors='replace')
    diary_meta, _ = parse_frontmatter(diary_body)
    return candidate, diary_body, {**diary_meta, **meta}


def _billing_summary_for_scope(diary_body: str, journal_key: str, scope: str,
                                rate: float, rate_unit_abbrev: str, btype: str,
                                default_date: str, marker_type: str = 'MILESTONE',
                                boundary: str = '') -> dict:
    """Labour/materials summary totals for a given scope — prefers the
    achievement-style marker-grouped computation (invariant 45) when the
    diary has real markers of `marker_type` in scope, falling back to the
    older flat/journal-based computation otherwise. This is exactly the
    decision api_t_quote_generate/api_t_invoice_generate already make
    inline when building the real document; used here by their preflight
    siblings so a dialog's preview total can never disagree with what
    generating will actually produce.

    Confirmed live 2026-09-02 that it previously did: preflight always
    used the flat path's real-wall-clock-date filtering only, while
    generate preferred marker-relative line-position grouping for
    'future'/'since_invoice' — two different definitions of the same
    named scope. A 'future' preflight showed $0.00/empty for a project
    with real logged milestone work, while generating that same scope
    produced $1319.10. Returns {labour_total, labour_hours,
    materials_sub, materials_gross, has_milestones}.

    'since_marker'/'until_marker' (added 2026-09-02, see _marker_groups'
    own docstring) have no meaningful flat-path fallback at all — the flat
    path's own _scope_predicate doesn't recognize either name and would
    silently treat them as an unfiltered since_invoice (i.e. "everything",
    a wrong answer for a scope that's supposed to be bounded by a specific
    marker) rather than erroring. Guarded explicitly: a missing/unmatched
    boundary for these two scopes returns an honest zero rather than
    falling through to that wrong computation."""
    lines = diary_body.split('\n')
    milestones = _marker_groups(diary_body, scope, marker_type, boundary)
    if milestones:
        totals = _marker_group_totals(milestones, lines, rate, rate_unit_abbrev, btype, default_date)
        return {
            'labour_total':    round(sum(t['labour_total'] for t in totals), 2),
            'labour_hours':    round(sum(t['hours'] for t in totals), 2),
            'materials_sub':   round(sum(t['materials_sub'] for t in totals), 2),
            'materials_gross': round(sum(t['materials_gross'] for t in totals), 2),
            'has_milestones':  True,
        }
    if scope in ('since_marker', 'until_marker'):
        return {
            'labour_total': 0.0, 'labour_hours': 0.0,
            'materials_sub': 0.0, 'materials_gross': 0.0,
            'has_milestones': False,
        }
    labour_total, expense_dict = _invoice_journal_totals(journal_key, scope)
    entries, _ = _parse_labour_entries(journal_key, scope)
    return {
        'labour_total':    labour_total,
        'labour_hours':    round(sum(e['hours'] for e in entries), 2),
        'materials_sub':   round(sum(v[0] for v in expense_dict.values()), 2),
        'materials_gross': round(sum(v[1] for v in expense_dict.values()), 2),
        'has_milestones':  False,
    }


def _timedot_hours(t: str) -> float:
    """1.5, 1.5h, 90m, or dots (a quarter hour each). Twin: _timedotParseTime (nbweb-codeblocks.js)."""
    m = re.fullmatch(r'(\d+(?:\.\d+)?)([hm]?)', t.strip())
    if m:
        return float(m.group(1)) / (60 if m.group(2) == 'm' else 1)
    return t.count('.') * 0.25


_TIMEDOT_TIME = r'([. ]+|\d+(?:\.\d+)?[hm]?)\s*(?:;\s*(.*))?$'


def _parse_timedot(text: str, fallback_date: str) -> list:
    """Return [(date, hours, comment), ...] from raw timedot block content.

    Twin of _timedotParseLine (nbweb-codeblocks.js), which writes the labour journal: a line
    this one can't read is work milestone billing drops without a word. It missed hours with
    no account ("6; building forms") and 1.5h / 90m until 2026-12-27 (test_timedot_parse.py)."""
    entries  = []
    cur_date = fallback_date
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in ';#*' or s.startswith('//'):
            continue
        m = re.match(r'^(\d{4})[-/](\d{2})[-/](\d{2})\s*$', s)
        if m:
            cur_date = '-'.join(m.groups())
            continue
        m = re.match(r'^.+?\s{2,}' + _TIMEDOT_TIME, s) or re.match(_TIMEDOT_TIME, s)
        hours = _timedot_hours(m.group(1)) if m else 0
        if hours and cur_date:
            entries.append((cur_date, hours, (m.group(2) or '').strip()))
    return entries


def _parse_timedot_slice(text: str, default_date: str, start_rate: float) -> list:
    """Parse '## date' headings + ```timedot blocks + '> RATE:' markers
    directly from a body slice (not the generated journal — this is what lets
    a milestone-bounded slice get its own itemized rows). Returns entries:
    {date, hours, description, rate, amount}.

    RATE-marker tracking mirrors _timedotExtractLabourJournal's sequential
    walk (plugins/nbweb-codeblocks.js:5782) — that JS function is the
    authoritative, already-correct implementation (real invoices' "rate
    change to $X" rows come from it); this is a faithful port for the slice
    case, where there's no pre-generated journal to lean on instead."""
    lines       = text.split('\n')
    cur_rate    = start_rate
    cur_date    = default_date
    entries     = []
    in_block    = False
    block_lines = []
    for line in lines:
        m_rate = re.match(r'^>\s*RATE:\s*([\d.]+)', line)
        if m_rate:
            cur_rate = float(m_rate.group(1))
            continue
        if line.startswith('```timedot'):
            in_block, block_lines = True, []
            continue
        if in_block:
            if line.startswith('```'):
                in_block = False
                for edate, hours, comment in _parse_timedot('\n'.join(block_lines), cur_date):
                    amount = round(hours * cur_rate, 2)
                    entries.append({'date': edate, 'hours': hours, 'description': comment,
                                     'rate': cur_rate, 'amount': amount})
                continue
            block_lines.append(line)
            continue
        m_head = re.match(r'^#{1,6}\s+(\d{4}-\d{2}-\d{2})', line)
        if m_head:
            cur_date = m_head.group(1)
    return entries


def _entry_rate(e: dict, fallback_rate: float) -> float:
    return round(e['amount'] / e['hours'], 2) if e['hours'] else fallback_rate


def _money_or_dash(raw: str) -> str:
    """Format a raw csv-cell string as currency if numeric, else a dash —
    a materials row's Unit Cost column is free text some notebooks leave
    blank, not a value nb-web can guarantee is always parseable."""
    try:
        return f"${float(raw or 0):.2f}"
    except ValueError:
        return raw or '—'


def _fmt_hours(h: float) -> str:
    """6.5, 9.0, 6.75: at least one decimal, never a rounded quarter hour."""
    s = f'{h:.2f}'
    return s[:-1] if s.endswith('0') else s


def _labour_row(e: dict, fallback_rate: float, show_date: bool = True) -> str:
    desc = (e['description'] or '—')[:60]
    prefix = f"{e['date']} | " if show_date else ''
    return f"| {prefix}{desc} | {_fmt_hours(e['hours'])} | ${_entry_rate(e, fallback_rate):.2f} | ${e['amount']:.2f} |"


def _build_labour_table(entries: list, rate_unit_abbrev: str, fallback_rate: float,
                         total_hours: float, total_amount: float, show_date: bool = True) -> tuple:
    """Returns (labour_lines_markdown, current_rate). Shared row-building —
    same "rate change to $X" row logic used by the flat (no-milestone) path
    and, per-slice, by each milestone's own section.

    show_date=False drops the Date column entirely — for a scope='future'
    quote (a projection of not-yet-done work), an entry's "date" is really
    just whichever diary heading it happened to be typed under, not a real
    committed schedule; showing it next to a dollar amount implies a
    precision that doesn't exist yet. scope='since_invoice'/'all' (real,
    already-logged work) keep dates — those are genuine history."""
    rows, prev_rate = [], None
    for e in entries:
        r = _entry_rate(e, fallback_rate)
        if prev_rate is not None and r != prev_rate:
            note = f"rate change to ${r:.2f}/{rate_unit_abbrev}"
            rows.append(f"| | {note} | | | |" if show_date else f"| {note} | | | |")
        rows.append(_labour_row(e, fallback_rate, show_date))
        prev_rate = r
    current_rate = prev_rate if prev_rate is not None else fallback_rate
    if rows:
        lines = '\n'.join(rows)
    else:
        tail = f"Labour | {_fmt_hours(total_hours)} | ${fallback_rate:.2f} | ${total_amount:.2f} |"
        lines = f"| — | {tail}" if show_date else f"| {tail}"
    return lines, current_rate


def _labour_table_header(show_date: bool = True) -> str:
    return ("| Date | Description | Hours | Rate | Amount |\n|---|---|---|---|---|\n" if show_date
            else "| Description | Hours | Rate | Amount |\n|---|---|---|---|\n")


def _csv_block_rows(text: str, token: str, default_date: str) -> dict:
    """Bucket a `csv <token>` block's data rows by nearest-preceding '## date'
    heading within `text`. Returns {date: [raw_row_lines]}. Extracted from the
    original inline loop in api_t_journal_from_csv so both the full-body
    journal-regen endpoint and the milestone-slice renderer share one
    implementation."""
    heading_re = re.compile(r'^#{1,6}\s+(\d{4}-\d{2}-\d{2})', re.MULTILINE)
    headings   = [(m.start(), m.group(1)) for m in heading_re.finditer(text)]
    block_re   = re.compile(r'```csv ' + re.escape(token) + r'\n([\s\S]*?)```')
    rows_by_date = {}
    for m in block_re.finditer(text):
        block_date = default_date
        for pos, d in headings:
            if pos <= m.start():
                block_date = d
            else:
                break
        for line in m.group(1).splitlines():
            s = line.strip()
            if s and s.lower() != 'contents':
                rows_by_date.setdefault(block_date, []).append(line)
    return rows_by_date


def _csv_row_total(row: list) -> float:
    """Line total for one parsed csv row — col[4] if present, else qty×cost
    fallback. Extracted from api_t_journal_from_csv's per-row loop."""
    lt = 0.0
    if len(row) > 4:
        try: lt = float(row[4].replace(',', ''))
        except ValueError: pass
    if not lt:
        nums = []
        for c in row:
            c = c.strip()
            if c and not c.startswith('='):
                try: nums.append(float(c.replace(',', '')))
                except ValueError: pass
        if len(nums) >= 2:
            lt = nums[0]
            for n in nums[1:]: lt *= n
        elif len(nums) == 1:
            lt = nums[0]
    return round(lt, 2)


def _checklist_items_in_text(text: str) -> list:
    """`- [ ]`/`- [x]` checkbox items within `text`, in document order,
    skipping any line inside a fenced code block (a materials/timedot
    block's own content can never be mistaken for a real checklist item).
    Returns [{'checked': bool, 'text': str}, ...]. The one thing pulled
    out of an otherwise-freeform project note's prose for quote/invoice
    display — see _render_milestone_sections."""
    items    = []
    in_fence = False
    for line in text.split('\n'):
        if line.strip().startswith('```'):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r'^\s*-\s*\[([ xX])\]\s*(.+)$', line)
        if m:
            items.append({'checked': m.group(1).lower() == 'x', 'text': m.group(2).strip()})
    return items


def _slice_annotations_in_order(text: str, exclude_marker_type: str) -> list:
    """Checklist items AND other-type marker lines within `text`, combined
    into ONE fence-aware pass so they come back in true document order --
    not two independently-extracted lists concatenated in a fixed bucket
    order. Returns a mix of
    {'kind': 'checklist', 'checked': bool, 'text': str} and
    {'kind': 'marker', 'type': str, 'ref': str} dicts.

    This exists because ordering here is not cosmetic: a marker like
    `> TODAY:` is "in no way special, just a random marker" as far as
    quote placement goes (djp) -- it has to land exactly where it falls
    relative to checklist items, nothing more. The first version of this
    feature extracted checklist items and other markers separately
    (_checklist_items_in_text + a since-removed _other_markers_in_text)
    and rendered checklist-block-then-markers-block unconditionally,
    regardless of which actually came first in the diary -- confirmed live
    against real Aarons-house.md data: a TODAY marker sitting at the very
    TOP of a milestone's slice (right after the previous MILESTONE marker,
    before any of that milestone's own checklist/labour content) rendered
    at the BOTTOM of the section instead, right before the labour table.
    `exclude_marker_type` is the type already doing active grouping
    (MILESTONE) -- its own marker line is the group's heading, not a
    childless annotation within it."""
    items    = []
    in_fence = False
    for line in text.split('\n'):
        if line.strip().startswith('```'):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r'^\s*-\s*\[([ xX])\]\s*(.+)$', line)
        if m:
            items.append({'kind': 'checklist', 'checked': m.group(1).lower() == 'x', 'text': m.group(2).strip()})
            continue
        m = re.match(r'^> ([A-Z][A-Z0-9_]+):[ \t]*(.*)$', line)
        if m and m.group(1) != exclude_marker_type:
            items.append({'kind': 'marker', 'type': m.group(1), 'ref': m.group(2).strip()})
    return items


def _csv_tokens_in_text(text: str) -> list:
    """Distinct csv <token> fence names appearing in text, in first-seen order."""
    seen, tokens = set(), []
    for m in re.finditer(r'```csv\s+(\w[\w/-]*)', text):
        tok = m.group(1)
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def _csv_token_subtotal(text: str, token: str, default_date: str, hst_rate: float = 0.13) -> 'tuple | None':
    """Sum a csv <token> block's rows within `text`. Returns (subtotal, gross)
    or None if the token has no data rows in this text."""
    import csv as _csv, io as _io
    rows_by_date = _csv_block_rows(text, token, default_date)
    total, any_rows = 0.0, False
    for rows in rows_by_date.values():
        reader = _csv.reader(_io.StringIO('\n'.join(rows)))
        for row in reader:
            if not any(c.strip() for c in row):
                continue
            lt = _csv_row_total(row)
            if lt:
                total += lt
                any_rows = True
    if not any_rows:
        return None
    total = round(total, 2)
    return total, round(total * (1 + hst_rate), 2)


def _csv_token_items(text: str, token: str, default_date: str) -> list:
    """Itemized rows for a csv <token> block within `text` -- one dict per
    real line item (skips blank template rows the same way
    _csv_token_subtotal already does when summing): {date, description,
    unit, unit_cost, supplier, total}. Column shape matches
    .lib/materials.csv's own header (Description, Unit, Unit Cost,
    Supplier, Total, extra) -- Total is frequently a spreadsheet-style
    formula string (=B1*C1) rather than a literal number, so
    _csv_row_total is reused rather than trusting column 4 directly."""
    import csv as _csv, io as _io
    rows_by_date = _csv_block_rows(text, token, default_date)
    items = []
    for date in sorted(rows_by_date):
        reader = _csv.reader(_io.StringIO('\n'.join(rows_by_date[date])))
        for row in reader:
            if not any(c.strip() for c in row):
                continue
            total = _csv_row_total(row)
            desc  = row[0].strip() if row else ''
            if not total and not desc:
                continue
            items.append({
                'date':        date,
                'description': desc or '—',
                'unit':        row[1].strip() if len(row) > 1 else '',
                'unit_cost':   row[2].strip() if len(row) > 2 else '',
                'supplier':    row[3].strip() if len(row) > 3 else '',
                'total':       total,
            })
    return items


def _rate_in_effect(lines: list, before_line: int, fallback_rate: float) -> float:
    """The `> RATE:` value actually in effect at document line `before_line`
    -- the last RATE marker anywhere EARLIER in the full diary (not just
    within whatever slice/scope the caller is currently bounded to), or
    `fallback_rate` (the note's own frontmatter `rate:`) if none exists yet.

    A RATE marker is forward-looking and has no expiry -- it stays in effect
    until the next one, however far away that is, and is completely
    independent of where a since_invoice/since_marker scope's own slice
    happens to start. Real bug, found live 2026-09-09
    (djp:projects/Seaman/nathan/nathan.md): once a MILESTONE marker existed
    inside a since_invoice scope, _marker_group_totals started calling
    _parse_timedot_slice per-group with the note's raw base rate as
    start_rate, blind to a `> RATE:` marker that changed the rate weeks
    earlier and was never repeated -- silently under-billing every
    milestone-grouped invoice/quote after that point. See
    test_rate_marker_before_scope_start_still_applies."""
    cur = fallback_rate
    for line in lines[:before_line]:
        m = re.match(r'^>\s*RATE:\s*([\d.]+)', line)
        if m:
            cur = float(m.group(1))
    return cur


def _marker_group_totals(groups: list, lines: list, rate: float, rate_unit_abbrev: str,
                          btype: str, default_date: str, hst_rate: float = 0.13) -> list:
    """Per-group numeric computation shared by _render_milestone_sections
    (markdown, for quote/invoice generation) and api_t_marker_groups (JSON,
    for the timeline codeblock's live grouped view — see nb-web CLAUDE.md
    invariant 47). Returns [{title, summary, entries, hours, labour_total,
    materials: [{token, subtotal, gross, items}], materials_sub,
    materials_gross, total}, ...] in document order. `entries` carries the
    raw per-line labour rows (used to build the markdown table); each
    materials entry's `items` carries the itemized csv rows behind its
    subtotal (see _csv_token_items) — callers that only need the numeric
    summary should drop both before serializing. `checklist` carries the
    group's own `- [ ]`/`- [x]` items (see _checklist_items_in_text) —
    present regardless of whether the group has any real cost data, since
    a not-yet-started milestone's checklist is exactly what's useful to
    show in its place."""
    results = []
    for g in groups:
        slice_text = '\n'.join(lines[g['line_start']:g['line_end']])
        group_rate = _rate_in_effect(lines, g['line_start'], rate)
        entries   = _parse_timedot_slice(slice_text, default_date, group_rate)
        checklist = _checklist_items_in_text(slice_text)
        hours    = round(sum(e['hours'] for e in entries), 2)
        m_labour = round(sum(e['amount'] for e in entries), 2)

        materials, m_sub, m_gross = [], 0.0, 0.0
        for token in _csv_tokens_in_text(slice_text):
            result = _csv_token_subtotal(slice_text, token, default_date, hst_rate)
            if result:
                sub, gross = result
                materials.append({
                    'token': token, 'subtotal': round(sub, 2), 'gross': round(gross, 2),
                    'items': _csv_token_items(slice_text, token, default_date),
                })
                m_sub   += sub
                m_gross += gross

        if btype == 'cash':
            total = round(m_labour + m_gross, 2)
        else:
            pretax = round(m_labour + m_sub, 2)
            total  = round(pretax + round(pretax * hst_rate, 2), 2)

        results.append({
            'title':           g['title'],
            'summary':         g['summary'],
            'entries':         entries,
            'checklist':       checklist,
            'hours':           hours,
            'labour_total':    m_labour,
            'materials':       materials,
            'materials_sub':   round(m_sub, 2),
            'materials_gross': round(m_gross, 2),
            'total':           total,
        })
    return results


def _render_milestone_sections(groups: list, lines: list, rate: float, rate_unit_abbrev: str,
                                btype: str, default_date: str, hst_rate: float = 0.13,
                                show_date: bool = True, marker_type: str = 'MILESTONE',
                                include_other_markers: bool = False) -> tuple:
    """Build markdown for each milestone's own section (heading, summary,
    itemized labour rows, itemized materials table(s), per-milestone
    subtotal). Returns (markdown, labour_total, mat_sub, mat_gross) — the
    last three are GRAND aggregates across all milestones, in the exact
    shape _invoice_journal_totals's callers already expect, so the caller's
    existing cash/t&m total + ledger-block logic is reused unchanged rather
    than duplicated here.

    show_date=False drops the labour table's Date column — see
    _build_labour_table's own docstring for why (meaningless on a
    scope='future' projection).

    include_other_markers=True (quote generation only — invoice leaves this
    off) renders every OTHER marker type (see _slice_annotations_in_order)
    falling within a group's own slice as a childless heading, interleaved
    with checklist items in true diary document order: a bare
    `> TYPE: ref` line with no grouped content of its own, e.g. `> TODAY:`
    or `> INVOICED: ...` landing inside a milestone gives a fuller and
    accurately-positioned picture of what's happening in that timeframe,
    without pretending it's a second grouping axis."""
    totals = _marker_group_totals(groups, lines, rate, rate_unit_abbrev, btype, default_date, hst_rate)
    header = _labour_table_header(show_date)
    sections = []
    grand_labour = grand_mat_sub = grand_mat_gross = 0.0
    for g, t in zip(groups, totals):
        entries  = t['entries']
        hours    = t['hours']
        m_labour = t['labour_total']
        labour_md, _ = _build_labour_table(entries, rate_unit_abbrev, rate, hours, m_labour, show_date)
        m_sub, m_gross = t['materials_sub'], t['materials_gross']

        mat_md = ''
        for m in t['materials']:
            if not m['items']:
                continue
            item_rows = '\n'.join(
                f"| {it['description']} | {it['unit'] or '—'} | {_money_or_dash(it['unit_cost'])} | ${it['total']:.2f} |"
                for it in m['items']
            )
            mat_md += (f"\n**{m['token'].capitalize()}**\n\n"
                       "| Item | Qty | Unit Cost | Total |\n|---|---|---|---|\n" + item_rows + "\n")

        grand_labour    += m_labour
        grand_mat_sub   += m_sub
        grand_mat_gross += m_gross

        if btype == 'cash':
            m_total  = round(m_labour + m_gross, 2)
            sub_line = f"**{g['title']} subtotal: ${m_total:.2f}**"
        else:
            m_pretax = round(m_labour + m_sub, 2)
            m_hst    = round(m_pretax * hst_rate, 2)
            m_total  = round(m_pretax + m_hst, 2)
            sub_line = f"**{g['title']} subtotal: ${m_pretax:.2f} + HST ${m_hst:.2f} = ${m_total:.2f}**"

        section = f"### {g['title']}\n"
        if g['summary']:
            section += f"\n{g['summary']}\n"
        # Checklist items and other-type markers render together, in true
        # diary document order (_slice_annotations_in_order) rather than as
        # two separately-bucketed blocks -- see that function's docstring
        # for the real placement bug this fixes. include_other_markers=False
        # (invoice) keeps using the already-computed t['checklist'] as-is,
        # since there are no markers to interleave it with there.
        if include_other_markers:
            slice_text  = '\n'.join(lines[g['line_start']:g['line_end']])
            annotations = _slice_annotations_in_order(slice_text, marker_type)
        else:
            annotations = [{'kind': 'checklist', **c} for c in t['checklist']]
        if annotations:
            section += '\n' + '\n'.join(
                (f"- [{'x' if a['checked'] else ' '}] {a['text']}" if a['kind'] == 'checklist'
                 else f"> {a['type']}:" + (f" {a['ref']}" if a['ref'] else ''))
                for a in annotations
            ) + '\n'
        # A milestone with no real cost data yet (not started) gets no
        # synthesized "Labour | 0.0 | ... | $0.00" row or "$0.00" subtotal
        # line -- those were fabricated placeholders, not real numbers;
        # the checklist above (if any) is what's actually useful to show
        # in their place. Real Aarons-house.md has 12 of its 14 milestones
        # in exactly this state.
        if entries or t['materials']:
            section += f"\n{header}" + labour_md + "\n"
            if mat_md:
                section += mat_md
            section += f"\n{sub_line}\n"
        sections.append(section)

    markdown = '\n---\n\n'.join(sections)
    return markdown, round(grand_labour, 2), round(grand_mat_sub, 2), round(grand_mat_gross, 2)


def _lookup_contact(client_ref: str, project_str: str) -> str:
    """Build a To: block from a contacts notebook entry.
    Tries contacts/{stem}.md from client_ref first, then the project prefix."""
    def _try(stem):
        p = NB_DIR / 'contacts' / f'{stem}.md'
        if not p.exists():
            return None
        meta, _ = parse_frontmatter(p.read_text(errors='replace'))
        lines = []
        name = str(meta.get('name', '') or '').strip()
        given = str(meta.get('given', '') or '').strip()
        family = str(meta.get('family', '') or '').strip()
        full_name = name or ' '.join(filter(None, [given, family]))
        org = str(meta.get('org', '') or '').strip()
        addr = str(meta.get('address', '') or '').strip()
        if full_name and full_name.lower() != stem.lower():
            lines.append(full_name)
        if org:
            lines.append(org)
        if addr:
            lines.append(addr)
        return '\n'.join(lines) if lines else None

    # Try the contact ref stem
    ref_stem = client_ref.replace('contacts:', '').replace('.md', '').strip()
    result = _try(ref_stem) if ref_stem else None
    if not result:
        # Fall back to the project prefix (e.g. "gbct" from "gbct:nathan")
        proj_prefix = project_str.split(':')[0] if ':' in project_str else project_str
        result = _try(proj_prefix)
    return result or ref_stem or project_str


def _timedot_categories(timedot_path: str, project: str) -> list:
    """Extract unique sub-category labels from a timedot file.
    e.g. 'gbct:nathan:flooring' → 'flooring' (strips project prefix)."""
    if not timedot_path:
        return []
    p = Path(os.path.expanduser(timedot_path))
    if not p.exists():
        return []
    prefix = project.rstrip(':') + ':'
    seen, cats = set(), []
    for line in p.read_text(errors='replace').splitlines():
        line = line.strip()
        if not line or line[0].isdigit() or line.startswith(';'):
            continue
        acct = line.split()[0] if line.split() else ''
        if acct.startswith(prefix):
            sub = acct[len(prefix):]
            if sub and sub not in seen:
                seen.add(sub)
                cats.append(sub)
    return cats


def _find_invoice_template(notebook: str, btype: str) -> 'Path | None':
    """Look for invoice-{btype}.md then invoice.md in notebook then global templates.
    Normalises btype so 't&m' maps to filename 'invoice-tm.md'."""
    slug = btype.replace('&', '').replace(' ', '-').strip('-')
    for name in (f'invoice-{slug}.md', f'invoice-{btype}.md', 'invoice.md'):
        for base in (NB_DIR / notebook / '.templates', NB_DIR / '.templates'):
            p = base / name
            if p.exists():
                return p
    return None


@app.route('/api/t/marker-groups')
def api_t_marker_groups():
    """Read-only JSON marker-grouped $ breakdown -- the same _marker_groups
    + _marker_group_totals engine api_t_quote_generate/api_t_invoice_generate
    use for their markdown output, exposed as data for the `timeline`
    codeblock's live grouped/subtotaled view (see nb-web CLAUDE.md
    invariant 47). No note is written; this never runs billing generation
    itself, just previews what a milestone-scoped quote/invoice would show."""
    selector    = request.args.get('selector', '').strip()
    marker_type = (request.args.get('marker_type', 'MILESTONE').strip() or 'MILESTONE').upper()
    scope       = request.args.get('scope', 'all').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    if scope not in ('since_invoice', 'future', 'all'):
        return jsonify({'error': "scope must be 'since_invoice', 'future', or 'all'"}), 400

    note_path = _resolve_to_nb_path(selector)
    if not note_path or not note_path.exists():
        return jsonify({'error': 'note not found'}), 404

    notebook = _notebook_for_path(note_path)
    meta, body = parse_frontmatter(note_path.read_text(errors='replace'))
    nb_meta = _folder_config(notebook, str(note_path))
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user') or not _can_access(user, meta, nb_meta):
        return jsonify({'error': 'forbidden'}), 403

    rate  = float(meta.get('rate') or nb_meta.get('rate') or 0)
    btype = str(meta.get('billing_type') or nb_meta.get('billing_type') or 't&m').strip()
    rate_unit_abbrev = {'hour': 'hr', 'day': 'day'}.get(
        str(meta.get('rate_unit') or nb_meta.get('rate_unit') or 'hour').strip().lower(), 'hr')
    default_date = str(meta.get('started') or datetime.now().date())

    groups = _marker_groups(body, scope, marker_type)
    if not groups:
        return jsonify({'groups': [], 'grand_total': 0.0, 'btype': btype})

    lines  = body.split('\n')
    totals = _marker_group_totals(groups, lines, rate, rate_unit_abbrev, btype, default_date)
    grand_total = round(sum(t['total'] for t in totals), 2)
    # `entries` is internal (feeds the markdown table builder for quote/
    # invoice) and not useful as a JSON payload for this view.
    out = [{k: v for k, v in t.items() if k != 'entries'} for t in totals]
    return jsonify({'groups': out, 'grand_total': grand_total, 'btype': btype})


def _invoice_draft(diary_body: str, journal_key: str, scope: str, marker_ref: str, through: str,
                   rate: float, rate_unit_abbrev: str, btype: str, default_date: str) -> dict:
    """What an invoice for this scope would bill, for both preflight and generate, so the
    dialog can't show one thing and the document say another.

    `thru` is the last day it covers (the marker records it; '' for since_marker). `problems`
    stop the invoice; `warnings` don't: work it leaves for the next one, or journals that lag
    the diary. Whatever isn't billed must be named: silence is how work went unbilled."""
    import datetime as _dt
    lines    = diary_body.split('\n')
    since    = _last_invoice_cutoff(journal_key)
    today_ln = next((m['line'] for m in _diary_markers(diary_body) if m['type'] == 'TODAY'), len(lines))
    start    = _line_for_date_after(lines, since)
    groups   = _marker_groups(diary_body, scope, 'MILESTONE', marker_ref) or []
    # until_marker reaches back to the start of the diary: never re-bill an invoiced period
    groups   = [{**g, 'line_start': max(g['line_start'], start)} for g in groups if g['line_end'] > start]
    if scope == 'since_invoice':
        end    = _line_for_date_after(lines, through)
        groups = [g for g in groups if g['line_end'] < end]
    problems, warnings, thru, entries, expenses = [], [], through, [], {}

    if groups:
        totals  = _marker_group_totals(groups, lines, rate, rate_unit_abbrev, btype, default_date)
        rows    = [e for t in totals for e in t['entries']]
        labour  = round(sum(t['labour_total'] for t in totals), 2)
        hours   = round(sum(t['hours'] for t in totals), 2)
        mat_sub, mat_gross = (round(sum(t[k] for t in totals), 2) for k in ('materials_sub', 'materials_gross'))
        rest    = groups[-1]['line_end'] + 1
        heads   = [m.group(1) for ln in lines[:rest] if (m := re.match(r'^#{1,6}\s+(\d{4}-\d{2}-\d{2})', ln))]
        thru    = heads[-1] if heads else through
    elif scope in ('since_marker', 'until_marker'):
        # no flat fallback: its date filter knows neither scope (see _billing_summary_for_scope)
        rows, labour, hours, mat_sub, mat_gross, rest = [], 0.0, 0.0, 0.0, 0.0, None
        problems.append('Nothing to bill: this range has no unbilled milestone. '
                        'Set the Timeline to TODAY to bill by date.')
    else:
        labour, expenses = _invoice_journal_totals(journal_key, scope, through)
        entries, _ = _parse_labour_entries(journal_key, scope, through)
        rows      = entries
        hours     = round(sum(e['hours'] for e in rows), 2)
        mat_sub   = round(sum(v[0] for v in expenses.values()), 2)
        mat_gross = round(sum(v[1] for v in expenses.values()), 2)
        rest      = _line_for_date_after(lines, max(through, since))

    def _logged(a, b):
        text = '\n'.join(lines[a:b])
        mats = [_csv_token_subtotal(text, t, default_date) for t in _csv_tokens_in_text(text)]
        return (_parse_timedot_slice(text, default_date, rate), round(sum(m[0] for m in mats if m), 2))

    if scope == 'since_invoice' and through > str(_dt.date.today()):
        problems.append(f'Bill through {through} is in the future.')
    if scope == 'since_invoice' and since and through <= since:
        problems.append(f'Everything to {since} is already invoiced: bill through a later date.')
    elif not problems and not hours and not (mat_sub or mat_gross):
        logged = sum(e['hours'] for e in _logged(start, min(rest, today_ln))[0]) if not groups else 0
        problems.append(f'The diary has {logged:g} h for this period but the journal has none: '
                        'save a timedot block in the diary to build it.' if logged
                        else 'Nothing to bill in this period.')
    if any(e['hours'] and not e['amount'] for e in rows):
        problems.append('Some entries have hours but no dollars: check rate: on the project note, '
                        'then save a timedot block to rebuild the journal.')
    else:
        bad = [e['date'] for e in rows
               if 'journal_rate' in e and abs(e['amount'] - e['hours'] * e['journal_rate']) > 0.011]
        if bad:
            problems.append(f"Hours × rate doesn't match the amount on {', '.join(bad)}.")
    if abs(sum(e['amount'] for e in rows) - labour) > 0.011:
        problems.append("The rows don't add up to the labour total.")

    if rest is not None and scope != 'since_marker' and rest < today_ln:
        left, left_mat = _logged(rest, today_ln)
        what = ([f"{sum(e['hours'] for e in left):g} h"] if left else []) + \
               ([f'${left_mat:.2f} of materials'] if left_mat else [])
        if what:
            warnings.append(f"Not on this invoice: {' and '.join(what)} logged after "
                            f"{'the last milestone' if groups else through}.")
        same = sum(e['hours'] for e in left if e['date'] <= thru)
        if same:
            warnings.append(f'{same:g} h of that is dated {thru} or earlier, so no later invoice would '
                            'pick it up: give it its own date, or move the milestone below it.')
    if scope == 'since_invoice' and not groups and not problems:
        logged = sum(e['hours'] for e in _logged(start, min(rest, today_ln))[0])
        if abs(logged - hours) > 0.011:
            warnings.append(f'The diary has {logged:g} h for this period but the journal has {hours:g} h: '
                            'save a timedot block in the diary to rebuild it.')

    return {'milestones': groups, 'entries': entries, 'expenses': expenses, 'labour_total': labour,
            'labour_hours': hours, 'materials_sub': mat_sub, 'materials_gross': mat_gross,
            'since': since, 'thru': '' if scope == 'since_marker' else thru,
            'problems': problems, 'warnings': warnings}


def _insert_invoiced_marker(text: str, line: str, thru: str) -> str:
    """Put an INVOICED marker after the last day it covers: before the first later diary
    heading, else before > TODAY: (_insert_before_today). The Time and Timeline blocks slice
    at the marker's line, so its place has to agree with its date."""
    lines = text.split('\n')
    at    = _line_for_date_after(lines, thru) if thru else len(lines)
    today = next((i for i, ln in enumerate(lines) if ln.startswith('> TODAY:')), len(lines))
    if at >= today:
        return _insert_before_today(text, line)
    return '\n'.join(lines[:at] + [line, ''] + lines[at:])


def _through_param(raw) -> 'str | None':
    """A `through` date: today when blank, None when it isn't a date."""
    import datetime as _dt
    raw = str(raw or '').strip()
    try:
        return str(_dt.date.fromisoformat(raw)) if raw else str(_dt.date.today())
    except ValueError:
        return None


@app.route('/api/t/invoice/preflight')
def api_t_invoice_preflight():
    import datetime as _dt
    selector   = request.args.get('selector', '').strip()
    # Invoice defaults to (and, for current/future/all Timeline states,
    # always stays pinned to) since_invoice -- a real, one-way billing
    # action shouldn't silently inherit whatever the Timeline happens to
    # be showing for browsing. A specific since_marker/until_marker choice
    # is a deliberate, unambiguous act (not passive inheritance), so those
    # two ARE honored when explicitly requested -- see nbweb-hledger.js's
    # own _reportsGenInvoice for which of the two cases applies.
    scope      = request.args.get('scope', 'since_invoice').strip()
    marker_ref = request.args.get('marker_ref', '').strip()
    if scope not in _VALID_INVOICE_SCOPES:
        return jsonify({'error': f"scope must be one of: {', '.join(_VALID_INVOICE_SCOPES)}"}), 400
    if scope in ('since_marker', 'until_marker') and not marker_ref:
        return jsonify({'error': 'marker_ref required for since_marker/until_marker scope'}), 400
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    through = _through_param(request.args.get('through'))
    if not through:
        return jsonify({'error': 'through must be a date (YYYY-MM-DD)'}), 400
    note_path = _resolve_to_nb_path(selector)
    if not note_path or not note_path.exists():
        return jsonify({'error': 'note not found'}), 404

    meta, body = parse_frontmatter(note_path.read_text(errors='replace'))
    _, diary_body, meta = _resolve_diary_source(note_path, meta, body)
    notebook   = _notebook_for_path(note_path)
    _fcfg      = _folder_config(notebook, str(note_path))
    project    = str(meta.get('project') or _fcfg.get('project') or note_path.stem)
    rate       = float(meta.get('rate') or _fcfg.get('rate') or 0)
    btype      = str(meta.get('billing_type') or _fcfg.get('billing_type') or 't&m').strip()
    client_raw = str(meta.get('client') or _fcfg.get('client') or '').strip()
    client     = client_raw.replace('contacts:', '').replace('.md', '')
    journal_key = str(meta.get('journal') or _fcfg.get('journal') or '').strip()
    rate_unit_abbrev = {'hour': 'hr', 'day': 'day'}.get(
        str(meta.get('rate_unit') or _fcfg.get('rate_unit') or 'hour').strip().lower(), 'hr')
    default_date = str(meta.get('started') or _dt.date.today())

    # the same draft generate builds from, so the dialog can't disagree with the document
    summary = _invoice_draft(diary_body, journal_key, scope, marker_ref, through,
                             rate, rate_unit_abbrev, btype, default_date)
    labour_total = summary['labour_total']
    labour_hours = summary['labour_hours']
    mat_sub      = summary['materials_sub']
    mat_gross    = summary['materials_gross']
    # Blended, not the note's flat rate scalar — so hours × rate always equals
    # the total shown here, even when a > RATE: marker changed the rate mid-period.
    display_rate = round(labour_total / labour_hours, 2) if labour_hours else rate
    # Surfaced so the dialog can show an unambiguous label for a scope
    # that's about to become a real, one-way ledger entry -- e.g. "Billing:
    # everything since 2026-09-01" rather than leaving the cutoff implicit.
    # Empty string means never invoiced (since project start). Only
    # meaningful for scope=since_invoice -- a marker-relative scope's own
    # label is built from marker_ref instead (see the dialog's own JS).
    since_date = summary['since'] if scope == 'since_invoice' else ''

    today = _dt.date.today()
    year  = today.year
    existing = sorted(f.stem for f in (note_path.parent.parent / 'invoices').glob(f'INV-{year}-*.md'))
    # int(), not string-sort order -- 'QUO-2026-9' sorts after 'QUO-2026-10'
    # lexicographically, which would pick the wrong file as "last" past nine.
    # Non-numeric suffixes (e.g. a stray verification artifact like
    # QUO-2026-DEBUG.md sitting in a real folder) are skipped rather than
    # crashing the whole preflight -- confirmed live 2026-09-01, a leftover
    # test file made every subsequent Generate Quote click 500.
    _nums = []
    for _stem in existing:
        try:
            _nums.append(int(_stem.split('-')[-1]))
        except ValueError:
            pass
    next_num = max(_nums) + 1 if _nums else 1

    return jsonify({
        'suggested_num':     f'INV-{year}-{next_num:03d}',
        'date':              str(today),
        'due':               'on receipt' if btype == 'cash' else 'net 30',
        'scope':             scope,
        'marker_ref':        marker_ref,
        'billing_type':      btype,
        'project':           project,
        'client':            client,
        'client_raw':        client_raw,
        'rate':              display_rate,
        'labour_hours':      labour_hours,
        'labour_total':      labour_total,
        'since_date':        since_date,
        'through':           through,
        'thru':              summary['thru'],
        'problems':          summary['problems'],
        'warnings':          summary['warnings'],
        # Per-token breakdown isn't naturally available from the aggregated
        # milestone-grouped summary, and no frontend code reads this field
        # anyway (grepped) -- kept as an empty dict rather than removed, to
        # not silently drop a key any external consumer might expect.
        'expense_totals':    {},
        'materials_subtotal': mat_sub,
        'materials_gross':   mat_gross,
    })


@app.route('/api/t/invoice/generate', methods=['POST'])
def api_t_invoice_generate():
    import datetime as _dt
    HST = 0.13

    data        = request.get_json(silent=True) or {}
    selector    = data.get('selector', '').strip()
    invoice_num = data.get('invoice_num', '').strip()
    inv_date    = data.get('date', str(_dt.date.today()))
    due         = data.get('due', 'on receipt')
    notes       = data.get('notes', '').strip()
    # Defaults to since_invoice (unchanged real-world behavior) -- a
    # since_marker/until_marker choice must be explicit, deliberate, and
    # is the one case invoice DOES follow a Timeline selection for (see
    # api_t_invoice_preflight's own comment on this same split).
    scope       = data.get('scope', 'since_invoice').strip()
    marker_ref  = data.get('marker_ref', '').strip()

    if scope not in _VALID_INVOICE_SCOPES:
        return jsonify({'error': f"scope must be one of: {', '.join(_VALID_INVOICE_SCOPES)}"}), 400
    if scope in ('since_marker', 'until_marker') and not marker_ref:
        return jsonify({'error': 'marker_ref required for since_marker/until_marker scope'}), 400
    if not selector or not invoice_num:
        return jsonify({'error': 'selector and invoice_num required'}), 400
    through = _through_param(data.get('through'))
    if not through:
        return jsonify({'error': 'through must be a date (YYYY-MM-DD)'}), 400

    note_path = _resolve_to_nb_path(selector)
    if not note_path or not note_path.exists():
        return jsonify({'error': 'note not found'}), 404
    blocked = _locked(note_path, note=False)
    if blocked:
        return blocked

    meta, body = parse_frontmatter(note_path.read_text(errors='replace'))
    _, diary_body, meta = _resolve_diary_source(note_path, meta, body)
    notebook   = _notebook_for_path(note_path)
    _fcfg      = _folder_config(notebook, str(note_path))
    project    = str(meta.get('project') or _fcfg.get('project') or note_path.stem)
    rate       = float(meta.get('rate') or _fcfg.get('rate') or 0)
    btype      = str(meta.get('billing_type') or _fcfg.get('billing_type') or 't&m').strip()
    client_raw = str(meta.get('client') or _fcfg.get('client') or '').strip()
    client     = client_raw.replace('contacts:', '').replace('.md', '')
    journal_key = str(meta.get('journal') or _fcfg.get('journal') or '').strip()
    timedot_key = str(meta.get('timedot_file') or _fcfg.get('timedot_file') or '').strip()
    if not timedot_key and journal_key:
        timedot_key = journal_key.replace('.journal', '-gen.timedot')

    rate_unit_abbrev = {'hour': 'hr', 'day': 'day'}.get(
        str(meta.get('rate_unit') or _fcfg.get('rate_unit') or 'hour').strip().lower(), 'hr')
    default_date = str(meta.get('started') or _dt.date.today())
    draft        = _invoice_draft(diary_body, journal_key, scope, marker_ref, through,
                                  rate, rate_unit_abbrev, btype, default_date)
    if draft['problems']:
        return jsonify({'error': ' '.join(draft['problems']), 'problems': draft['problems']}), 422
    _milestones  = draft['milestones']
    entries, expense_dict      = draft['entries'], draft['expenses']
    labour_total, labour_hours = draft['labour_total'], draft['labour_hours']
    mat_sub, mat_gross         = draft['materials_sub'], draft['materials_gross']
    if _milestones:
        milestone_md = _render_milestone_sections(
            _milestones, diary_body.split('\n'), rate, rate_unit_abbrev, btype, default_date)[0]

    # Derive notebook + relative folder
    nb_root     = NB_DIR / notebook
    project_dir = note_path.parent
    rel_folder  = str(project_dir.relative_to(nb_root))
    reports_sel = f'{notebook}:{rel_folder}/{note_path.name}'

    # Contact lookup for To: block
    to_lines   = _lookup_contact(client_raw, project)
    to_block   = '**To:** ' + '  \n'.join(to_lines.splitlines()) if to_lines else f'**To:** {client}'

    # Re: line — project stem + timedot categories
    proj_stem  = project.split(':')[-1] if ':' in project else project
    categories = _timedot_categories(timedot_key, project)
    re_line    = f'project: {proj_stem} ({", ".join(categories)})' if categories else f'project: {proj_stem}'

    # Accounts
    ar_acct     = f'Assets:AR:{project}'
    income_acct = f'Income:Services:Hourly:{project}'
    hst_acct    = 'Liabilities:HST:Collected'
    W = 48  # column width for ledger alignment

    if btype == 'cash':
        # Cash: flat amount invoiced, no HST collected from client.
        # Full amount recorded as income; HST obligation handled at filing time.
        ar_total      = round(labour_total + mat_gross, 2)
        total_income  = ar_total
        total_hst     = 0.0
        hst_comment   = 'cash — HST at filing time'
        total_display = f'**Total: ${ar_total:.2f}** *(cash — no HST collected)*'
        payment_acct  = 'Assets:Cash'
        payment_label = 'cash received'
        ledger_block = f'''; {invoice_num} — {hst_comment}

{inv_date} {invoice_num} — {client} (due)
    {ar_acct:<{W}} {ar_total:.2f} CAD
    {income_acct:<{W}}-{ar_total:.2f} CAD

; ── Record payment when received: ──
; YYYY-MM-DD {invoice_num} — {payment_label}
;     {payment_acct:<{W-4}} {ar_total:.2f} CAD
;     {ar_acct:<{W-4}}-{ar_total:.2f} CAD'''
    else:
        # t&m: HST collected on top of subtotal
        subtotal      = round(labour_total + mat_sub, 2)
        total_hst     = round(subtotal * HST, 2)
        ar_total      = round(subtotal + total_hst, 2)
        total_income  = subtotal
        hst_comment   = f't&m — HST ${total_hst:.2f} collected'
        total_display = f'**Subtotal: ${subtotal:.2f} + HST ${total_hst:.2f} = Total: ${ar_total:.2f}**'
        payment_acct  = 'Assets:Bank:Business:Chequing'
        payment_label = 'payment received'
        ledger_block = f'''; {invoice_num} — {hst_comment}

{inv_date} {invoice_num} — {client} (due)
    {ar_acct:<{W}} {ar_total:.2f} CAD
    {income_acct:<{W}}-{total_income:.2f} CAD
    {hst_acct:<{W}}-{total_hst:.2f} CAD

; ── Record payment when received: ──
; YYYY-MM-DD {invoice_num} — {payment_label}
;     {payment_acct:<{W-4}} {ar_total:.2f} CAD
;     {ar_acct:<{W-4}}-{ar_total:.2f} CAD'''

    # Per-day labour rows. Each row's rate is derived from that entry's own
    # already-correct amount/hours — never the note's single current-rate
    # scalar, which disagrees with older entries whenever a > RATE: marker
    # changed the rate mid-project (see rate-drift finding,
    # claude:nbweb-hledger_plugin_design.md). A "rate change to $X" row is
    # inserted wherever consecutive entries' derived rates differ — the same
    # thing INV-2026-009 did by hand; this makes it automatic
    # (_build_labour_table, shared with the milestone-grouped path below).
    if _milestones:
        labour_lines  = milestone_md
        expense_lines = ''
        current_rate  = rate
    else:
        labour_lines, current_rate = _build_labour_table(
            entries, rate_unit_abbrev, rate, labour_hours, labour_total)
        expense_lines = '\n'.join(
            f"| — | {token.capitalize()} | — | cost | ${gross:.2f} |"
            for token, (_, gross) in expense_dict.items()
        )

    notes_section = f'\n\n**Notes:** {notes}' if notes else ''

    tmpl_path = _find_invoice_template(notebook, btype)
    if tmpl_path:
        content = tmpl_path.read_text(errors='replace')
        for k, v in {
            '{{invoice_num}}':      invoice_num,
            '{{client}}':           client,
            '{{client_raw}}':       client_raw,
            '{{project}}':          project,
            '{{reports_selector}}': reports_sel,
            '{{rate}}':             str(current_rate),
            '{{issued}}':           inv_date,
            '{{due}}':              due,
            '{{labour_lines}}':     labour_lines,
            '{{expense_lines}}':    expense_lines,
            '{{total_line}}':       total_display,
            '{{subtotal}}':         f'{round(labour_total + mat_sub, 2):.2f}',
            '{{hst}}':              f'{total_hst:.2f}',
            '{{ar_total}}':         f'{ar_total:.2f}',
            '{{ledger_block}}':     ledger_block,
            '{{notes_section}}':    notes_section,
            '{{to_block}}':         to_block,
            '{{re_line}}':          re_line,
        }.items():
            content = content.replace(k, v)
    else:
        # Fallback inline content (no template found). Milestone-grouped
        # invoices reuse labour_lines (= milestone_md, its own '### Title'
        # sections) exactly as the template-based branch above does via
        # {{labour_lines}} -- must NOT reconstruct a single "Labour" summary
        # row from labour_hours/labour_total here, which are None whenever
        # _milestones is truthy (same bug shape quote's fallback already
        # guards against via its own header_row/_milestones check).
        notes_md = f'\n**Notes:** {notes}\n' if notes else ''
        if _milestones:
            services_header = ''
            services_body   = labour_lines
        else:
            # No per-row template here, so this stays a single blended line —
            # but blended (not the flat frontmatter rate) so hours × rate
            # still equals the total shown, same fix as preflight.
            display_rate = round(labour_total / labour_hours, 2) if labour_hours else rate
            labour_row = f'| Labour | {_fmt_hours(labour_hours)} h × ${display_rate:.2f} | ${labour_total:.2f} |\n'
            mat_row    = f'| Materials | cost + HST | ${mat_gross:.2f} |\n' if mat_gross > 0 else ''
            services_header = '| Description | Detail | Amount |\n|---|---|---|\n'
            services_body   = f'{labour_row}{mat_row}'
        content = f'''---
title: "{invoice_num} — {client}"
type: invoice
project: {project}
client: "{client_raw}"
reports: "{reports_sel}"
billing_type: {btype}
rate: {current_rate}
issued: "{inv_date}"
due: "{due}"
status: due
invoice_num: {invoice_num}
---
# {invoice_num}

**Issued:** {inv_date} · **Due:** {due}

**Bill to:** {client}

---

## Services

{services_header}{services_body}
{total_display}{notes_md}

---

```ledger
{ledger_block}
```
'''

    inv_filename = f'{invoice_num}.md'
    inv_dir      = project_dir.parent / 'invoices'
    inv_dir.mkdir(exist_ok=True)
    inv_path     = inv_dir / inv_filename
    if inv_path.exists():
        return jsonify({'error': f'{inv_filename} already exists'}), 409

    inv_path.write_text(content)

    # Ensure invoices/.index exists and contains this file
    index_path = inv_dir / '.index'
    existing   = index_path.read_text().splitlines() if index_path.exists() else []
    if inv_filename not in existing:
        with open(index_path, 'a') as f:
            f.write(inv_filename + '\n')

    # inv_dir may have just been created (first invoice for this project) --
    # reconcile the parent folder's own .index so 'invoices' itself becomes a
    # visible entry there, not just a directory the filesystem knows about.
    # Writing straight to inv_dir/.index above never touches
    # project_dir.parent/.index, so a freshly-created invoices/ folder (and
    # every file inside it) stayed invisible to _list_folders_recursive's
    # per-level .index-required walk even though the folder's own index was
    # perfectly correct. Confirmed live 2026-09-01 (djp:projects/Johnson) —
    # see test_quote_invoice_folder_indexing.py.
    _nb_index_reconcile(project_dir.parent)

    # Append invoice marker to project diary — source of truth for billing cutoff.
    # Delete this line from the diary to regenerate the same invoice period.
    jpath      = Path(os.path.expanduser(journal_key))
    diary_path = jpath.parent.parent / f'{jpath.stem}.md'
    extra_files = []
    if diary_path.exists():
        inv_line = f'> INVOICED: {invoice_num}  {inv_date}  ${ar_total:.2f} {btype}'
        if draft['thru']:
            inv_line += f"  thru {draft['thru']}"
        diary_path.write_text(_insert_invoiced_marker(diary_path.read_text(errors='replace'),
                                                      inv_line, draft['thru']))
        extra_files.append(str(diary_path.relative_to(nb_root)))

    rel_in_nb  = inv_path.relative_to(nb_root)
    index_rel  = index_path.relative_to(nb_root)
    parent_idx = (project_dir.parent / '.index').relative_to(nb_root)
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add', str(rel_in_nb), str(index_rel), str(parent_idx)] + extra_files,
                   cwd=str(nb_root), capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', f'[nb] Added: {inv_filename}'],
                   cwd=str(nb_root), capture_output=True, env=env)
    _hledger_cache.clear()

    inv_rel = inv_path.relative_to(nb_root)
    return jsonify({'success': True,
                    'selector': f'{notebook}:{inv_rel}',
                    'path': str(inv_path)})


def _find_quote_template(notebook: str, btype: str) -> 'Path | None':
    """Same lookup shape as _find_invoice_template, for quote-{btype}.md / quote.md."""
    slug = btype.replace('&', '').replace(' ', '-').strip('-')
    for name in (f'quote-{slug}.md', f'quote-{btype}.md', 'quote.md'):
        for base in (NB_DIR / notebook / '.templates', NB_DIR / '.templates'):
            p = base / name
            if p.exists():
                return p
    return None


@app.route('/api/t/quote/preflight')
def api_t_quote_preflight():
    """A quote is a report, not a billing event: no ledger block, no diary
    marker, no accounting implications — just a projection over guesstimated
    future/all-time diary content, calculated with the same tools as invoicing."""
    import datetime as _dt
    selector   = request.args.get('selector', '').strip()
    scope      = request.args.get('scope', 'future').strip()
    # since_marker/until_marker (2026-09-02): a real, named-marker-relative
    # boundary, identified by the exact "TYPE: ref" string the Timeline
    # codeblock's own timeframe dropdown already uses as its option value —
    # see _marker_groups' own docstring. 'since_invoice' (2026-09-01) lets
    # a quote preview "what would I bill right now" without generating a
    # real invoice.
    marker_ref = request.args.get('marker_ref', '').strip()
    if scope not in _VALID_BILLING_SCOPES:
        return jsonify({'error': f"scope must be one of: {', '.join(_VALID_BILLING_SCOPES)}"}), 400
    if scope in ('since_marker', 'until_marker') and not marker_ref:
        return jsonify({'error': 'marker_ref required for since_marker/until_marker scope'}), 400
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    note_path = _resolve_to_nb_path(selector)
    if not note_path or not note_path.exists():
        return jsonify({'error': 'note not found'}), 404

    meta, body = parse_frontmatter(note_path.read_text(errors='replace'))
    _, diary_body, meta = _resolve_diary_source(note_path, meta, body)
    notebook   = _notebook_for_path(note_path)
    _fcfg      = _folder_config(notebook, str(note_path))
    project    = str(meta.get('project') or _fcfg.get('project') or note_path.stem)
    rate       = float(meta.get('rate') or _fcfg.get('rate') or 0)
    btype      = str(meta.get('billing_type') or _fcfg.get('billing_type') or 't&m').strip()
    client_raw = str(meta.get('client') or _fcfg.get('client') or '').strip()
    client     = client_raw.replace('contacts:', '').replace('.md', '')
    journal_key = str(meta.get('journal') or _fcfg.get('journal') or '').strip()
    rate_unit_abbrev = {'hour': 'hr', 'day': 'day'}.get(
        str(meta.get('rate_unit') or _fcfg.get('rate_unit') or 'hour').strip().lower(), 'hr')
    default_date = str(meta.get('started') or _dt.date.today())

    # Same milestone-grouped-first decision api_t_quote_generate itself makes
    # when building the real document -- see _billing_summary_for_scope's own
    # docstring for why this must match generate exactly.
    summary = _billing_summary_for_scope(
        diary_body, journal_key, scope, rate, rate_unit_abbrev, btype, default_date,
        boundary=marker_ref)
    labour_total = summary['labour_total']
    labour_hours = summary['labour_hours']
    mat_sub      = summary['materials_sub']
    mat_gross    = summary['materials_gross']
    # Blended, not the note's flat rate scalar — see the same fix in invoice preflight.
    display_rate = round(labour_total / labour_hours, 2) if labour_hours else rate

    today = _dt.date.today()
    year  = today.year
    existing = sorted(f.stem for f in (note_path.parent.parent / 'quotes').glob(f'QUO-{year}-*.md'))
    # int(), not string-sort order -- 'QUO-2026-9' sorts after 'QUO-2026-10'
    # lexicographically, which would pick the wrong file as "last" past nine.
    # Non-numeric suffixes (e.g. a stray verification artifact like
    # QUO-2026-DEBUG.md sitting in a real folder) are skipped rather than
    # crashing the whole preflight -- confirmed live 2026-09-01, a leftover
    # test file made every subsequent Generate Quote click 500.
    _nums = []
    for _stem in existing:
        try:
            _nums.append(int(_stem.split('-')[-1]))
        except ValueError:
            pass
    next_num = max(_nums) + 1 if _nums else 1

    return jsonify({
        'suggested_num':     f'QUO-{year}-{next_num:03d}',
        'date':              str(today),
        'scope':             scope,
        'marker_ref':        marker_ref,
        'billing_type':      btype,
        'project':           project,
        'client':            client,
        'client_raw':        client_raw,
        'rate':              display_rate,
        'labour_hours':      labour_hours,
        'labour_total':      labour_total,
        # See the same comment in api_t_invoice_preflight -- unused by any
        # frontend code, kept as an empty dict rather than dropped.
        'expense_totals':    {},
        'materials_subtotal': mat_sub,
        'materials_gross':   mat_gross,
        'empty':             labour_hours == 0 and mat_sub == 0,
    })


@app.route('/api/t/quote/generate', methods=['POST'])
def api_t_quote_generate():
    """Writes a type: quote note — a projection, not a transaction. No ledger
    block, no diary marker appended, no AR/Income posted. Guesstimated hours
    and materials come from the same timedot/csv blocks as real entries,
    just dated in the future/all-time scope rather than already-invoiced."""
    from datetime import date as _date
    HST = 0.13

    data       = request.get_json(silent=True) or {}
    selector   = data.get('selector', '').strip()
    quote_num  = data.get('quote_num', '').strip()
    scope      = data.get('scope', 'future').strip()
    q_date     = data.get('date', str(_date.today()))
    valid_until = data.get('valid_until', '').strip()
    notes      = data.get('notes', '').strip()
    # Not yet wired to any UI (MILESTONE is the only real vocabulary in
    # active use), but the grouping engine itself is generic — see
    # _marker_groups, invariant 45 — so the endpoint shouldn't hardcode it.
    marker_type = (data.get('marker_type', 'MILESTONE').strip() or 'MILESTONE').upper()
    # since_marker/until_marker (2026-09-02) -- see _marker_groups' own
    # docstring; identified by the exact "TYPE: ref" string the Timeline
    # codeblock's own timeframe dropdown already uses as its option value.
    marker_ref  = data.get('marker_ref', '').strip()

    if scope not in _VALID_BILLING_SCOPES:
        return jsonify({'error': f"scope must be one of: {', '.join(_VALID_BILLING_SCOPES)}"}), 400
    if scope in ('since_marker', 'until_marker') and not marker_ref:
        return jsonify({'error': 'marker_ref required for since_marker/until_marker scope'}), 400
    if not selector or not quote_num:
        return jsonify({'error': 'selector and quote_num required'}), 400

    note_path = _resolve_to_nb_path(selector)
    if not note_path or not note_path.exists():
        return jsonify({'error': 'note not found'}), 404
    blocked = _locked(note_path, note=False)
    if blocked:
        return blocked

    meta, body = parse_frontmatter(note_path.read_text(errors='replace'))
    _, diary_body, meta = _resolve_diary_source(note_path, meta, body)
    notebook   = _notebook_for_path(note_path)
    _fcfg      = _folder_config(notebook, str(note_path))
    project    = str(meta.get('project') or _fcfg.get('project') or note_path.stem)
    rate       = float(meta.get('rate') or _fcfg.get('rate') or 0)
    btype      = str(meta.get('billing_type') or _fcfg.get('billing_type') or 't&m').strip()
    client_raw = str(meta.get('client') or _fcfg.get('client') or '').strip()
    client     = client_raw.replace('contacts:', '').replace('.md', '')
    journal_key = str(meta.get('journal') or _fcfg.get('journal') or '').strip()
    timedot_key = str(meta.get('timedot_file') or _fcfg.get('timedot_file') or '').strip()
    if not timedot_key and journal_key:
        timedot_key = journal_key.replace('.journal', '-gen.timedot')

    rate_unit_abbrev = {'hour': 'hr', 'day': 'day'}.get(
        str(meta.get('rate_unit') or _fcfg.get('rate_unit') or 'hour').strip().lower(), 'hr')
    default_date = str(meta.get('started') or _date.today())
    _milestones = _marker_groups(diary_body, scope, marker_type, marker_ref)
    # A scope='future' quote is a projection of not-yet-done work -- an
    # entry's "date" there is really just whichever diary heading it
    # happened to be typed under, not a real committed schedule. Dropped
    # entirely rather than shown and risk implying false precision; a real,
    # already-logged scope ('all', invoice's own 'since_invoice', or a
    # marker-relative scope) keeps dates since those are genuine history.
    # See _build_labour_table.
    show_date = scope != 'future'

    if _milestones:
        milestone_md, labour_total, mat_sub, mat_gross = _render_milestone_sections(
            _milestones, diary_body.split('\n'), rate, rate_unit_abbrev, btype, default_date,
            show_date=show_date, marker_type=marker_type, include_other_markers=True)
        entries, labour_hours = None, None
    elif scope in ('since_marker', 'until_marker'):
        # No meaningful flat-path fallback for a marker-relative scope --
        # see _billing_summary_for_scope's own docstring for why falling
        # through to the date-based flat computation here would silently
        # give a WRONG answer (an unfiltered since_invoice) rather than an
        # honest empty result.
        milestone_md, labour_total, mat_sub, mat_gross = '', 0.0, 0.0, 0.0
        entries, labour_hours, expense_dict = [], 0.0, {}
    else:
        labour_total, expense_dict = _invoice_journal_totals(journal_key, scope)
        entries, _ = _parse_labour_entries(journal_key, scope)
        mat_sub   = sum(v[0] for v in expense_dict.values())
        mat_gross = sum(v[1] for v in expense_dict.values())
        labour_hours = round(sum(e['hours'] for e in entries), 2)

    nb_root     = NB_DIR / notebook
    project_dir = note_path.parent
    rel_folder  = str(project_dir.relative_to(nb_root))
    reports_sel = f'{notebook}:{rel_folder}/{note_path.name}'

    to_lines = _lookup_contact(client_raw, project)
    to_block = '**To:** ' + '  \n'.join(to_lines.splitlines()) if to_lines else f'**To:** {client}'

    proj_stem  = project.split(':')[-1] if ':' in project else project
    categories = _timedot_categories(timedot_key, project)
    re_line    = f'project: {proj_stem} ({", ".join(categories)})' if categories else f'project: {proj_stem}'

    if btype == 'cash':
        est_total     = round(labour_total + mat_gross, 2)
        total_display = f'**Estimated Total: ${est_total:.2f}** *(cash — no HST)*'
    else:
        subtotal      = round(labour_total + mat_sub, 2)
        total_hst     = round(subtotal * HST, 2)
        est_total     = round(subtotal + total_hst, 2)
        total_display = f'**Estimated Subtotal: ${subtotal:.2f} + HST ${total_hst:.2f} = Estimated Total: ${est_total:.2f}**'

    # Same rate-drift handling as api_t_invoice_generate — see comment there
    # (_build_labour_table, shared with the milestone-grouped path below).
    if _milestones:
        labour_lines  = milestone_md
        expense_lines = ''
        current_rate  = rate
    else:
        labour_lines, current_rate = _build_labour_table(
            entries, rate_unit_abbrev, rate, labour_hours, labour_total, show_date)
        expense_lines = '\n'.join(
            f"| — | {token.capitalize()} | — | cost | ${gross:.2f} |"
            for token, (_, gross) in expense_dict.items()
        )
    scope_label = {
        'future':        'remaining work (from tomorrow on)',
        'since_invoice': 'work since your last invoice',
        'since_marker':  f'work since {marker_ref}' if marker_ref else 'work since a named marker',
        'until_marker':  f'everything up to and including {marker_ref}' if marker_ref else 'a named marker',
    }.get(scope, 'the whole job, start to finish')
    valid_line  = f' · **Valid until:** {valid_until}' if valid_until else ''
    notes_md    = f'\n**Notes:** {notes}\n' if notes else ''

    tmpl_path = _find_quote_template(notebook, btype)
    if tmpl_path:
        content = tmpl_path.read_text(errors='replace')
        for k, v in {
            '{{quote_num}}':        quote_num,
            '{{client}}':           client,
            '{{client_raw}}':       client_raw,
            '{{project}}':          project,
            '{{reports_selector}}': reports_sel,
            '{{rate}}':             str(current_rate),
            '{{issued}}':           q_date,
            '{{valid_until}}':      valid_until,
            '{{scope}}':            scope,
            '{{scope_label}}':      scope_label,
            '{{labour_lines}}':     labour_lines,
            '{{expense_lines}}':    expense_lines,
            '{{total_line}}':       total_display,
            '{{notes_section}}':    notes_md,
            '{{to_block}}':         to_block,
            '{{re_line}}':          re_line,
        }.items():
            content = content.replace(k, v)
    else:
        mat_row = f'| Materials (est.) | cost + HST | ${mat_gross:.2f} |\n' if mat_gross > 0 else ''
        # Milestone sections each carry their own '### title' + table header
        # (_render_milestone_sections) — the flat header below only applies
        # to the single-table (no-milestone) case.
        header_row = '' if _milestones else _labour_table_header(show_date)
        content = f'''---
title: "{quote_num} — {client}"
type: quote
project: {project}
client: "{client_raw}"
reports: "{reports_sel}"
billing_type: {btype}
rate: {current_rate}
scope: {scope}
issued: "{q_date}"
valid_until: "{valid_until}"
status: draft
quote_num: {quote_num}
---
# {quote_num}

**Estimate** — a projection over {scope_label}, calculated with the same tools as
invoicing but not a billing event: no ledger entries, no accounts affected.
Actual amounts are determined when the work is done and invoiced separately.

**Issued:** {q_date}{valid_line}

{to_block}

**Re:** {re_line}

---

## Estimated services

{header_row}{labour_lines}
{expense_lines}

{total_display}{notes_md}
'''

    quo_filename = f'{quote_num}.md'
    quo_dir      = project_dir.parent / 'quotes'
    quo_dir.mkdir(exist_ok=True)
    quo_path     = quo_dir / quo_filename
    if quo_path.exists():
        return jsonify({'error': f'{quo_filename} already exists'}), 409

    quo_path.write_text(content)

    index_path = quo_dir / '.index'
    existing   = index_path.read_text().splitlines() if index_path.exists() else []
    if quo_filename not in existing:
        with open(index_path, 'a') as f:
            f.write(quo_filename + '\n')

    # quo_dir may have just been created (first quote for this project) --
    # reconcile the parent folder's own .index so 'quotes' itself becomes a
    # visible entry there, not just a directory the filesystem knows about.
    # Writing straight to quo_dir/.index above never touches
    # project_dir.parent/.index, so a freshly-created quotes/ folder (and
    # every file inside it) stayed invisible to _list_folders_recursive's
    # per-level .index-required walk even though the folder's own index was
    # perfectly correct. Confirmed live 2026-09-01 (djp:projects/Johnson) —
    # see test_quote_invoice_folder_indexing.py.
    _nb_index_reconcile(project_dir.parent)

    rel_in_nb  = quo_path.relative_to(nb_root)
    index_rel  = index_path.relative_to(nb_root)
    parent_idx = (project_dir.parent / '.index').relative_to(nb_root)
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add', str(rel_in_nb), str(index_rel), str(parent_idx)],
                   cwd=str(nb_root), capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', f'[nb] Added: {quo_filename}'],
                   cwd=str(nb_root), capture_output=True, env=env)

    quo_rel = quo_path.relative_to(nb_root)
    return jsonify({'success': True,
                    'selector': f'{notebook}:{quo_rel}',
                    'path': str(quo_path)})


# Named permission groups for a claude_code terminal launch -- checkbox
# labels in the claude_ask barblock, not raw --allowedTools syntax, so the
# person picking a scope doesn't need to know Claude Code's own pattern
# grammar. 'push' deliberately excluded from any bundling with 'commit' --
# matches the "hard to reverse, affects shared state" caution elsewhere in
# this codebase; an agent shouldn't get that by default alongside commit.
_CLAUDE_PERMISSION_SCOPES = {
    'edit':   ['Read(**)', 'Edit(**)', 'Write(**)'],
    'commit': ['Bash(git status:*)', 'Bash(git diff:*)', 'Bash(git add:*)', 'Bash(git commit:*)'],
    'push':   ['Bash(git push:*)'],
}

# Circuit-breaker ceilings for _stream_claude_ask -- module-level so the
# pre-flight config modal's spend/limits display (api_claude_session_cost)
# can surface the same numbers rather than a second hardcoded copy that
# could drift. A blunt safety net, not a calibrated budget system -- see
# _stream_claude_ask's own comment for how these were picked.
_CLAUDE_MAX_TURNS      = 100
_CLAUDE_MAX_NEW_TOKENS = 400_000


def _claude_permission_flags(selector):
    """Extra argv for a claude --resume launch, structurally enforcing the
    scope set via the checkbox row next to Ask (claude_permissions: FM
    field) -- not trusting whatever wrote the command string, model or
    human, to have included the right safety flags itself. Resolved fresh
    from the note's current FM at spawn time, so a checkbox change takes
    effect on the next launch without needing to touch an already-running
    session. No scope set anywhere -> dontAsk with an empty allow-list,
    which denies everything beyond the built-in read-only set rather than
    silently falling back to unrestricted access.
    """
    scopes = []
    if selector:
        fpath = _resolve_to_nb_path(selector)
        if fpath and fpath.is_file():
            try:
                raw = fpath.read_text(errors='replace')
                meta, _ = parse_frontmatter(raw)
                scopes = [s.strip() for s in str(meta.get('claude_permissions', '') or '').split(',') if s.strip()]
            except OSError:
                pass
    allowed = [pattern for scope in scopes for pattern in _CLAUDE_PERMISSION_SCOPES.get(scope, [])]
    flags = ['--permission-mode', 'dontAsk']
    if allowed:
        flags += ['--allowedTools'] + allowed
    return flags


@app.route('/api/version')
def api_version():
    return jsonify({'started': _STARTED_AT, 'rev': _GIT_REV})


@sock.route('/ws/pty')
def ws_pty(ws):
    """WebSocket PTY: open a shell in the browser terminal panel."""
    import pty, select, fcntl, termios, struct

    # Reject cross-origin connections (CSRF guard). Same-origin check
    # against the actual Host this request arrived on -- not a hardcoded
    # localhost allowlist, which broke real, legitimate access over
    # Tailscale (confirmed real: a phone reaching nb-web via its Tailscale
    # hostname/IP got an immediate "connection rejected" close on this
    # endpoint specifically, while /ws/claude-ask -- which has no such
    # guard -- already worked fine from the same phone). A genuine
    # cross-origin attempt (some other page's script opening this socket)
    # sends that page's own origin, which will never match request.host
    # regardless of what host nb-web itself is reached through.
    # Browsers always send Origin on a WebSocket handshake, so a missing
    # one isn't a browser on this page.
    from urllib.parse import urlparse
    origin = request.environ.get('HTTP_ORIGIN', '')
    if not origin or urlparse(origin).netloc != request.host:
        ws.send('\r\n[pty] Connection rejected: cross-origin request\r\n')
        return

    # A shell reads every notebook, every account's password hash and
    # ~/dev, so anything below tech that could open one effectively was
    # tech. (tech already bypasses a notebooks: scope everywhere else.)
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'tech'):
        ws.send('\r\n[pty] The terminal needs a tech-level account.\r\n')
        return

    first = ws.receive(timeout=10)
    if not first:
        return
    try:
        payload  = json.loads(first)
        cwd_str  = payload.get('cwd',  '').strip()
        selector = payload.get('selector', '').strip()   # "this note" cwd resolution
        cmd_str  = payload.get('cmd',  '').strip()   # direct spawn — no shell wrapper
        init_str = payload.get('init', '').strip()   # shell mode — typed into shell
        # Explicit flag, not inferred from init_str being empty -- init_str
        # is non-empty for a bare terminal open too whenever the user has a
        # configured default startup command, so "is init_str empty" can't
        # tell a generic terminal apart from a specific one-off launch.
        persist  = bool(payload.get('persist', False))
        cols     = int(payload.get('cols', 80))
        rows     = int(payload.get('rows', 24))
    except Exception:
        cwd_str = selector = cmd_str = init_str = ''
        persist = False
        cols, rows = 80, 24

    # "This note" resolution -- same cwd double-duty trick as /api/claude/ask:
    # a block that doesn't ask for an explicit cwd runs in its own note's
    # notebook dir, so CLAUDE.md/.rules auto-load for free. Explicit cwd
    # (from the codeblock body itself, e.g. --cwd or a leading `cd`) wins.
    if not cwd_str and ':' in selector:
        candidate = NB_DIR / selector.split(':')[0]
        if candidate.is_dir():
            cwd_str = str(candidate)

    cwd = None
    if cwd_str:
        p = Path(cwd_str).expanduser()
        cwd = str(p) if p.is_dir() else None

    master_fd, slave_fd = pty.openpty()
    winsize = struct.pack('HHHH', rows, cols, 0, 0)
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)

    def _preexec():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    if cmd_str:
        # Direct spawn: run the command itself as the PTY process (no shell, no race)
        try:
            args = shlex.split(cmd_str)
            # Expand ~ in the first path-like argument
            args = [os.path.expanduser(a) for a in args]
        except ValueError:
            args = cmd_str.split()

        # A claude --resume launch always gets a structurally-enforced
        # permission scope, regardless of what the command string itself
        # says -- this can't be skipped or forgotten by whatever wrote it.
        # '--permission-mode not in args' guard means an explicit override
        # already present in the codeblock body is never silently doubled.
        is_claude_resume = args and args[0] == 'claude' and '--resume' in args
        if is_claude_resume and '--permission-mode' not in args:
            args += _claude_permission_flags(selector)

        # Wrap in a named tmux session, keyed to the resumed session id --
        # 'new-session -A' attaches if that session already exists, else
        # creates it. This is what actually solves "navigating away kills
        # the session": the claude process runs as a child of the tmux
        # *server* (a persistent daemon), not of this websocket's own
        # subprocess, so it keeps running with zero client attached --
        # confirmed directly (a real backgrounded tmux session kept
        # producing output for 6+ seconds with nothing ever attached to
        # it), not assumed from tmux's reputation. Navigating back just
        # re-attaches to the same live process, full scrollback intact,
        # instead of cold-starting claude again.
        if is_claude_resume and shutil.which('tmux'):
            resume_idx = args.index('--resume')
            session_id = args[resume_idx + 1] if resume_idx + 1 < len(args) else ''
            tmux_name = 'claude-' + re.sub(r'[^a-zA-Z0-9_-]', '', session_id)
            if tmux_name != 'claude-':
                args = ['tmux', 'new-session', '-A', '-s', tmux_name] + args
        try:
            proc = subprocess.Popen(
                args,
                stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                close_fds=True, cwd=cwd,
                env={**os.environ, 'TERM': 'xterm-256color'},
                preexec_fn=_preexec,
            )
        except Exception as e:
            os.close(master_fd); os.close(slave_fd)
            ws.send(f'\r\n[pty] Failed to start {args[0]!r}: {e}\r\n')
            return
    else:
        # Shell mode: spawn a shell and optionally type an init command into it.
        #
        # A generic open (persist:true from the frontend -- the Menu
        # "Terminal" item / 'T' shortcut / a bare NbTerminal.open() call,
        # no specific command requested) is wrapped in a stable, well-known
        # tmux session so it persists across disconnects: confirmed real
        # 2026-07-12, a mobile connection over Tailscale drops the
        # websocket far more readily than a stable desktop one, and
        # without this a dropped shell-mode session was just gone -- no
        # tmux wrapping existed for this path at all, unlike the
        # claude_code:/cmd_str branch above. Same 'new-session -A'
        # attach-or-create tmux already uses there.
        #
        # A launch with a specific command (a codeblock's `term:` open,
        # NbTerminal.run(cmd) -- persist:false) deliberately stays a plain
        # one-off shell, unwrapped -- it's a purpose-built launch for one
        # task, not "the" persistent terminal, and sharing one tmux name
        # across both would let one collide with the other's input
        # mid-command. Deliberately keyed off the explicit persist flag,
        # not "is init_str empty" -- init_str is also non-empty for a
        # bare open whenever the user has a configured default startup
        # command, so that alone can't tell the two cases apart.
        shell_bin = os.environ.get('SHELL') or shutil.which('bash') or 'sh'
        args = [shell_bin]
        if persist and shutil.which('tmux'):
            args = ['tmux', 'new-session', '-A', '-s', 'nb-web-shell', shell_bin]
        try:
            proc = subprocess.Popen(
                args,
                stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                close_fds=True, cwd=cwd,
                env={**os.environ, 'TERM': 'xterm-256color'},
                preexec_fn=_preexec,
            )
        except Exception as e:
            os.close(master_fd); os.close(slave_fd)
            ws.send(f'\r\n[pty] Failed to start shell: {e}\r\n')
            return
        if init_str:
            time.sleep(0.15)
            for line in init_str.splitlines():
                line = line.strip()
                if line:
                    os.write(master_fd, (line + '\n').encode())
                    time.sleep(0.05)

    os.close(slave_fd)
    try:
        while True:
            r, _, _ = select.select([master_fd], [], [], 0.05)
            if r:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                ws.send(data.decode('utf-8', errors='replace'))
            try:
                inp = ws.receive(timeout=0)
                if inp:
                    if inp.startswith('\x00resize:'):
                        # Resize message: \x00resize:cols,rows
                        try:
                            c, r2 = inp[8:].split(',')
                            ws2 = struct.pack('HHHH', int(r2), int(c), 0, 0)
                            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, ws2)
                        except Exception:
                            pass
                    else:
                        os.write(master_fd, inp.encode('utf-8'))
            except Exception:
                pass
            if proc.poll() is not None:
                try:
                    while True:
                        r2, _, _ = select.select([master_fd], [], [], 0.1)
                        if not r2:
                            break
                        data = os.read(master_fd, 4096)
                        if data:
                            ws.send(data.decode('utf-8', errors='replace'))
                except OSError:
                    pass
                break
    finally:
        try: os.close(master_fd)
        except OSError: pass
        proc.wait()


@app.route('/api/notebooks')
def api_notebooks():
    r = run_nb('notebooks', '--names', '--unarchived', '--global')
    # nb highlights the CURRENT notebook's name with ANSI color/underline
    # codes -- NO_COLOR=1 (run_nb()'s env) does not suppress this, or any of
    # nb's own coloring; see run_nb()'s own docstring. Strip it here or the
    # escape codes ride straight through into the notebook-switcher dropdown.
    names = [n for n in strip_ansi(r['stdout']).splitlines() if n.strip()]
    current_nb = 'home'
    try:
        cur_path = NB_DIR / '.current'
        if cur_path.exists():
            current_nb = cur_path.read_text().strip() or 'home'
    except Exception:
        pass
    user = session.get('user', {})
    user_level = user.get('level', '')
    names = [n for n in names
             if _can_access(user, {}, _notebook_config(n)) and _notebook_in_scope(user, n)]
    notebook_prefs = _effective_notebook_prefs(names, _load_settings().get('notebook_prefs', {}))
    if _level_gte(user_level, 'admin'):
        names += [d for d in DOTFOLDERS if (NB_DIR / d).is_dir() and _notebook_in_scope(user, d)]
    return jsonify({'notebooks': names, 'current_notebook': current_nb,
                    'notebook_prefs': notebook_prefs})


_LIST_SORTS = ('default', 'az', 'za', 'newest', 'oldest')   # main.js _getSortedNotes


def _effective_notebook_prefs(names, stored):
    """Per-notebook list prefs: this machine's saved prefs, plus each notebook's own
    dotfile `sort:` as its default sort, so the default travels with the notebook.
    A saved sort wins, except 'default' (the Notebooks page saves the field on every
    save, so it isn't a real choice). `sort: title` means 'az'."""
    prefs = {nb: dict(p) for nb, p in stored.items()}
    for nb in names:
        sort = str(_notebook_config(nb).get('sort') or '').strip().lower()
        sort = {'title': 'az'}.get(sort, sort)
        if sort not in _LIST_SORTS:
            continue
        p = prefs.setdefault(nb, {})
        if p.get('default_sort', 'default') == 'default':
            p['default_sort'] = sort
    return prefs


def _list_folders_recursive(base, rel=''):
    """Return sorted list of relative folder paths (with .index) under base."""
    result = []
    try:
        children = sorted(base.iterdir(), key=lambda p: p.name)
    except PermissionError:
        return result
    for p in children:
        if p.is_dir() and not p.name.startswith('.') and (p / '.index').exists():
            path = f'{rel}/{p.name}' if rel else p.name
            result.append(path)
            result.extend(_list_folders_recursive(p, path))
    return result


@app.route('/api/folders')
def api_folders():
    notebook = request.args.get('notebook', 'home')
    nb_path  = nb_dir_for(notebook)
    folders  = _list_folders_recursive(nb_path) if nb_path.exists() else []
    return jsonify({'folders': folders})


# ---------------------------------------------------------------------------
# API: Notes list
# ---------------------------------------------------------------------------

@app.route('/api/notes')
def api_notes():
    notebook = request.args.get('notebook', 'home')
    folder   = request.args.get('folder', '')
    query    = request.args.get('q', '').strip()
    limit    = int(request.args.get('limit', 200))
    if _is_dot_notebook(notebook):
        user = session.get('user', {})
        if not _level_gte(user.get('level', ''), _dot_level(notebook)):
            return jsonify({'error': 'forbidden'}), 403
        return _list_dotfolder_notes(notebook, limit)

    if notebook != '_all' and not _safe_notebook(notebook):
        return jsonify({'error': 'invalid notebook'}), 400

    tags = request.args.get('tags', '').strip() or None
    if query:
        nb_arg = '' if notebook == '_all' else notebook
        return _search_notes(nb_arg, folder, query, limit, tags=tags)
    if tags:
        # Tags-only filter: use grep instead of nb search (much faster)
        nb_arg = '' if notebook == '_all' else notebook
        return _grep_tag_notes(nb_arg, tags, limit)
    if notebook == '_all':
        return _list_all_notes(limit)
    return _list_notes(notebook, folder, limit)


def _fm_compare(a, b, op) -> bool:
    """a <op> b for fm's '>'/'<' filter ops. Tries numeric comparison first
    (seq, wordcount, budget, or any other numeric FM field); falls back to
    string comparison, which is correct for ISO dates (mtime: YYYY-MM-DD) since
    lexicographic order matches chronological order for that format.
    A number in the filter only matches numbers: `budget:>5000` used to match
    `budget: TBD`, compared as text (2026-10-13, test_fm_query_lang.py)."""
    try:
        b_val = float(b)
    except (TypeError, ValueError):
        a_val, b_val = str(a), str(b)
    else:
        try:
            a_val = float(a)
        except (TypeError, ValueError):
            return False
    return a_val > b_val if op == '>' else a_val < b_val


# project:legal catches legal and legal.<anything>, as taskwarrior's project: filter does, but
# stops at a dot (legalese isn't legal's). Only these fields; the rest match exactly (djp 2026-11-04).
_FM_FAMILY_FIELDS = frozenset({'project', 'tw_project'})


def _fm_value_is(field: str, v, want) -> bool:
    """v equals want (case ignored); for a project field, v may also sit under want."""
    v, want = str(v).lower(), str(want).lower()
    return v == want or (field in _FM_FAMILY_FIELDS and bool(want) and v.startswith(want + '.'))


def _fm_eval_one(meta: dict, field: str, op: str, value) -> bool:
    """Evaluate one filter condition against meta, ignoring negation — whether
    the note satisfies this condition before any '-' prefix is applied.
    A list field (tags: [a, b]) matches if any item does; before 2026-10-13 it
    was compared as the text "['a', 'b']" and never matched."""
    if op == 'exists':
        return field in meta
    v = meta.get(field)
    if isinstance(v, list):
        if op == 'empty':
            return not any(str(x).strip() for x in v)
        return any(_fm_eval_one({field: x}, field, op, value) for x in v)
    if op == 'empty':
        return v is None or not str(v).strip()
    if op == 'anyof':
        v = meta.get(field)
        if v is None:
            return False
        return any(_fm_value_is(field, v, x) for x in value)
    if op in ('>', '<'):
        v = meta.get(field)
        if v is None:
            return False
        return _fm_compare(str(v), str(value), op)
    # eq
    v = meta.get(field)
    if v is None:
        return False
    return _fm_value_is(field, v, value)


def _front_matches(meta: dict, filters: list) -> bool:
    """Return True if note meta satisfies all frontmatter filter conditions.

    A negated filter ('neg': True, from a leading '-' on the token, e.g.
    "-type:cut") inverts the underlying condition — including the missing-field
    case: "-type:cut" matches a note with no type field at all just as readily
    as one with type: something-else, since it certainly isn't type: cut.
    """
    for f in filters:
        field   = f.get('field', '')
        op      = f.get('op', 'eq')
        value   = f.get('value', '')
        neg     = bool(f.get('neg'))
        matched = _fm_eval_one(meta, field, op, value)
        if matched == neg:
            return False
    return True


@app.route('/api/fm/keys')
def api_fm_keys():
    """Aggregate FM keys across a notebook.

    notebook: notebook name
    keys:     optional repeated param — if present, only include these keys
    Returns {keys: {name: {count, count_empty, samples[]}}}
    """
    # Until 2026-10-13 `notebook` went straight into a path with no access check: any logged-in
    # account could list .users (password_hash samples), walk outside ~/.nb with '..', or read
    # any admin-only notebook's keys and values (nb-web-tests/test_fm_access.py). Now it sees
    # what /api/front-query would show it: real notebooks in its scope, notes it can open.
    user      = session.get('user', {})
    notebook  = request.args.get('notebook', '').strip()
    scope_set = set(request.args.getlist('keys')) or None
    if notebook:
        if not _safe_notebook(notebook):
            return jsonify({'error': 'invalid notebook'}), 400
        if not nb_dir_for(notebook).is_dir():
            return jsonify({'error': 'notebook not found'}), 404
        if not _notebook_in_scope(user, notebook):
            return jsonify({'error': 'forbidden: notebook not in your account scope'}), 403
        notebooks = [notebook]
    else:
        notebooks = [d.name for d in sorted(NB_DIR.iterdir())
                     if d.is_dir() and not d.name.startswith('.') and _notebook_in_scope(user, d.name)]

    def _walk():
        for nb in notebooks:
            for root, dirs, files in os.walk(nb_dir_for(nb)):
                dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
                yield nb, Path(root), files

    key_data = {}
    for nb, root, files in _walk():
        cfg = _folder_config(nb, root)
        for fname in files:
            # dotfiles are config and bookkeeping, not notes (invariant 24)
            if not fname.endswith('.md') or fname.startswith('.'):
                continue
            try:
                meta, _ = parse_frontmatter((root / fname).read_text(errors='replace'))
            except Exception:
                continue
            if not _can_access(user, meta, cfg):
                continue
            for k, v in meta.items():
                if scope_set and k not in scope_set:
                    continue
                entry = key_data.setdefault(k, {'count': 0, 'count_empty': 0, 'samples': []})
                entry['count'] += 1
                sv = str(v).strip() if v is not None else ''
                if not sv:
                    entry['count_empty'] += 1
                elif sv not in entry['samples'] and len(entry['samples']) < 4:
                    entry['samples'].append(sv)

    return jsonify({'keys': key_data})


def _run_front_query(user, nb_list_in, folder_list_in, filters, limit=500):
    """Shared scan for frontmatter queries — used by /api/front-query (the fm
    codeblock) and the 'fm' inline-query provider. Returns (results, error);
    error is a (message, status) pair on failure, results is a list on success.

    nb_list_in:     notebook names; empty list = search all notebooks.
    folder_list_in: folder paths, same order/length as nb_list_in; '' (or a
                     missing/short entry) = no folder scope for that notebook
                     (whole notebook, recursive).
    filters:        list of {field, op, value} dicts — op is 'eq'|'exists'|'empty'.
    """
    limit = min(limit, 500)

    if nb_list_in:
        nb_list = [n.strip() for n in nb_list_in if n.strip()]
        for nb in nb_list:
            # .lib is the one dotfolder exempted from _safe_notebook's blanket
            # leading-dot rejection, deliberately scoped here only (not a change
            # to _safe_notebook itself, which 19 other call sites rely on for
            # real notebook validation — create/wire/delete/sync/etc.). Safe
            # specifically because _scan_file applies _lib_file_accessible()
            # below, the same filename-suffix gate api_note's .lib: selector
            # handling already enforces — an fm query can't see anything a
            # direct fetch wouldn't already show this user.
            if nb == '.lib':
                continue
            if not _safe_notebook(nb):
                return None, (f'invalid notebook: {nb}', 400)
            # notebooks= is plural, so _notebook_scope_check never sees it (invariant 13)
            if not _notebook_in_scope(user, nb):
                return None, ('forbidden: notebook not in your account scope', 403)
        # folders is positionally aligned with nb_list — '' entries are fine and
        # common (a scope token with no folder qualifier); pad defensively so a
        # length mismatch can't ever raise instead of just meaning "no folder".
        folder_list = list(folder_list_in) + [''] * (len(nb_list) - len(folder_list_in))
        nb_folders = dict(zip(nb_list, folder_list))
        for nb, folder in nb_folders.items():
            if not folder:
                continue
            try:
                resolved = (nb_dir_for(nb) / folder).resolve()
                resolved.relative_to(nb_dir_for(nb).resolve())
            except (ValueError, OSError):
                return None, (f'invalid folder: {folder}', 400)
    else:
        nb_list    = [d.name for d in sorted(NB_DIR.iterdir())
                      if d.is_dir() and not d.name.startswith('.') and _notebook_in_scope(user, d.name)]
        nb_folders = {}

    def _scan_file(fpath, selector, notebook=None, nb_cfg=None):
        itype = classify(fpath.name, notebook)
        if itype in BINARY_TYPES:
            return None
        # .lib has no per-notebook access: cascade of its own (no .lib/.lib.md
        # config) -- its real gate is the filename-suffix convention, checked
        # here explicitly since the generic _can_access below wouldn't catch it
        # (most .lib files carry no access: FM at all and would otherwise fall
        # through to the global default).
        if notebook == '.lib' and not _lib_file_accessible(user, fpath.name):
            return None
        try:
            raw = fpath.read_text(errors='replace')
        except OSError:
            return None
        meta, body = parse_frontmatter(raw)
        # Destination check — same floor /api/note already enforces per-note. Was
        # missing entirely before 2026-08-04: any authenticated session (any level)
        # could read frontmatter from any notebook regardless of its configured
        # access:, including office/admin-gated ones. nb_cfg is None only for the
        # root-dotfiles branch below, which has its own admin gate instead.
        # Checked against real meta only — before pseudo-fields are added below,
        # so a synthetic field can never influence an access decision.
        if nb_cfg is not None and not _can_access(user, meta, nb_cfg):
            return None
        # Pseudo-fields: computed metadata, not stored in YAML, queryable/filterable/
        # groupable with the exact same field:value grammar as real frontmatter (the
        # fm query language plan's unifying idea — one namespace, no second syntax).
        # Always overrides a same-named real FM field: an actual note setting e.g.
        # "wordcount:" itself would be a naming collision to avoid, not something
        # that should silently shadow the computed metric.
        try:
            mtime_str = datetime.fromtimestamp(fpath.stat().st_mtime).strftime('%Y-%m-%d')
        except OSError:
            mtime_str = ''
        meta = {**meta, 'mtime': mtime_str,
                'wordcount': str(len(body.split())),
                'linecount': str(len(body.splitlines()))}
        if not _front_matches(meta, filters):
            return None
        title = meta.get('title') or meta.get('name') or note_title(fpath.name, body)
        return {'title': title, 'selector': selector, 'filename': fpath.name,
                'type': itype, 'notebook': notebook or '',
                'meta': {k: str(v) for k, v in meta.items()}}

    results = []

    # Scan NB_DIR root dotfiles (.nb.md etc.) when no notebook filter is set.
    # These are global config, not notebook-scoped content — admin floor matches
    # the existing .nb:.nb.md special case in api_note.
    if not nb_list_in and _level_gte(user.get('level', ''), 'admin'):
        for fpath in sorted(NB_DIR.iterdir()):
            if fpath.is_file() and fpath.name.startswith('.'):
                r = _scan_file(fpath, str(fpath))
                if r:
                    results.append(r)
                    if len(results) >= limit:
                        return results, None

    for notebook in nb_list:
        nb_dir    = nb_dir_for(notebook)
        nb_cfg    = _notebook_config(notebook)
        walk_root = (nb_dir / nb_folders[notebook]) if nb_folders.get(notebook) else nb_dir
        for dirpath_s, dirnames, filenames in os.walk(walk_root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
            dirpath = Path(dirpath_s)
            # a folder config's own access: counts too, not just the notebook's (2026-10-13)
            dir_cfg = nb_cfg if notebook == '.lib' else _folder_config(notebook, dirpath)
            # Dotfiles (.index, .<notebook>.md, folder configs) are bookkeeping,
            # not notes — never real query results. Was leaking through before
            # 2026-08-04 for any filter permissive of a missing field (found via
            # -type:cut: a note lacking type: entirely is a legitimate match for
            # "not type: cut", and .index/.home.md have no type: field either).
            for fname in sorted(f for f in filenames if not f.startswith('.')):
                fpath = dirpath / fname
                rel   = str(fpath.relative_to(nb_dir))
                selector = f'{notebook}:{rel}'
                r = _scan_file(fpath, selector, notebook, dir_cfg)
                if r:
                    results.append(r)
                    if len(results) >= limit:
                        return results, None

    return results, None


def _parse_fm_scope(qpart, current_selector=''):
    """Parse fm query grammar into (notebooks, folders, filters) — scope tokens
    (bare notebook name, or 'notebook:folder/path/' with a required trailing
    slash) followed by field:value filters. Mirrors _frontParseQuery in
    nbweb-codeblocks.js; kept in sync by hand since one runs in the browser
    (building a fm codeblock's request) and this one runs server-side (the fm
    inline-query provider has no client-side parse step at all — main.js just
    forwards the raw query string to /api/inline-query)."""
    tokens = qpart.split()
    notebooks, folders = [], []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if ':' not in tok:
            if tok == '.':   # this note's notebook, as in the block (2026-10-13)
                if ':' in current_selector:
                    notebooks.append(current_selector.split(':', 1)[0])
                    folders.append('')
            else:
                notebooks.append(tok)
                folders.append('')
            i += 1
        elif tok.split(':', 1)[1].endswith('/'):
            nb, _, folder = tok.partition(':')
            notebooks.append(nb)
            folders.append(folder)
            i += 1
        else:
            break
    filter_part = ' '.join(tokens[i:])
    filters = []
    sort_field, limit_val = '', None
    for m in re.finditer(r'(-)?(\w[\w.-]*):"([^"]*)"|(-)?(\w[\w.-]*):(\S*)', filter_part):
        if m.group(2) is not None:
            neg = bool(m.group(1))
            filters.append({'field': m.group(2), 'op': 'empty' if m.group(3) == '' else 'eq',
                             'value': m.group(3), 'neg': neg})
        else:
            neg = bool(m.group(4))
            field, value = m.group(5), m.group(6)
            # sort:/limit: are directives, not match conditions — they're carried
            # separately (see _fm_sort_limit), never added to filters.
            if field == 'sort':
                sort_field = value
                continue
            if field == 'limit':
                try:
                    limit_val = int(value)
                except ValueError:
                    pass
                continue
            if value[:1] in ('>', '<'):
                filters.append({'field': field, 'op': value[0], 'value': value[1:], 'neg': neg})
            elif ',' in value:
                filters.append({'field': field, 'op': 'anyof', 'value': value.split(','), 'neg': neg})
            else:
                filters.append({'field': field, 'op': 'exists' if value == '' else 'eq',
                                 'value': value, 'neg': neg})
    return notebooks, folders, filters, sort_field, limit_val


def _fm_sort_limit(results, sort_field, limit_val):
    """Post-process a _run_front_query result list per sort:/limit: directives.
    Orthogonal to _run_front_query's own 'limit' param (a scan-safety cap
    applied while walking, 500) — this is a display-level
    truncation applied after the fact, on whatever the scan already returned.
    A leading '-' on sort_field means descending. Numeric-parseable values
    sort before non-numeric ones (same graceful-fallback shape _fm_compare
    already uses), so a field that's numeric on some notes and missing/text
    on others still produces a stable, sensible order rather than an error."""
    # Numbers (as numbers), then text, then notes missing the field -- in both
    # directions. A plain reverse put text and missing values first for sort:-x
    # (2026-10-13). Mirrors _fmSortLimit in nbweb-codeblocks.js.
    if sort_field:
        desc  = sort_field.startswith('-')
        field = sort_field[1:] if desc else sort_field
        nums, texts, missing = [], [], []
        for n in results:
            v = str((n.get('meta') or {}).get(field, '') or '').strip()
            if not v:
                missing.append(n)
                continue
            try:
                nums.append((float(v), n))
            except ValueError:
                texts.append((v.lower(), n))
        nums.sort(key=lambda t: t[0], reverse=desc)
        texts.sort(key=lambda t: t[0], reverse=desc)
        results = [n for _, n in nums] + [n for _, n in texts] + missing
    if limit_val is not None:
        results = results[:limit_val]
    return results


@app.route('/api/front-query')
def api_front_query():
    """Return notes matching frontmatter field filters — backs the fm codeblock.

    notebooks: comma-separated notebook names; empty = search all notebooks.
    folders:   comma-separated folder paths, same order/length as notebooks;
               '' for a notebook with no folder scope (whole notebook, recursive).
    filters:   JSON array of {field, op, value} — op is 'eq'|'exists'|'empty'.
    """
    notebooks_raw = request.args.get('notebooks', '')
    folders_raw   = request.args.get('folders', '')
    # 500, the scan's own cap and {{fm: count}}'s: the block stopped at 200 (2026-10-13)
    limit         = int(request.args.get('limit', 500))
    filters_raw   = request.args.get('filters', '[]')
    user          = session.get('user', {})

    try:
        filters = json.loads(filters_raw)
    except Exception:
        return jsonify({'error': 'invalid filters'}), 400

    nb_list_in     = [n.strip() for n in notebooks_raw.split(',') if n.strip()] if notebooks_raw else []
    folder_list_in = folders_raw.split(',') if folders_raw else []
    results, err   = _run_front_query(user, nb_list_in, folder_list_in, filters, limit)
    if err:
        message, status = err
        return jsonify({'error': message}), status
    return jsonify(results)


@app.route('/api/config-tree')
def api_config_tree():
    """Return the config inheritance chain from root to a target notebook/folder.

    Query params:
      notebook  — target notebook name (required)
      folder    — path within notebook, e.g. 'shots' or 'storylines/film-school'
      key       — if given, only include this field in each node's 'contributes'

    Response: ordered array of nodes from global root → target, each:
      { level, path, selector, exists, contributes }

    'contributes' holds only what that config file itself sets — not inherited
    values.  Position in the array implies inheritance; consumers should not
    repeat inherited values in the UI.
    """
    notebook = request.args.get('notebook', '').strip()
    folder   = request.args.get('folder',   '').strip().strip('/')
    key      = request.args.get('key',      '').strip()
    selector = request.args.get('selector', '').strip()

    if not notebook or not _safe_notebook(notebook):
        return jsonify({'error': 'invalid notebook'}), 400

    user = session.get('user', {})
    nb_cfg = _notebook_config(notebook)
    required = str(nb_cfg.get('access') or 'user')
    if not _level_gte(user.get('level', ''), required):
        return jsonify({'error': 'forbidden'}), 403

    nb_root = NB_DIR / notebook

    def _read_contributes(cfg_path):
        """Parse a config file and return its own frontmatter (not merged)."""
        if not cfg_path.exists():
            return {}
        try:
            meta, _ = parse_frontmatter(cfg_path.read_text())
            return meta
        except Exception:
            return {}

    def _filter(meta):
        """Apply key filter if requested."""
        if not key or not meta:
            return meta
        v = meta.get(key)
        return {key: v} if v is not None else {}

    def _node(level, cfg_path):
        raw = _read_contributes(cfg_path)
        try:
            rel = cfg_path.relative_to(nb_root)
            sel = f"{notebook}:{rel}"
        except ValueError:
            sel = str(cfg_path)
        return {
            'level':       level,
            'path':        str(cfg_path),
            'selector':    sel,
            'exists':      cfg_path.exists(),
            'contributes': _filter(raw),
        }

    nodes = []

    # 1. Global — ~/.nb/.nb.md
    nodes.append(_node('global', NB_DIR / '.nb.md'))

    # 2. Notebook manifest — ~/.nb/{notebook}/.{notebook}.md
    nodes.append(_node('notebook', nb_root / f'.{notebook}.md'))

    # 3. Folder chain — each segment of the requested folder path
    if folder:
        parts = folder.split('/')
        current = nb_root
        for part in parts:
            current = current / part
            cfg_path = current / f'.{part}.md'
            level = 'subfolder' if current.parent != nb_root else 'folder'
            nodes.append(_node(level, cfg_path))

    # 4. Note — the note itself (highest priority; wins if it sets the key)
    if selector:
        note_path = None
        if selector.startswith('/'):
            # Absolute path selector — the `notebook` param's own access floor
            # checked above doesn't bound this; apply the same per-note rules
            # api_note's absolute-path branch does. See _can_access_abs_path.
            p = Path(selector)
            if _can_access_abs_path(user, p):
                try:
                    p.relative_to(NB_DIR)
                    note_path = p
                except ValueError:
                    pass
        else:
            note_path = _resolve_to_nb_path(selector)
        if note_path and note_path.exists():
            raw = _read_contributes(note_path)
            nodes.append({
                'level':       'note',
                'path':        str(note_path),
                'selector':    selector,
                'exists':      True,
                'contributes': _filter(raw),
            })

    return jsonify(nodes)


def _config_walk_notebook(notebook, attribute='', folder='', max_depth=0):
    """Walk one notebook's folder tree; return root node dict (with _active keys).

    max_depth: 0 = unlimited; N = stop after N levels (0=notebook root, 1=first folders…)
    """
    nb_root = NB_DIR / notebook
    root    = nb_root / folder if folder else nb_root

    def _cfg_meta(dir_path):
        name     = dir_path.name
        cfg_file = dir_path / f'.{name}.md'
        if cfg_file.exists():
            try:
                rel_cfg = cfg_file.relative_to(nb_root)
                cfg_sel = f"{notebook}:{rel_cfg}"
            except ValueError:
                cfg_sel = str(cfg_file)
            try:
                meta, _ = parse_frontmatter(cfg_file.read_text())
                return True, meta, cfg_sel
            except Exception:
                return True, {}, cfg_sel
        return False, {}, None

    def _walk(dir_path, rel, depth):
        has_cfg, meta, cfg_path = _cfg_meta(dir_path)
        has_attr = bool(attribute and meta.get(attribute) is not None)
        skipped  = bool(has_cfg and meta.get('cfg_skip'))
        children = []
        if not skipped and (not max_depth or depth < max_depth):
            try:
                entries = sorted(dir_path.iterdir(), key=lambda p: p.name)
            except PermissionError:
                entries = []
            for entry in entries:
                if entry.name.startswith('.'):
                    continue
                if entry.is_dir() and (entry / '.index').exists():
                    child_rel = f"{rel}/{entry.name}" if rel else entry.name
                    children.append(_walk(entry, child_rel, depth + 1))
        if attribute:
            children = [c for c in children if c.get('_active')]
        active = has_attr or any(c.get('_active') for c in children)
        contrib = {}
        if attribute and attribute in meta:
            contrib[attribute] = meta[attribute]
        elif not attribute:
            contrib = {k: v for k, v in meta.items() if not k.startswith('password')}
        level = 'notebook' if dir_path == nb_root else ('folder' if depth == 1 else 'subfolder')
        sel   = f"{notebook}:{rel}/" if rel else f"{notebook}:"
        return {
            'name':        dir_path.name,
            'notebook':    notebook,
            'rel_path':    rel,
            'selector':    sel,
            'cfg_path':    cfg_path,
            'level':       level,
            'has_config':  has_cfg,
            'skipped':     skipped,
            'contributes': contrib,
            'has_attr':    has_attr,
            '_active':     active,
            'children':    children,
        }

    tree = _walk(root, folder, 0 if not folder else folder.count('/') + 1)

    def _clean(node):
        node.pop('_active', None)
        for c in node.get('children', []):
            _clean(c)
    _clean(tree)
    return tree


@app.route('/api/config-tree-walk')
def api_config_tree_walk():
    """Walk a notebook's folder tree and return every config node found.

    Query params:
      notebook  — required
      attribute — optional key to filter; only nodes that set it are 'active',
                  others become dim pass-through nodes on the path between them
      folder    — optional subtree root (restricts walk to this folder and below)

    Each node:
      { name, notebook, rel_path, selector, level, has_config, contributes, children[] }

    level: 'notebook' | 'folder' | 'subfolder' | 'note'
    """
    notebook    = request.args.get('notebook',    '').strip()
    attribute   = request.args.get('attribute',   '').strip()
    folder      = request.args.get('folder',      '').strip().strip('/')
    with_global = request.args.get('with_global', '')
    max_depth   = int(request.args.get('max_depth', 0) or 0)

    if not notebook or not _safe_notebook(notebook):
        return jsonify({'error': 'invalid notebook'}), 400

    user = session.get('user', {})
    nb_cfg = _notebook_config(notebook)
    if not _level_gte(user.get('level', ''), str(nb_cfg.get('access') or 'user')):
        return jsonify({'error': 'forbidden'}), 403

    tree = _config_walk_notebook(notebook, attribute, folder, max_depth)

    # Optionally wrap with a global root node (.nb.md above the notebook)
    if with_global and not folder:
        global_cfg = NB_DIR / '.nb.md'
        g_exists   = global_cfg.exists()
        g_meta     = {}
        if g_exists:
            try:
                g_meta, _ = parse_frontmatter(global_cfg.read_text())
            except Exception:
                pass
        g_has_attr  = bool(attribute and g_meta.get(attribute) is not None)
        g_contrib   = {attribute: g_meta[attribute]} if (attribute and attribute in g_meta) \
                      else ({k: v for k, v in g_meta.items() if not k.startswith('password')} if not attribute else {})
        tree = {
            'name':        '.nb',
            'rel_path':    '',
            'selector':    '.nb:.nb.md',
            'cfg_path':    '.nb:.nb.md',
            'level':       'global',
            'has_config':  g_exists,
            'contributes': g_contrib,
            'has_attr':    g_has_attr,
            'children':    [tree],
        }

    return jsonify(tree)


@app.route('/api/config-global-walk')
def api_config_global_walk():
    """Walk ALL notebooks and return one composite config tree rooted at .nb.md.

    Admin-only. Used by cfg:org when rendered inside the global .nb.md dotfile.

    Query params:
      attribute — optional key to filter (same semantics as config-tree-walk)

    Returns the same node shape as config-tree-walk; root level='global',
    children are notebook-level nodes each carrying their own subtree.
    Each node includes a `notebook` field so the frontend knows which
    notebook owns it (needed for the ○ create-config click handler).
    """
    attribute = request.args.get('attribute', '').strip()
    max_depth = int(request.args.get('max_depth', 0) or 0)

    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'error': 'forbidden'}), 403

    # Global root: .nb.md
    global_cfg = NB_DIR / '.nb.md'
    g_meta = {}
    if global_cfg.exists():
        try:
            g_meta, _ = parse_frontmatter(global_cfg.read_text())
        except Exception:
            pass
    g_contrib = ({attribute: g_meta[attribute]} if (attribute and attribute in g_meta)
                 else {k: v for k, v in g_meta.items() if not k.startswith('password')})

    # Walk every regular (non-dot) notebook the user can access
    nb_nodes = []
    for nb_dir in sorted(NB_DIR.iterdir()):
        if not nb_dir.is_dir() or nb_dir.name.startswith('.'):
            continue
        if not _safe_notebook(nb_dir.name):
            continue
        if not (nb_dir / '.git').exists() and not (nb_dir / '.index').exists():
            continue
        nb_cfg = _notebook_config(nb_dir.name)
        if not _level_gte(user.get('level', ''), str(nb_cfg.get('access') or 'user')):
            continue
        nb_nodes.append(_config_walk_notebook(nb_dir.name, attribute, max_depth=max_depth))

    root = {
        'name':        '.nb',
        'notebook':    '.nb',
        'rel_path':    '',
        'selector':    '.nb:.nb.md',
        'cfg_path':    '.nb:.nb.md',
        'level':       'global',
        'has_config':  global_cfg.exists(),
        'contributes': g_contrib,
        'has_attr':    bool(attribute and g_meta.get(attribute) is not None),
        'children':    nb_nodes,
    }
    return jsonify(root)


@app.route('/api/config-create', methods=['POST'])
def api_config_create():
    """Create a dotfile config at the requested level from the global template.

    Body: { notebook, folder? }
      folder — path within notebook (e.g. 'shots'); omit for notebook-level config

    Writes:
      folder  → ~/.nb/{notebook}/{folder}/.{leafname}.md
      notebook→ ~/.nb/{notebook}/.{notebook}.md

    Returns: { selector } — absolute path usable by /api/note
    """
    data     = request.get_json(force=True) or {}
    notebook = data.get('notebook', '').strip()
    folder   = data.get('folder',   '').strip().strip('/')

    if not notebook or not _safe_notebook(notebook):
        return jsonify({'error': 'invalid notebook'}), 400
    if notebook in DOTFOLDERS:
        # DOTFOLDERS (.checks, .templates, .rules, .users, etc.) are listed
        # alongside real notebooks in /api/notebooks for admin+ users, with
        # no visual distinction -- an easy, unintentional pick. They're
        # system config areas, never designed to carry a dashboard/dotfile
        # of their own the way a real notebook does. Found 2026-07-16: a
        # dashboard/dotfile accidentally created against .checks this way.
        return jsonify({'error': f'{notebook} is a system config folder, not a notebook -- '
                                  f'dashboards/dotfiles can\'t be created inside it'}), 400

    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user'):
        return jsonify({'error': 'forbidden'}), 403

    nb_root = NB_DIR / notebook

    if folder:
        parts    = folder.split('/')
        leaf     = parts[-1]
        cfg_path = nb_root / folder / f'.{leaf}.md'
    else:
        leaf     = notebook
        cfg_path = nb_root / f'.{notebook}.md'

    try:
        cfg_sel = f"{notebook}:{cfg_path.relative_to(nb_root)}"
    except ValueError:
        cfg_sel = str(cfg_path)

    if cfg_path.exists():
        return jsonify({'selector': cfg_sel, 'created': False})

    # Load template
    tpl_path = NB_DIR / '.templates' / 'dotfile.md'
    if tpl_path.exists():
        tpl = tpl_path.read_text()
    else:
        tpl = '---\ntype: dotfile\ntitle: {{title}}\ndate: {{date}}\n---\n\n<!-- {{title}} — describe this folder here -->\n'

    folder_path = f"{notebook}/{folder}" if folder else notebook
    content = _resolve_template_vars(tpl, title=folder_path)
    content = (content
               .replace('{{folder}}',      leaf)
               .replace('{{notebook}}',    notebook)
               .replace('{{folder_path}}', folder_path))

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(content)

    return jsonify({'selector': cfg_sel, 'created': True})


_all_notes_cache: dict = {}   # {'sig': tuple, 'data': list[dict]}

def _index_sig() -> tuple:
    """Tuple of .index mtimes across all notebooks — changes when any note is added/removed."""
    sigs = []
    try:
        for nb_dir in sorted(NB_DIR.iterdir()):
            if not nb_dir.is_dir() or nb_dir.name.startswith('.'):
                continue
            idx = nb_dir / '.index'
            try:
                sigs.append(idx.stat().st_mtime)
            except OSError:
                sigs.append(0.0)
    except Exception:
        pass
    return tuple(sigs)


def _build_all_notes() -> list:
    """Read every notebook and return a sorted list of note dicts."""
    all_items = []
    for nb_dir in sorted(NB_DIR.iterdir()):
        if not nb_dir.is_dir() or nb_dir.name.startswith('.'):
            continue
        nb_name = nb_dir.name
        index = read_index(nb_name)
        for fname in reversed(index):
            if not fname:
                continue
            fpath = nb_dir / fname
            if not fpath.exists() or fname.startswith('.'):
                continue
            if fpath.is_dir():
                all_items.append({
                    'type': 'folder', 'indicator': '📂',
                    'mtime': 0,
                    'filename': fname, 'title': fname,
                    'selector': f"{nb_name}:{fname}/",
                    'excerpt': '', 'notebook': nb_name,
                    'updated': '', 'pinned': False, 'status': None,
                })
                continue
            itype = classify(fname, nb_name)
            if itype in BINARY_TYPES:
                meta, body = {}, ''
            else:
                try:
                    raw = fpath.read_text(errors='replace')
                except OSError:
                    continue
                meta, body = parse_frontmatter(raw)
                itype = _apply_meta_type(itype, meta)
            title = meta.get('title') or meta.get('name') or note_title(fname, body)
            if '/items/' in str(fpath):
                parts = [str(meta[k]) for k in ('category', 'price', 'status') if meta.get(k)]
                excerpt = ' · '.join(parts)
            else:
                excerpt = _first_excerpt_line(body, meta)
            todo_status = _note_status(itype, meta, body)
            try:
                mtime = fpath.stat().st_mtime
            except OSError:
                mtime = 0
            all_items.append({
                'type':      itype,
                'indicator': _indicator(itype, todo_status, fpath),
                'mtime':     mtime,
                'filename':  fname,
                'title':     title,
                'selector':  f"{nb_name}:{fname}",
                'excerpt':   excerpt,
                'notebook':  nb_name,
                'updated':   '',
                'pinned':    False,
                'status':    todo_status,
            })
    # Sort non-folders by mtime using the already-fetched value (no extra stat())
    folders     = [i for i in all_items if i['type'] == 'folder']
    non_folders = [i for i in all_items if i['type'] != 'folder']
    non_folders.sort(key=lambda i: i.get('mtime', 0), reverse=True)
    return folders + non_folders


def _list_all_notes(limit):
    """Aggregate recent notes across all non-archived notebooks (index-sig-cached)."""
    sig = _index_sig()
    if _all_notes_cache.get('sig') == sig:
        combined = _all_notes_cache['data']
    else:
        combined = _build_all_notes()
        _all_notes_cache['sig']  = sig
        _all_notes_cache['data'] = combined
    sliced = combined[:limit]
    return jsonify({'notes': sliced, 'total': len(sliced)})


def _list_notes(notebook, folder, limit):
    """List notes by reading .index + file metadata directly."""
    nb_path = nb_dir_for(notebook)
    folder_path = nb_path / folder if folder else nb_path
    index = read_index(notebook, folder)
    total = len(index)   # position in index = ID (1-based)

    user    = session.get('user', {})
    nb_meta = _notebook_config(notebook)

    # Read the current folder's own config for folder-level pinned: setting
    folder_pinned = ''
    if folder:
        leaf = folder.split('/')[-1]
        fcfg_path = folder_path / f'.{leaf}.md'
    else:
        fcfg_path = nb_path / f'.{notebook}.md'
    if fcfg_path.exists():
        try:
            fcfg_meta, _ = parse_frontmatter(fcfg_path.read_text())
            folder_pinned = str(fcfg_meta.get('pinned', '') or '').strip()
        except Exception:
            pass

    nb_tag_color = nb_meta.get('tag_color') or None

    items = []
    for pos, fname in enumerate(reversed(index)):   # newest first
        item_id = total - pos                        # ID: last entry = total
        if not fname:                                # blank line = gap in index
            continue
        fpath = folder_path / fname
        if not fpath.exists() or fname.startswith('.'):
            continue
        if fpath.is_dir():
            fcfg = fpath / f'.{fname}.md'
            fmeta = {}
            if fcfg.exists():
                try: fmeta, _ = parse_frontmatter(fcfg.read_text())
                except Exception: pass
            if not _can_access(user, fmeta, nb_meta):
                continue
            items.append({
                'type': 'folder', 'indicator': '📂',
                # .index position, same as notes: lets the "Oldest" sort follow a
                # hand-ordered .index for folders too. Never a selector (invariant 23).
                'id': item_id, 'filename': fname, 'title': fname,
                'selector': f"{notebook}:{folder + '/' if folder else ''}{fname}/",
                'excerpt': '', 'updated': '',
                'locked': (fpath / '.nb-lock').exists(),
            })
            continue
        itype = classify(fname, notebook)
        if itype in BINARY_TYPES:
            meta, body = {}, ''
        else:
            try:
                raw  = fpath.read_text(errors='replace')
            except OSError:
                continue
            meta, body = parse_frontmatter(raw)
        meta  = _merged_meta(str(fpath), meta)
        itype = _apply_meta_type(itype, meta)
        if not _can_access(user, meta, nb_meta):
            continue
        title = meta.get('title') or meta.get('name') or note_title(fname, body)
        excerpt = _first_excerpt_line(body, meta)
        todo_status = _note_status(itype, meta, body)
        sel_path = (folder + '/' if folder else '') + fname
        item = {
            'type':       itype,
            'indicator':  _indicator(itype, todo_status, fpath),
            'id':         item_id,
            'mtime':      fpath.stat().st_mtime,
            'filename':   fname,
            'title':      title,
            'selector':   f"{notebook}:{sel_path}",
            'excerpt':    excerpt,
            'updated':    '',
            'pinned':     str(meta.get('pinned', '')).strip().lower() == 'true' or bool(folder_pinned and fname in (folder_pinned, folder_pinned if folder_pinned.endswith('.md') else folder_pinned + '.md')),
            'status':     todo_status,
            'annotation': _read_annotation(str(fpath)),
        }
        if meta.get('claude_status'):
            item['claude_status'] = meta['claude_status']
        if meta.get('claude_context') is not None:
            try:
                item['claude_context'] = float(meta['claude_context'])
            except (TypeError, ValueError):
                pass
        tag_color_src = meta.get('tag_color') or nb_tag_color
        if tag_color_src:
            item['tag_color'] = tag_color_src
            fm_tags_raw = meta.get('tags', '')
            if isinstance(fm_tags_raw, list):
                fm_tags = [t.lstrip('#') for t in fm_tags_raw if t]
            else:
                fm_tags = [t.strip().lstrip('#')
                           for t in str(fm_tags_raw).split() if t.strip()]
            body_tags = re.findall(r'#([\w/-]+)', body)
            item['tags'] = list(dict.fromkeys(fm_tags + body_tags))
        items.append(item)
        if len(items) >= limit:
            break

    pinned   = [i for i in items if i.get('pinned')]
    unpinned = [i for i in items if not i.get('pinned')]
    return jsonify({'notes': pinned + unpinned, 'total': len(items)})


def _resolve_fname(nb_name, raw_id_or_sel):
    """Return (fname, fpath) for a note identified by id or selector, or (None, None).

    Handles both flat ids ('42') and subfolder paths ('hledger/32').
    """
    try:
        raw_str = str(raw_id_or_sel).split(':')[-1]  # strip notebook prefix if any
        folder  = ''
        raw_id  = raw_str
        if '/' in raw_str:
            # Subfolder path like 'hledger/32' — split into folder + id
            folder, raw_id = raw_str.rsplit('/', 1)
        if not raw_id.isdigit():
            return None, None
        idx    = read_index(nb_name, folder)
        id_num = int(raw_id)
        if not (1 <= id_num <= len(idx)):
            return None, None
        fname = idx[id_num - 1]
        if not fname:
            return None, None
        rel = Path(folder) / fname if folder else Path(fname)
        return fname, NB_DIR / nb_name / rel
    except Exception:
        return None, None


def _read_excerpt(nb_name, raw_id_or_sel):
    """Return first non-heading body line for a note identified by id or selector."""
    try:
        fname, fpath = _resolve_fname(nb_name, raw_id_or_sel)
        if not fpath:
            return ''
        _, body = parse_frontmatter(fpath.read_text(errors='replace'))
        for line in body.splitlines():
            line = line.strip()
            if line and not _RE_HEADING.match(line):
                return line[:120]
    except Exception:
        pass
    return ''


def _note_tag_set(path):
    """A note's tags as the note list counts them: frontmatter tags: plus #hashtags, lowercased."""
    try:
        meta, body = parse_frontmatter(Path(path).read_text(errors='replace'))
    except Exception:
        return set()
    raw = meta.get('tags', '') if isinstance(meta, dict) else ''
    fm = raw if isinstance(raw, list) else str(raw or '').replace(',', ' ').split()
    tags = {str(t).strip().lstrip('#') for t in fm if str(t).strip()}
    tags.update(re.findall(r'#([\w/-]+)', body or ''))
    return {t.lower() for t in tags}


def _grep_tag_notes(notebook: str, tag_query: str, limit: int):
    """Tag filter -- AND logic for positive tags, exclusion for -tag. A tag counts if it's in the
    note's frontmatter tags: or a #hashtag in its text (_note_tag_set). grep only narrows the
    candidates (files containing the word at all); each candidate's real tags decide."""
    pos_tags, neg_tags = [], []
    for raw in re.split(r'[\s,]+', tag_query):
        raw = raw.strip()
        if not raw:
            continue
        if raw.startswith('-'):
            if raw[1:].lstrip('#'):
                neg_tags.append(raw[1:].lstrip('#').lower())
        elif raw.lstrip('#'):
            pos_tags.append(raw.lstrip('#').lower())

    search_root = NB_DIR / notebook if notebook else NB_DIR

    def _files_with_word(word):
        r = subprocess.run(['grep', '-rliwF', '--exclude-dir=.git', '--', word, str(search_root)],
                           capture_output=True, text=True, timeout=15)
        return {p for p in r.stdout.splitlines() if not Path(p).name.startswith('.')}

    try:
        if pos_tags:
            cands = _files_with_word(pos_tags[0])
            for t in pos_tags[1:]:
                cands &= _files_with_word(t)
            matched_set = {p for p in cands if set(pos_tags) <= _note_tag_set(p)}
        else:
            r_all = subprocess.run(
                ['find', str(search_root), '-type', 'f',
                 '!', '-path', '*/.git/*', '!', '-name', '.*'],
                capture_output=True, text=True, timeout=15
            )
            matched_set = set(r_all.stdout.splitlines())

        for t in neg_tags:
            matched_set -= {p for p in _files_with_word(t) if t in _note_tag_set(p)}

        matched = list(matched_set)
    except Exception:
        matched = []

    items      = []
    seen_sels  = set()

    for path_str in matched:
        if len(items) >= limit:
            break
        fpath = Path(path_str)
        fname = fpath.name
        try:
            rel = fpath.relative_to(NB_DIR)
        except ValueError:
            continue
        nb_name = rel.parts[0]
        # Skip files inside hidden subdirectories
        if any(p.startswith('.') for p in rel.parts[1:-1]):
            continue

        ann_match    = False
        parent_fname = _sidecar_parent(fname)
        if parent_fname:
            ann_match = True
            # Rebuild path_in_nb pointing at the parent file
            middle = rel.parts[1:-1]
            path_in_nb = '/'.join(middle + (parent_fname,)) if middle else parent_fname
            fname  = parent_fname
            fpath  = fpath.parent / parent_fname
        elif fname.startswith('.'):
            continue   # other hidden file (e.g. .index)
        else:
            path_in_nb = '/'.join(rel.parts[1:])

        sel = f"{nb_name}:{path_in_nb}"
        if sel in seen_sels:
            continue
        seen_sels.add(sel)

        if not fpath.exists():
            continue

        itype = classify(fname, nb_name)
        try:
            mtime = fpath.stat().st_mtime
        except OSError:
            mtime = 0

        slim = None
        if itype in BINARY_TYPES:
            title   = note_title(fname, '')
            excerpt = ''
            todo_status = None
        else:
            try:
                raw  = fpath.read_text(errors='replace')
                meta, body = parse_frontmatter(raw)
                itype = _apply_meta_type(itype, meta)
                title   = meta.get('title') or meta.get('name') or note_title(fname, body)
                if itype == 'shot':
                    excerpt = str(meta.get('desc', '')).strip()
                else:
                    excerpt = _first_excerpt_line(body, meta)
                todo_status = _note_status(itype, meta, body)
                slim = _slim_meta(meta) if itype in _FM_TYPES else None
            except Exception:
                title = note_title(fname, '')
                excerpt = ''
                todo_status = None
                slim = None

        items.append({
            'selector':         sel,
            'filename':         fname,
            'title':            title,
            'type':             itype,
            'status':           todo_status,
            'indicator':        _indicator(itype, todo_status, fpath),
            'mtime':            mtime,
            'excerpt':          excerpt,
            'notebook':         nb_name,
            'updated':          '',
            'pinned':           False,
            'annotation_match': ann_match,
            'annotation':       _read_annotation(str(fpath)),
            'meta':             slim,
        })

    return jsonify({'notes': items, 'total': len(items), 'query': tag_query})


_sidecar_scan_cache: dict = {}   # root_str -> (scan_time, [Path])
_SIDECAR_SCAN_TTL = 30           # re-scan at most every 30 s

def _scan_sidecars(root: Path) -> list:
    """Return cached list of annotation sidecar Paths under root."""
    key = str(root)
    now = time.time()
    hit = _sidecar_scan_cache.get(key)
    if hit and now - hit[0] < _SIDECAR_SCAN_TTL:
        return hit[1]
    paths = list(root.rglob('.*.annotations.md'))
    _sidecar_scan_cache[key] = (now, paths)
    return paths


def _search_notes(notebook, folder, query, limit, tags=None):
    """Full-text search via nb CLI.

    nb search --list output format: [selector]  Title
    selector is a bare id (e.g. 41), a path (2026/01-January/7),
    or notebook:id (gbct:1) when using --all.

    When tags is also provided, runs a second search for the tag and
    returns only items present in both result sets (AND logic).
    """
    def _run_search(q):
        if notebook:
            args = [f"{notebook}:search", q, '--list']
        else:
            args = ['search', q, '--all', '--list']
        r = run_nb(*args)
        return [strip_ansi(l) for l in r['stdout'].splitlines() if l.strip()]

    pat   = re.compile(r'^\[([^\]]+)\]\s+(.+)$')
    lines = _run_search(query)

    # If a tag filter is also active, intersect by selector
    tag_selectors = None
    if tags:
        tag_lines = _run_search(tags)
        tag_selectors = set()
        for tl in tag_lines:
            tm = pat.match(tl.strip())
            if not tm:
                continue
            rs = tm.group(1).strip()
            sel = rs if ':' in rs else (f"{notebook}:{rs}" if notebook else rs)
            tag_selectors.add(sel)

    items      = []
    seen_sels  = set()
    for line in lines[:limit * 2]:   # over-read to allow for dedup
        m = pat.match(line.strip())
        if not m:
            continue
        raw_sel = m.group(1).strip()
        title   = m.group(2).strip()
        # Strip leading indicator emoji + variation selectors (e.g. "✅ [x] Todo title")
        title   = re.sub(r'^[\U00010000-\U0010ffff✔✅📌🔖🔒📂🌄🔉📹📖📄︀-️]+\s*', '', title).strip()
        title   = re.sub(r'^\[[ x]\]\s*', '', title).strip()  # strip [ ] or [x]
        # Strip "filename · Title" duplicate format nb emits for filename matches
        title   = re.sub(r'^[^·]+·\s*', '', title).strip() if '·' in title else title
        # Strip surrounding YAML quotes nb includes in search output ("Assets" → Assets)
        title   = title.strip('"\'')
        # Build a full selector
        if ':' in raw_sel:
            selector = raw_sel
            nb_part  = raw_sel.split(':')[0]
        else:
            selector = f"{notebook}:{raw_sel}" if notebook else raw_sel
            nb_part  = notebook

        # Deduplicate — nb search emits the same selector for filename + content matches
        if selector in seen_sels:
            continue
        seen_sels.add(selector)

        # AND logic: skip if not in tag results
        if tag_selectors is not None and selector not in tag_selectors:
            continue

        if len(items) >= limit:
            break

        # Classify using actual filename so contacts/sheets get correct type
        fname, fpath_r = _resolve_fname(nb_part, raw_sel)
        if fname:
            itype = classify(fname, nb_part)
        else:
            itype = 'note'

        # For todos, also derive status from line content
        todo_status = None
        if itype == 'todo':
            todo_status = 'closed' if ('[x]' in line or '✅' in line) else 'open'
        elif itype == 'note':
            # Fallback: infer todo from line markers (for notebooks where classify can't help)
            if '[ ]' in line or '[x]' in line or '✅' in line:
                itype       = 'todo'
                todo_status = 'closed' if ('[x]' in line or '✅' in line) else 'open'

        # Read file once to get both real title and excerpt.
        # nb search --list may emit the filename (with extension) instead of the H1 title
        # for filename-match results; reading the file directly avoids that.
        real_title = None
        excerpt    = ''
        ann_text   = None
        fmtime     = 0
        if fname and fpath_r:
            try:
                fmtime = fpath_r.stat().st_mtime
            except OSError:
                pass
            ann_text = _read_annotation(str(fpath_r))
            if itype not in BINARY_TYPES:
                try:
                    raw_f = fpath_r.read_text(errors='replace')
                    meta_f, body_f = parse_frontmatter(raw_f)
                    real_title = meta_f.get('title') or meta_f.get('name') or note_title(fname, body_f)
                    for ln in body_f.splitlines():
                        ln = ln.strip()
                        if ln and not _RE_HEADING.match(ln):
                            excerpt = ln[:120]
                            break
                except Exception:
                    pass
        items.append({
            'selector':         selector,
            'filename':         fname or raw_sel,
            'title':            real_title or title or raw_sel,
            'type':             itype,
            'status':           todo_status,
            'indicator':        _indicator(itype, todo_status, fpath_r),
            'mtime':            fmtime,
            'excerpt':          excerpt,
            'notebook':         nb_part,
            'updated':          '',
            'pinned':           False,
            'annotation_match': False,
            'annotation':       ann_text,
        })

    # --- Supplemental: grep annotation sidecars (hidden dotfiles nb search skips) ---
    if len(items) < limit:
        ann_root  = NB_DIR / notebook if notebook else NB_DIR
        q_lower   = query.lower()
        tag_lower = tags.lower() if tags else None
        try:
            for ann_path in _scan_sidecars(ann_root):
                if len(items) >= limit:
                    break
                try:
                    text = ann_path.read_text(errors='replace')
                    if q_lower not in text.lower():
                        continue
                    parent_fname = _sidecar_parent(ann_path.name)
                    if not parent_fname:
                        continue
                    try:
                        nb_name = ann_path.relative_to(NB_DIR).parts[0]
                    except ValueError:
                        continue
                    try:
                        idx    = read_index(nb_name)
                        id_num = idx.index(parent_fname) + 1
                    except (ValueError, Exception):
                        continue
                    sel = f"{nb_name}:{id_num}"
                    if sel in seen_sels:
                        continue
                    # Tag filter: must appear in tag_selectors OR in sidecar text
                    if tag_selectors is not None and sel not in tag_selectors:
                        if not (tag_lower and tag_lower in text.lower()):
                            continue
                    seen_sels.add(sel)
                    itype = classify(parent_fname, nb_name)
                    parent_fpath = NB_DIR / nb_name / parent_fname
                    try:
                        fmtime = parent_fpath.stat().st_mtime
                    except OSError:
                        fmtime = 0
                    items.append({
                        'selector':         sel,
                        'filename':         parent_fname,
                        'title':            note_title(parent_fname, ''),
                        'type':             itype,
                        'status':           None,
                        'indicator':        _indicator(itype, None, parent_fpath),
                        'mtime':            fmtime,
                        'excerpt':          text[:120],
                        'notebook':         nb_name,
                        'updated':          '',
                        'pinned':           False,
                        'annotation_match': True,
                        'annotation':       text.strip() or None,
                    })
                except Exception:
                    continue
        except Exception:
            pass

    # --- Supplemental: dotfile glob (nb search never indexes dotfiles) ---
    if query.startswith('.') and notebook and len(items) < limit:
        nb_root = NB_DIR / notebook
        if nb_root.is_dir():
            # Accept bare stem (.shots) or explicit name (.shots.md)
            patterns = [query + '.md', query] if '.' not in query[1:] else [query]
            for pat in patterns:
                for dotfile in sorted(nb_root.rglob(pat)):
                    if len(items) >= limit:
                        break
                    rel = str(dotfile.relative_to(nb_root))
                    sel = f"{notebook}:{rel}"
                    if sel in seen_sels:
                        continue
                    seen_sels.add(sel)
                    try:
                        raw_f = dotfile.read_text(errors='replace')
                        meta_f, body_f = parse_frontmatter(raw_f)
                        dtitle  = meta_f.get('title') or note_title(dotfile.name, body_f)
                        excerpt = next((ln.strip()[:120] for ln in body_f.splitlines()
                                        if ln.strip() and not _RE_HEADING.match(ln.strip())), '')
                        itype   = _apply_meta_type(classify(dotfile.name, notebook), meta_f)
                        fmtime  = dotfile.stat().st_mtime
                    except Exception:
                        dtitle, excerpt, itype, fmtime = dotfile.name, '', 'note', 0
                    items.append({
                        'selector':         sel,
                        'filename':         dotfile.name,
                        'title':            dtitle,
                        'type':             itype,
                        'status':           None,
                        'indicator':        _indicator(itype, None, dotfile),
                        'mtime':            fmtime,
                        'excerpt':          excerpt,
                        'notebook':         notebook,
                        'updated':          '',
                        'pinned':           False,
                        'annotation_match': False,
                        'annotation':       None,
                    })

    return jsonify({'notes': items, 'total': len(items), 'query': query})


# ---------------------------------------------------------------------------
# API: Single note
# ---------------------------------------------------------------------------

@app.route('/api/note')
def api_note():
    selector = request.args.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400

    note_notebook = None
    note_id       = None
    fpath         = None

    # Special case: .nb:.nb.md → global config file (canonical selector)
    _global_md = NB_DIR / '.nb.md'
    if selector == '.nb:.nb.md':
        user = session.get('user', {})
        if not _level_gte(user.get('level', ''), 'admin'):
            return jsonify({'error': 'forbidden'}), 403
        if not _global_md.exists():
            return jsonify({'error': 'not found'}), 404
        fpath         = str(_global_md)
        note_notebook = '.nb'

    if fpath is None:
        # Dotfolder selector — .users:djp.md etc.
        dot_path = _dot_selector_to_path(selector)
        if dot_path is not None:
            user = session.get('user', {})
            dot_nb = selector.partition(':')[0]
            if dot_nb not in _DOT_OPEN and not _level_gte(user.get('level', ''), _dot_level(dot_nb)):
                return jsonify({'error': 'forbidden'}), 403
            # .lib files: filename suffix declares required level (_lib_file_accessible) —
            # serves empty body (silent) if user doesn't qualify; no error, no 403.
            if dot_nb == '.lib' and not _lib_file_accessible(user, dot_path.name):
                return jsonify({'body': '', 'meta': {}, 'selector': selector, 'title': ''})
            if not dot_path.exists():
                return jsonify({'error': 'not found'}), 404
            note_notebook = selector.partition(':')[0]
            fpath = str(dot_path)
        # Absolute path selector — same access rules a notebook:file selector
        # for this file would get (regular note → _can_access; dotfolder →
        # admin; outside NB_DIR entirely, e.g. sysadmin config_files links
        # that live at NB_DIR root → tech). See _resolve_abs_selector.
        elif selector.startswith('/'):
            user = session.get('user', {})
            if not _can_access_abs_path(user, Path(selector)):
                return jsonify({'error': 'forbidden'}), 403
            fpath = selector
            if not Path(fpath).exists():
                return jsonify({'error': 'not found'}), 404
        else:
            # A plain notebook:path.ext names its file directly; ids and titles need `nb show`.
            # Either way the path must stay inside the notebook it names (_selector_disk_path).
            _p = _selector_disk_path(selector) if _is_plain_path_selector(selector) else None
            if _p is not None and _p.is_file():
                fpath = str(_p)
            elif '..' in selector.split(':', 1)[-1].split('/'):
                return jsonify({'error': 'not found'}), 404   # escapes its notebook
            else:
                path_r = run_nb('show', selector, '--path')
                _shown = _confined_to_selector(selector, path_r['stdout'].strip()) if nb_ok(path_r) else None
                if _shown is not None:
                    fpath = str(_shown)
                else:
                    # Dotfiles not indexed by nb (Takeout:.Takeout.md, Takeout:shots/.shots.md).
                    _p = _selector_disk_path(selector)
                    if _p is None or not _p.is_file():
                        return jsonify({'error': 'not found'}), 404
                    fpath = str(_p)

    # Determine notebook name and numeric id from filesystem path
    p = Path(fpath)
    try:
        for nb_candidate in NB_DIR.iterdir():
            if not nb_candidate.is_dir() or nb_candidate.name.startswith('.'):
                continue
            try:
                rel = p.relative_to(nb_candidate)
                note_notebook = nb_candidate.name
                # For subfolder notes, read the folder's own index
                folder_rel = '/'.join(rel.parts[:-1]) if len(rel.parts) > 1 else ''
                idx = read_index(note_notebook, folder_rel)
                fname_key = rel.name
                if fname_key in idx:
                    note_id = idx.index(fname_key) + 1
                break
            except ValueError:
                continue
    except Exception:
        pass

    filename = Path(fpath).name
    itype = classify(filename, note_notebook)

    full_meta = _folder_config(note_notebook, fpath) if note_notebook else {}
    nb_meta   = full_meta  # includes global → notebook → folder walk-up
    user = session.get('user', {})

    # Annotation sidecar: .filename.annotations.md in same directory. Gated
    # independently of the note's own access — see _can_access_annotation —
    # since the sidecar is the documented home for data more sensitive than
    # the note itself; redact rather than error so the note fetch itself
    # still succeeds for a user who can read the note but not its annotation.
    annotation_text = _read_annotation(fpath)
    ann_meta = {}
    if annotation_text:
        try:
            ann_meta, _ = parse_frontmatter(annotation_text)
        except Exception:
            ann_meta = {}

    # Don't read binary files as text — frontend fetches /api/file for those
    if itype in BINARY_TYPES:
        can_see_annotation = _can_access_annotation(user, {}, ann_meta, nb_meta)
        bin_meta  = _merged_meta(fpath, {}) if can_see_annotation else {}
        bin_itype = _apply_meta_type(itype, bin_meta)
        bin_title = bin_meta.get('title') or bin_meta.get('name') or note_title(filename, '')
        return jsonify({
            'selector': selector, 'notebook': note_notebook or '',
            'id': note_id, 'filename': filename,
            'title': bin_title,
            'type': bin_itype, 'binary': True,
            'raw': '', 'body': '', 'tags': [], 'meta': bin_meta,
            'annotation': annotation_text if can_see_annotation else None,
            'path': fpath,
        })

    try:
        raw = Path(fpath).read_text(errors='replace')
    except OSError:
        return jsonify({'error': 'could not read file'}), 404

    meta, body = parse_frontmatter(raw)
    can_see_annotation = _can_access_annotation(user, meta, ann_meta, nb_meta)
    if can_see_annotation:
        meta = _merged_meta(fpath, meta)   # annotation FM fills gaps only when visible
    itype = _apply_meta_type(itype, meta)

    if not _can_access(user, meta, nb_meta):
        if request.args.get('inline'):
            return jsonify({'body': '', 'meta': {}, 'selector': selector, 'title': ''})
        return jsonify({'error': 'Access denied'}), 403

    if not can_see_annotation:
        annotation_text = None

    title = meta.get('title') or meta.get('name') or note_title(filename, body)

    tags = re.findall(r'#([\w/-]+)', body)
    if annotation_text:
        ann_tags = re.findall(r'#([\w/-]+)', annotation_text)
        tags = list(dict.fromkeys(tags + ann_tags))  # merge, dedupe, preserve order

    todo_status = _note_status(itype, meta, body)

    lk          = _find_nb_lock(fpath)
    locked      = lk is not None
    lock_reason = lk.read_text(errors='replace').strip() or None if locked else None

    edit_session = _edit_session_get(selector)

    parent_meta = {}
    parent_meta_sources = {}

    resp = {
        'selector': selector,
        'notebook': note_notebook or '',
        'id':       note_id,
        'filename': filename,
        'title':    title,
        'type':     itype,
        'status':   todo_status,
        'indicator': _indicator(itype, todo_status, fpath),
        'raw':      raw,
        'body':     body,
        'meta':     meta,
        'tags':     tags,
        'path':     fpath,
        'annotation': annotation_text,
        'size':     Path(fpath).stat().st_size,
        'mtime':    datetime.fromtimestamp(Path(fpath).stat().st_mtime).strftime('%Y-%m-%d'),
        # Moves when the note or its annotation changes on disk: an open page refetches on
        # coming back to the tab and redraws if it moved (a hook's tw_status, M7 bug 19)
        'stamp':    _note_stamp(fpath),
        'locked':   locked,
        'lock_reason': lock_reason,
        'editing_by':           edit_session['username'] if edit_session else None,
        'editing_display_name': edit_session['name'] if edit_session else None,
        'editing_since':        edit_session['started_at'] if edit_session else None,
        'effective_access': _effective_access(meta, nb_meta),
        'effective_claude': _effective_claude(meta, nb_meta),
        **dict(zip(('effective_checks', 'effective_check_add', 'effective_check_skip'),
                   _effective_check_inputs(note_notebook, fpath, nb_meta))),
        'effective_cfg_attr_add':  _collect_cfg_attr_add(note_notebook, fpath) if note_notebook else '',
        'effective_cfg_attr_skip': _collect_cfg_attr_skip(note_notebook, fpath) if note_notebook else '',
        'effective_xref':    (nb_meta['xref'] or '') if 'xref' in nb_meta else None,
        # type: book turns the TOC on unless the note says otherwise (djp, 2026-10-07), the same way
        # an inherited toc: does
        'effective_fm':      {**({'toc': True} if itype == 'book' and 'toc' not in meta else {}),
                              **{k: nb_meta[k] for k in _FM_BLOCK_KEYS if k in nb_meta and k not in meta}},
        'effective_ui_hide': _effective_ui_hide(meta, nb_meta),
        'effective_help': _resolve_help_list(meta, nb_meta, note_notebook, fpath, itype, body),
        # One line of Markdown on top of every ? popover; nearest wins (note -> folder ->
        # notebook -> global .nb.md).
        'effective_help_header': str(meta.get('help_header') if 'help_header' in meta else (nb_meta.get('help_header') or '')),
        'effective_add_org': _resolve_add_org_list(meta, nb_meta, note_notebook, fpath, itype) if note_notebook else '',
        # may this user lock/unlock here (lock_level:, invariant 76): drives Unlock / 🔒 buttons
        'can_lock': _may_lock(session.get('user', {}), note_notebook, fpath, meta) if note_notebook else False,
        'parent_meta': parent_meta,
        'parent_meta_sources': parent_meta_sources,
    }
    if meta.get('topic'):
        resp['topic_links'] = _topic_links(meta)
    # Inherited tabs: resolve bare names from the folder whose config set them.
    if 'tabs' in resp['effective_fm'] and note_notebook:
        try:
            _, srcs = _folder_config_sources(note_notebook, fpath)
            src = srcs.get('tabs', '')
            resp['tabs_base'] = src.rsplit('/', 1)[0] if '/' in src else ''
        except Exception:
            resp['tabs_base'] = ''
    return jsonify(resp)


# ---------------------------------------------------------------------------
# Annotations (sidecar .filename.annotations.md)
# ---------------------------------------------------------------------------

_SIDECAR_RE = re.compile(r'^\.(.*?)\.annotations\.md$')

def _annotation_path(note_path: str) -> Path:
    p = Path(note_path)
    return p.parent / f'.{p.name}.annotations.md'


def _note_stamp(note_path: str) -> str:
    """mtime + size of a note and its annotation sidecar: changes when either changes on disk."""
    parts = []
    for p in (Path(note_path), _annotation_path(note_path)):
        try:
            st = p.stat()
            parts.append(f'{st.st_mtime_ns}.{st.st_size}')
        except OSError:
            parts.append('-')
    return ':'.join(parts)

def _read_annotation(note_path: str) -> str | None:
    ap = _annotation_path(note_path)
    if not ap.exists():
        return None
    raw = ap.read_text(errors='replace').strip()
    return raw or None  # None = no sidecar / completely empty file

def _merged_meta(note_path: str, note_meta: dict) -> dict:
    """Return effective meta: annotation FM as base, note FM wins on collision.

    For files that cannot carry frontmatter (images, binaries, .journal, etc.)
    the annotation sidecar FM is the sole metadata source. For .md notes the
    note's own FM takes precedence; the annotation fills any gaps.
    """
    ap = _annotation_path(note_path)
    if not ap.exists():
        return note_meta
    try:
        ann_meta, _ = parse_frontmatter(ap.read_text(errors='replace'))
    except Exception:
        return note_meta
    if not ann_meta:
        return note_meta
    return {**ann_meta, **note_meta}  # note_meta keys win

def _lock_reason(path, note=True):
    """Why `path` (a note, or a folder something would be written into) can't be written: a
    .nb-lock in its folder chain, or with note=True the note's own `lock: yes`. None if free.
    Locks are read-only for everyone; unlock first (admin). 2026-10-07: they used to hide the
    Edit/Delete buttons only, every endpoint wrote anyway (test_locks.py)."""
    p = Path(path)
    lk = _find_nb_lock(p) if p.exists() else (_find_nb_lock(p.parent) if p.parent.exists() else None)
    if lk:
        why = lk.read_text(errors='replace').strip()
        where = lk.parent.name
        return f'{where} is locked' + (f' ({why})' if why else '') + ' -- unlock it first'
    if note and p.is_file() and p.suffix == '.md':
        try:
            meta, _ = parse_frontmatter(p.read_text(errors='replace'))
        except Exception:
            meta = {}
        if re.match(r'^(yes|on|true|1)$', str(meta.get('lock') or '').strip(), re.I):
            return 'this note is locked (lock: yes) -- unlock it first'
    return None


def _may_lock(user, notebook, path=None, note_meta=None):
    """May `user` lock or unlock at `path` (a note or folder; None = the notebook)? Needs the
    `lock_level:` set for that place (cascading folder -> notebook -> global, default admin,
    never below user; djp 2026-10-07: the features tour sets user so everyone can try locks)
    and access there."""
    if not notebook:
        return False
    cfg = _folder_config(notebook, path) if path is not None else _notebook_config(notebook)
    need = str(cfg.get('lock_level') or 'admin').strip().lower()
    if need not in LEVELS:
        need = 'admin'
    if not _level_gte(need, 'user'):
        need = 'user'
    return _level_gte(user.get('level', ''), need) and _can_access(user, note_meta or {}, cfg)


def _locked(path, note=True):
    """A 423 response if `path` is locked (see _lock_reason), else None."""
    why = _lock_reason(path, note) if path is not None else None
    return (jsonify({'error': f'locked: {why}'}), 423) if why else None


def _find_nb_lock(path) -> 'Path | None':
    """Walk up from path (file or dir) to notebook root; return first .nb-lock found, or None."""
    p = Path(path)
    if p.is_file():
        p = p.parent
    try:
        rel = p.relative_to(NB_DIR)
        if not rel.parts:
            return None
        nb_root = NB_DIR / rel.parts[0]
    except ValueError:
        return None
    cur = p
    while True:
        lk = cur / '.nb-lock'
        if lk.exists():
            return lk
        if cur == nb_root:
            break
        cur = cur.parent
    return None


def _folder_selector_to_dir(selector: str) -> 'Path | None':
    """Convert folder selector (e.g. 'home:tutorial/') to filesystem Path, or None."""
    if ':' not in selector:
        return None
    nb_name, rel = selector.split(':', 1)
    if not _safe_notebook(nb_name):
        return None
    rel = rel.strip('/')
    # Normalised and confined to the named notebook: 'home:../.users' must not reach .users
    # (folder move / copy / lock use this; found 2026-10-05).
    base = Path(os.path.normpath(NB_DIR / nb_name))
    p = Path(os.path.normpath(base / rel)) if rel else base
    try:
        p.relative_to(base)
    except ValueError:
        return None
    return p if p.is_dir() else None


def _rebuild_dir_indexes(root: Path):
    """Write .index files throughout root from filesystem state (tmp+rename to avoid inode glitch)."""
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        children = list(dirnames) + sorted(f for f in filenames if not f.startswith('.'))
        content = '\n'.join(children) + '\n' if children else ''
        tmp = dp / '.index.tmp'
        tmp.write_text(content)
        tmp.rename(dp / '.index')


def _sidecar_parent(fname: str) -> str | None:
    """If fname is an annotation sidecar, return the parent filename. Otherwise None."""
    m = _SIDECAR_RE.match(fname or '')
    return m.group(1) if m else None


@app.route('/api/note/annotation-template')
def api_annotation_template():
    selector = request.args.get('selector', '').strip()
    if not selector:
        return jsonify({'content': None})
    path_r = run_nb('show', selector, '--path')
    if not nb_ok(path_r):
        return jsonify({'content': None})
    fpath   = Path(path_r['stdout'].strip())
    tmpl    = fpath.parent / '.template-annotation.md'
    if not tmpl.exists():
        return jsonify({'content': None})
    raw = tmpl.read_text(errors='replace')
    # Resolve {{title}} from the note's own frontmatter
    title_m = re.search(r'^title:\s*(.+)$', fpath.read_text(errors='replace'), re.MULTILINE)
    title   = title_m.group(1).strip() if title_m else ''
    return jsonify({'content': _resolve_template_vars(raw, title=title)})


def _normalize_constraint(val) -> str:
    """Normalise a constraint value to the string format expected by the JS widget renderer.

    Accepts:
      Legacy strings:  'select a,b,c' | 'bool' | 'area' | 'date' | 'text'
      Inheritance ref: 'scene.loc' — dot-notation reference to a parent note field;
                       passed through as-is; JS and nb-constraints.sh handle it
      Rich dicts:      {widget: select, values: [...]}  or  {type: enum, values: [...]}
                       {type: multiline}  →  'area'
                       {type: integer|string}  →  'text'
    """
    if isinstance(val, str):
        return val.strip()   # 'scene.loc', 'select D,N', 'bool' — all pass through
    if isinstance(val, dict):
        widget = str(val.get('widget') or val.get('type') or 'text').strip()
        if widget in ('select', 'enum'):
            values = val.get('values', [])
            return 'select ' + ','.join(str(v) for v in values)
        if widget == 'multiline':
            return 'area'
        if widget in ('integer', 'string'):
            return 'text'
        return widget   # 'bool', 'date', 'area', 'text' pass through
    return 'text'


def _load_constraints(note_path: Path) -> dict:
    """Return constraint map for a note, normalised to JS widget string format.

    Two sources, merged in priority order (higher priority wins):
      1. Legacy .constraints.md files — walk from notebook root down to note folder
      2. constraints: section in folder config (.{foldername}.md) — via _folder_config()

    This allows gradual migration: add constraints: to folder configs and they
    automatically override the corresponding .constraints.md entries.
    Constraint values are always returned as strings (e.g. 'select a,b,c', 'bool').
    """
    # ── Step 1: legacy .constraints.md walk-up (lower priority) ──────────────
    dirs = []
    p = note_path.parent
    while True:
        dirs.append(p)
        try:
            rel = p.relative_to(NB_DIR)
            if len(rel.parts) <= 1:
                break
        except ValueError:
            break
        p = p.parent

    merged = {}
    for d in reversed(dirs):   # root → folder; deeper entries win
        cf = d / '.constraints.md'
        if not cf.exists():
            continue
        try:
            meta, _ = parse_frontmatter(cf.read_text(errors='replace'))
            merged.update({k: str(v) for k, v in meta.items() if k and v is not None})
        except Exception:
            pass

    # ── Step 2: folder config constraints: section (higher priority) ─────────
    try:
        notebook = note_path.relative_to(NB_DIR).parts[0]
        cfg = _folder_config(notebook, note_path)
        for k, v in (cfg.get('constraints') or {}).items():
            if v is not None:
                merged[k] = _normalize_constraint(v)
    except Exception:
        pass

    return merged


@app.route('/api/note/constraints')
def api_note_constraints():
    selector = request.args.get('selector', '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    fpath = _resolve_to_nb_path(selector)   # no nb run for a plain path (invariants 67, 72)
    if fpath is None:
        return jsonify({'error': 'not found'}), 404
    return jsonify(_load_constraints(fpath))


def _normalize_constraints_map(raw):
    """{key: constraint_spec} -> {key: {'widget': ..., 'required': ...}}."""
    result = {}
    for k, v in (raw or {}).items():
        required = bool(v.get('required')) if isinstance(v, dict) else False
        result[k] = {'widget': _normalize_constraint(v), 'required': required}
    return result

@app.route('/api/note/constraints-full')
def api_note_constraints_full():
    """Constraints from a note's own folder's .{foldername}.md, normalized to
    the same widget-type string /api/note/constraints already produces (reuses
    _normalize_constraint -- same select/area/bool/date/text handling, so this
    can't drift from what the Frontmatter Changes panel renders), but paired
    with required: alongside each one instead of dropping it. Consumers that
    need more than widget typing -- e.g. a fill-in-all-fields modal that has
    to know which fields are required to show even when blank -- use this;
    /api/note/constraints (unchanged) still serves the existing FM panel.

    Deliberately reads only the immediate folder's own dotfile, not the full
    cascade _folder_config/_load_constraints merge -- constraints: is
    dict-valued and merges key-by-key across levels, which pulled in
    unrelated inherited fields (a service-pack client:/billing_type: schema)
    when tried against _folder_config. A folder-specific schema like
    items/.items.md should show exactly what it declares, nothing inherited.

    A note's own frontmatter may then layer on top of that folder-level
    result -- fenced to just note + immediate folder, deliberately not
    reopening the general cascade above for the same contamination reason:
      constraints:      per-key OVERRIDE (a key here replaces the folder's
                         declaration for that same key, same "nearest wins"
                         shape as help:/help_add: elsewhere in this file)
      constraints_add:  per-key ADD ONLY -- ignored for any key the folder
                         (or the note's own constraints: above) already governs
    """
    selector = request.args.get('selector', '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    if selector.startswith('/'):
        # Absolute path selector — same per-note rules api_note's own
        # absolute-path branch applies (this mirrors it deliberately, so it
        # needs the same access check, not a blanket floor). See
        # _can_access_abs_path.
        user = session.get('user', {})
        if not _can_access_abs_path(user, Path(selector)):
            return jsonify({'error': 'forbidden'}), 403
        fpath = Path(selector)
        if not fpath.exists():
            return jsonify({'error': 'not found'}), 404
    else:
        fpath = _resolve_to_nb_path(selector)   # no nb run for a plain path (invariants 67, 72)
        if fpath is None:
            return jsonify({'error': 'not found'}), 404

    result = {}
    folder_cfg_path = fpath.parent / f'.{fpath.parent.name}.md'
    if folder_cfg_path.exists():
        try:
            folder_meta, _ = parse_frontmatter(folder_cfg_path.read_text(errors='replace'))
        except Exception as e:
            return jsonify({'error': str(e)}), 500
        result = _normalize_constraints_map(folder_meta.get('constraints'))

    try:
        note_meta, _ = parse_frontmatter(fpath.read_text(errors='replace'))
    except Exception:
        note_meta = {}
    result.update(_normalize_constraints_map(note_meta.get('constraints')))
    for k, v in _normalize_constraints_map(note_meta.get('constraints_add')).items():
        result.setdefault(k, v)

    return jsonify(result)


@app.route('/api/note/annotate', methods=['POST', 'DELETE'])
def api_note_annotate():
    selector = request.args.get('selector', '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400

    _p = _resolve_to_nb_path(selector)   # no nb run for a plain path (invariant 72)
    if _p is None:
        return jsonify({'error': 'not found'}), 404
    fpath = str(_p)
    ap    = _annotation_path(fpath)

    note_notebook = _notebook_for_path(Path(fpath))
    nb_meta = _folder_config(note_notebook, fpath) if note_notebook else {}
    try:
        note_meta, _ = parse_frontmatter(Path(fpath).read_text(errors='replace'))
    except OSError:
        note_meta = {}
    ann_meta = {}
    if ap.exists():
        try:
            ann_meta, _ = parse_frontmatter(ap.read_text(errors='replace'))
        except Exception:
            ann_meta = {}

    user = session.get('user', {})
    if not _can_write_annotation(user, note_meta, ann_meta, nb_meta):
        return jsonify({'error': 'forbidden'}), 403
    # The annotation is locked with its note (folder lock or the note's lock: yes, djp 2026-10-07)
    # and can carry its own lock: yes in its frontmatter (it has its own access: too, invariant 62)
    blocked = _locked(Path(fpath))
    if blocked:
        return blocked
    if re.match(r'^(yes|on|true|1)$', str(ann_meta.get('lock') or '').strip(), re.I):
        # saving it without lock: is the unlock, for whoever may lock here (an annotation has no Unlock button)
        new_meta = {}
        if request.method == 'POST':
            try:
                new_meta, _ = parse_frontmatter(str((request.get_json(silent=True) or {}).get('content', '')))
            except Exception:
                new_meta = {}
        lifting = (request.method == 'POST' and _may_lock(user, note_notebook, Path(fpath), note_meta)
                   and not re.match(r'^(yes|on|true|1)$', str(new_meta.get('lock') or '').strip(), re.I))
        if not lifting:
            return jsonify({'error': 'locked: this annotation is locked (lock: yes) -- whoever may '
                                     'lock here can unlock it by saving it without lock:'}), 423

    def _bust_sidecar_cache():
        _sidecar_scan_cache.clear()

    if request.method == 'DELETE':
        if ap.exists():
            ap.unlink()
            _bust_sidecar_cache()
        return jsonify({'ok': True})

    # POST — write annotation
    data    = request.get_json(silent=True) or {}
    content = data.get('content', '').strip()
    if not content:
        if ap.exists():
            ap.unlink()
            _bust_sidecar_cache()
        return jsonify({'ok': True, 'annotation': None})

    existed = ap.exists()
    ap.write_text(content + '\n')
    if not existed:
        _bust_sidecar_cache()   # new sidecar file; invalidate scan list
    return jsonify({'ok': True, 'annotation': content})


# ---------------------------------------------------------------------------
# API: Today (nb daily)
# ---------------------------------------------------------------------------

@app.route('/api/today')
def api_today():
    """Return today's daily log content. nb daily prints it; path via --last."""
    # Run nb daily with no args — displays today's log (creates if missing)
    r = run_nb('daily')
    if not nb_ok(r):
        return jsonify({'error': r['stderr']}), 500
    # Resolve path of the most-recently-modified item (today's log)
    path_r = run_nb('show', 'home:--last', '--path')
    if not nb_ok(path_r):
        path_r = run_nb('show', '--last', '--path')
    fpath = path_r['stdout'].strip() if nb_ok(path_r) else ''
    # Read file directly for clean content
    if fpath and Path(fpath).exists():
        raw = Path(fpath).read_text(errors='replace')
    else:
        raw = r['stdout']
    meta, body = parse_frontmatter(raw)
    return jsonify({
        'raw':  raw,
        'body': body,
        'meta': meta,
        'path': fpath,
    })


@app.route('/api/today', methods=['POST'])
def api_today_append():
    """Append a timestamped entry to today's log."""
    data    = request.get_json() or {}
    content = data.get('content', '').strip()
    if not content:
        return jsonify({'error': 'content required'}), 400
    r = run_nb('daily', content)
    return jsonify({'success': nb_ok(r), 'stderr': r['stderr']})


# ---------------------------------------------------------------------------
# API: Create note
# ---------------------------------------------------------------------------

def _create_folder(notebook, parent, name):
    """Make <notebook>:<parent>/<name>/ the way `nb folders add` does (the folder with an empty
    .index, each new level listed in its parent's .index, one commit), without running nb: nb
    reads `nb folders add docs:archive` as `nb docs:archive`, its archive-this-notebook command,
    and the same for any top-level folder named after an nb subcommand (todo, list, status...),
    in every command form. Found live 2026-10-06; test_create_folder.py."""
    nb_root = NB_DIR / notebook
    parts = [p for p in f'{parent}/{name}'.split('/') if p]
    if (not nb_root.is_dir() or not name or
            any(p in ('.', '..') or p.startswith('.') for p in parts)):
        return jsonify({'error': 'invalid folder name'}), 400
    target = nb_root.joinpath(*parts)
    if target.exists():
        return jsonify({'error': 'already exists'}), 409
    changed, here = [], nb_root
    for part in parts:
        index = here / '.index'
        sub = here / part
        if not sub.is_dir():
            sub.mkdir()
            (sub / '.index').touch()
            changed.append(str((sub / '.index').relative_to(nb_root)))
        listed = index.read_text().splitlines() if index.exists() else []
        if part not in listed:
            with open(index, 'a') as f:
                f.write(part + '\n')
            changed.append(str(index.relative_to(nb_root)))
        here = sub
    rel = '/'.join(parts)
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add', '--', *changed], cwd=str(nb_root), capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', f'[nb] Add: {rel}'],
                   cwd=str(nb_root), capture_output=True, env=env)
    # `folder`, not `selector`: the Add forms open it as a folder, not as a note
    return jsonify({'success': True, 'output': f'Added: {notebook}:{rel}/',
                    'notebook': notebook, 'folder': rel})


@app.route('/api/notes', methods=['POST'])
def api_create_note():
    data     = request.get_json() or {}
    notebook = data.get('notebook', 'home')
    folder   = data.get('folder', '')
    title    = data.get('title', '')
    content  = data.get('content', '')
    tags     = data.get('tags', [])
    ntype    = data.get('type', 'note')   # note | bookmark | todo

    user = session.get('user', {})
    if _is_dot_notebook(notebook):
        if not _level_gte(user.get('level', ''), _dot_level(notebook, write=True)):
            return jsonify({'error': 'forbidden'}), 403
        filename = re.sub(r'[^\w\-.]', '_', title or 'note').strip('_') + '.md'
        fpath = NB_DIR / notebook / filename
        try:
            fpath.write_text(content or '')
        except OSError as e:
            return jsonify({'error': str(e)}), 500
        return jsonify({'success': True, 'selector': f'{notebook}:{filename}'})

    if not _can_write(user, None, notebook=notebook):
        return jsonify({'error': 'forbidden'}), 403
    if _safe_notebook(notebook):
        _dest = NB_DIR / notebook / folder if folder and '..' not in folder.split('/') else NB_DIR / notebook
        blocked = _locked(_dest, note=False)
        if blocked:
            return blocked

    target = f"{notebook}:" + (f"{folder}/" if folder else '')

    template_path = data.get('template_path', '').strip()
    # Arbitrary custom {{field}} substitution beyond the builtin set (title/
    # tags/content/date/...) -- e.g. a scaffolding wizard's own collected form
    # values. See _resolve_template_vars's own docstring for the placeholder
    # shapes this supports ({{field}}, {{field|default}}, {{field:opt1|opt2}}).
    extra_vars = data.get('vars')
    if extra_vars is not None and not isinstance(extra_vars, dict):
        return jsonify({'error': 'vars must be an object'}), 400

    if ntype == 'bookmark':
        url = data.get('url', '')
        if not url:
            return jsonify({'error': 'url required for bookmark'}), 400
        args = [target, url]
        if tags:  args += ['--tags', ','.join(tags)]
        if title: args += ['--title', title]
        if data.get('comment'): args += ['--comment', data['comment']]
        if data.get('quote'):   args += ['--quote',   data['quote']]
        r = run_nb('bookmark', *args)
    elif ntype == 'todo':
        # target already carries notebook + folder (see above) — pass it
        # ahead of 'todo add' the same way note/bookmark/folder do, so the
        # todo lands in the current folder instead of at notebook root.
        args = [target, 'todo', 'add', title or 'New todo']
        if tags:  args += ['--tags', ','.join(tags)]
        r = run_nb(*args)
    elif ntype == 'folder':
        return _create_folder(notebook, folder, (title or 'newfolder').strip().strip('/'))
    elif ntype == 'notebook':
        user = session.get('user', {})
        if not _level_gte(user.get('level', ''), 'admin'):
            return jsonify({'error': 'forbidden'}), 403
        nb_name = re.sub(r'[^\w\-]', '_', (title or 'notebook').strip()).strip('_')
        r = run_nb('notebooks', 'add', nb_name)
        if nb_ok(r):
            nb_root = NB_DIR / nb_name
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            seed_files = []
            index_path = nb_root / '.index'
            for tpl_name, fname in [
                ('dashboard.md', f'{nb_name}.md'),
                ('dotfile.md',   f'.{nb_name}.md'),
            ]:
                tpl_path = NB_DIR / '.templates' / tpl_name
                if tpl_path.exists():
                    seeded = _resolve_template_vars(
                        tpl_path.read_text(errors='replace'), title=nb_name)
                    (nb_root / fname).write_text(seeded)
                    with open(index_path, 'a') as f:
                        f.write(fname + '\n')
                    seed_files.append(fname)
            if seed_files:
                subprocess.run(['git', 'add', '.index'] + seed_files,
                               cwd=str(nb_root), capture_output=True, env=env)
                subprocess.run(['git', 'commit', '-m', f'[nb] Seed: {", ".join(seed_files)}'],
                               cwd=str(nb_root), capture_output=True, env=env)
            return jsonify({'success': True, 'output': strip_ansi(r['stdout']),
                            'selector': f'{nb_name}:{nb_name}.md'})
    else:
        # Resolve template vars in Python so {{date}}, {{weather}} etc. work
        # for any template, not just daily-template.
        template_content = data.get('template_content', '').strip()
        note_content = content or '\n'
        if template_path:
            tp = Path(template_path)
            try:
                tp.relative_to(NB_DIR)
                if tp.exists():
                    note_content = _resolve_template_vars(
                        tp.read_text(errors='replace'),
                        title=title,
                        tags=' '.join(f'#{t}' for t in tags) if tags else '',
                        content=content or '',
                        extra_vars=extra_vars,
                    )
            except (ValueError, OSError):
                pass
        elif template_content:
            note_content = _resolve_template_vars(
                template_content,
                title=title,
                tags=' '.join(f'#{t}' for t in tags) if tags else '',
                content=content or '',
                extra_vars=extra_vars,
            )

        using_template = bool(template_path or template_content)

        # Read prepend_date from config chain (notebook → folder)
        _cfg = _notebook_config(notebook)
        if folder:
            _leaf = folder.split('/')[-1]
            _fcfg_path = NB_DIR / notebook / folder / f'.{_leaf}.md'
            if _fcfg_path.exists():
                try:
                    _fcfg_meta, _ = parse_frontmatter(_fcfg_path.read_text())
                    _cfg = _merge_configs(_cfg, _fcfg_meta)
                except Exception:
                    pass
        _pd = _cfg.get('prepend_date', True)
        prepend_date = str(_pd).lower() not in ('false', '0', 'no', 'off')

        explicit_filename = data.get('filename', '').strip()
        if explicit_filename:
            # Caller supplies exact filename (e.g. cine Ctrl+[ shot creation)
            if not explicit_filename.endswith('.md'):
                explicit_filename += '.md'
            note_filename = explicit_filename
        else:
            slug = re.sub(r'[^\w]+', '_', title or 'note').strip('_').lower()
            # Detect dotfile templates: type: dotfile in FM → prepend '.' to filename
            dot_prefix = ''
            if note_content.lstrip().startswith('---'):
                try:
                    _tpl_meta, _ = parse_frontmatter(note_content)
                    if _tpl_meta.get('type') == 'dotfile':
                        dot_prefix = '.'
                except Exception:
                    pass
            # Timestamp prefix for casual root-level notes; suppressed by config,
            # folder context, or template (template = structured, needs stable URL).
            if folder or using_template or not prepend_date:
                if dot_prefix:
                    # Dotfile convention: .{ScopeName}.md — case-preserved from scope
                    scope_name = folder.split('/')[-1] if folder else notebook
                    note_filename = f'.{scope_name}.md'
                else:
                    note_filename = f"{slug}.md"
            else:
                note_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{slug}.md"

        # When content starts with YAML frontmatter, nb CLI's --content corrupts
        # it (strips <a href= tags, reorders blocks). Write directly to disk instead.
        if note_content.lstrip().startswith('---'):
            nb_root = NB_DIR / notebook
            note_dir = nb_root / folder if folder else nb_root
            note_dir.mkdir(parents=True, exist_ok=True)
            note_path = note_dir / note_filename
            if note_path.exists():
                return jsonify({'error': f'A note named {note_filename!r} already exists in this location'}), 409
            note_path.write_text(note_content)
            rel_in_nb = note_path.relative_to(nb_root)
            # Write to the folder's own .index (not the root .index)
            index_path = note_dir / '.index'
            index_rel  = index_path.relative_to(nb_root)
            with open(index_path, 'a') as f:
                f.write(note_filename + '\n')
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            subprocess.run(['git', 'add', str(rel_in_nb), str(index_rel)],
                           cwd=str(nb_root), capture_output=True, env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb] Added: {note_filename}'],
                           cwd=str(nb_root), capture_output=True, env=env)
            rel = f'{folder}/{note_filename}' if folder else note_filename
            return jsonify({'success': True, 'output': f'Added: {note_filename}',
                            'selector': f'{notebook}:{rel}'})

        args = ['add', target]
        # Skip --title when a template is used: {{title}} is already substituted
        # into the content, and nb prepending "# Title\n\n" breaks YAML frontmatter.
        if title and not using_template:
            args += ['--title', title]
        args += ['--content', note_content]
        if tags:    args += ['--tags', ','.join(tags)]
        args += ['--filename', note_filename]
        r = run_nb(*args)
        if nb_ok(r):
            # We control the filename, so build the selector directly — avoids
            # parsing nb's ID-based output which won't match filename selectors in the list.
            rel = f'{folder}/{note_filename}' if folder else note_filename
            return jsonify({'success': True, 'output': strip_ansi(r['stdout']),
                            'selector': f'{notebook}:{rel}'})

    if not nb_ok(r):
        return jsonify({'success': False, 'error': r['stderr']}), 400
    # nb colorizes this summary line (e.g. `todo add`/`bookmark add`) and
    # never suppresses it (invariant 46) -- strip ANSI before parsing, not
    # just before display, or the extracted selector carries escape codes.
    m = re.search(r'\[([^\]]+)\]', strip_ansi(r['stdout']))
    selector = m.group(1) if m else None
    if selector and ':' not in selector:
        selector = f'{notebook}:{selector}'
    return jsonify({'success': True, 'output': strip_ansi(r['stdout']),
                    'selector': selector})


# ---------------------------------------------------------------------------
# Edit-session tracking (advisory "in use" indicator, not a real lock)
# ---------------------------------------------------------------------------
#
# In-memory only -- correct and sufficient for this app's current single-
# process gunicorn model (one worker, gthread; see Containerfile's own CMD
# comment on why module-level state already assumes this everywhere else).
# Would NOT be visible across processes if this ever moves to multiple
# workers -- a non-issue today, worth revisiting if that ever changes.
#
# Deliberately advisory, not a real lock: registering/renewing always wins
# (a deliberate "Edit anyway" click is expected to just take over the slot,
# never be refused), and a missed release (crashed tab, closed browser, lost
# network) self-heals via _EDIT_SESSION_TTL rather than sticking forever.
# This does NOT prevent two people from actually saving over each other --
# it only reduces the odds by surfacing the collision before it happens. See
# CLAUDE.md's concurrency discussion for the fuller design rationale.
_EDIT_SESSION_TTL = 90  # seconds since last heartbeat before an entry expires
_active_edits = {}          # selector -> {'username', 'name', 'started_at', 'last_seen'}
_active_edits_lock = threading.Lock()


def _edit_session_get(selector):
    """Live editing-session info for selector, or None. Lazily purges a
    stale (no heartbeat within _EDIT_SESSION_TTL) entry on read."""
    with _active_edits_lock:
        entry = _active_edits.get(selector)
        if entry is None:
            return None
        if time.time() - entry['last_seen'] > _EDIT_SESSION_TTL:
            del _active_edits[selector]
            return None
        return dict(entry)


def _edit_session_touch(selector, user):
    """Register/renew `user` as the active editor of `selector`."""
    username = user.get('username', '')
    now = time.time()
    with _active_edits_lock:
        existing = _active_edits.get(selector)
        same_live_holder = (existing and existing.get('username') == username
                             and now - existing['last_seen'] <= _EDIT_SESSION_TTL)
        _active_edits[selector] = {
            'username':   username,
            'name':       user.get('name') or username,
            'started_at': existing['started_at'] if same_live_holder else now,
            'last_seen':  now,
        }
        return dict(_active_edits[selector])


def _edit_session_release(selector, user):
    """Release `user`'s own editing-session claim on `selector`, if held."""
    with _active_edits_lock:
        entry = _active_edits.get(selector)
        if entry and entry.get('username') == user.get('username', ''):
            del _active_edits[selector]


@app.route('/api/note/edit-session', methods=['POST'])
def api_note_edit_session_start():
    """Advisory "someone is editing this" signal -- called once when the
    editor opens, then periodically (heartbeat) while it stays open.
    Body: {"selector": "..."}
    """
    data     = request.get_json(silent=True) or {}
    selector = data.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    user = session.get('user', {})
    if not _can_write(user, selector):
        return jsonify({'error': 'forbidden'}), 403
    entry = _edit_session_touch(selector, user)
    return jsonify({
        'editing_by':           entry['username'],
        'editing_display_name': entry['name'],
        'editing_since':        entry['started_at'],
    })


@app.route('/api/note/edit-session', methods=['DELETE'])
def api_note_edit_session_end():
    """Release the caller's own edit-session claim on `selector`, if held.
    Best-effort -- called on Save/Cancel/navigate-away; a missed call just
    expires naturally via _EDIT_SESSION_TTL."""
    data     = request.get_json(silent=True) or {}
    selector = data.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    user = session.get('user', {})
    if not user:
        return jsonify({'error': 'forbidden'}), 403
    _edit_session_release(selector, user)
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# API: Edit note
# ---------------------------------------------------------------------------

def _split_raw(text: str) -> tuple:
    """(frontmatter block with its --- lines, body); ('', text) when there is none."""
    if text.startswith('---\n'):
        end = text.find('\n---\n', 3)
        if end != -1:
            return text[:end + 5], text[end + 5:]
    return '', text


def _merge_save(base: str, current: str, mine: str):
    """What to write when the editor started from `base`, the file now holds `current` and the
    editor has `mine`: (text, merged), or None when both sides changed the same part (a
    conflict). The parts are the frontmatter and the body; trailing newlines don't count."""
    same = lambda a, b: a.rstrip('\n') == b.rstrip('\n')
    if same(current, base):
        return mine, False
    if same(mine, base):
        return current, False                       # nothing of mine changed: keep theirs
    (bf, bb), (cf, cb), (mf, mb) = _split_raw(base), _split_raw(current), _split_raw(mine)
    if same(cb, bb) and mf == bf:                   # they changed the frontmatter, I the body
        return cf + mb, True
    if cf == bf and same(mb, bb):                   # they changed the body, I the frontmatter
        return mf + cb, True
    return None


@app.route('/api/note', methods=['PUT'])
def api_edit_note():
    data     = request.get_json() or {}
    selector = data.get('selector', '')
    content  = data.get('content')
    append   = data.get('append')
    prepend  = data.get('prepend')

    if not selector:
        return jsonify({'error': 'selector required'}), 400

    user = session.get('user', {})

    # Special case: .nb:.nb.md → global config file (mirrors api_note GET handling)
    if selector == '.nb:.nb.md':
        if not _level_gte(user.get('level', ''), 'admin'):
            return jsonify({'error': 'forbidden'}), 403
        selector = str(NB_DIR / '.nb.md')

    # Resolve dotfolder selectors to absolute paths so the existing path-write code handles them
    dot_path = _dot_selector_to_path(selector)
    if dot_path is not None:
        if not _level_gte(user.get('level', ''), _dot_level(selector.partition(':')[0], write=True)):
            return jsonify({'error': 'forbidden'}), 403
        selector = str(dot_path)
    elif selector.startswith('/'):
        # Absolute path selector — same access rules the GET side (api_note)
        # now applies via _can_access_abs_path, at the 'write' floor. Without
        # this, any authenticated user could overwrite an existing file
        # anywhere the process can write, e.g. their own .users/<username>.md
        # (privilege escalation) or a .checks/*.sh script, regardless of
        # whose notebook it actually belongs to.
        if not _can_access_abs_path(user, Path(selector), write=True):
            return jsonify({'error': 'forbidden'}), 403
    else:
        # Regular note — enforce per-note access
        if not _can_write(user, selector):
            return jsonify({'error': 'forbidden'}), 403
    blocked = _locked(Path(selector) if selector.startswith('/') else _resolve_to_nb_path(selector))
    if blocked:
        return blocked

    if append is not None:
        if selector.startswith('/'):
            try:
                p = Path(selector)
                p.write_text(p.read_text() + '\n' + append)
                return jsonify({'success': True, 'stderr': ''})
            except OSError as e:
                return jsonify({'error': str(e)}), 500
        r = run_nb('edit', selector, '--content', append)
        return jsonify({'success': nb_ok(r), 'stderr': r['stderr']})

    if prepend is not None:
        if selector.startswith('/'):
            try:
                p = Path(selector)
                p.write_text(prepend + '\n' + p.read_text())
                return jsonify({'success': True, 'stderr': ''})
            except OSError as e:
                return jsonify({'error': str(e)}), 500
        r = run_nb('edit', selector, '--content', prepend, '--prepend')
        return jsonify({'success': nb_ok(r), 'stderr': r['stderr']})

    if content is None:
        return jsonify({'error': 'content, append, or prepend required'}), 400

    # Direct write — nb edit --content --overwrite silently truncates content that
    # starts with YAML frontmatter (---) due to an nb CLI bug. Write the file
    # directly and commit, exactly as api_create_note does for frontmatter notes.
    if selector.startswith('/'):
        note_path = Path(selector)
        if not note_path.is_file():
            return jsonify({'error': 'not found'}), 404
    else:
        note_path = _resolve_to_nb_path(selector)   # no nb run for a plain path (invariant 72)
        if note_path is None or not note_path.is_file():
            return jsonify({'error': 'not found'}), 404

    # A save never silently undoes a change made while you were editing (M7, 2026-11-04: a
    # task hook rewrote tw_status, then the editor wrote pending back). `base` is the text the
    # editor started from; without it (other writers, "save mine anyway") this writes as before.
    base = data.get('base')
    merged = False
    if isinstance(base, str):
        try:
            current = note_path.read_text(errors='replace')
        except OSError:
            current = None
        if current is not None:
            outcome = _merge_save(base, current, content)
            if outcome is None:
                return jsonify({'error': 'changed while you were editing', 'conflict': True,
                                'current': current}), 409
            content, merged = outcome

    try:
        _old_text = note_path.read_text(errors='replace')      # its tw: before (link on save)
    except OSError:
        _old_text = ''
    try:
        note_path.write_text(content)
        # this note's cached check results are stale now (they're kept 30 s per script and
        # note; a fixed problem kept showing its warning until they expired, 2026-10-07)
        for _k in [k for k in _check_cache if k[1] == selector]:
            _check_cache.pop(_k, None)
    except OSError as e:
        return jsonify({'error': str(e)}), 500

    nb_root = note_path.parent
    # Walk up to find the notebook root (contains .git)
    p = note_path.parent
    while p != p.parent:
        if (p / '.git').is_dir():
            nb_root = p
            break
        p = p.parent

    regen_cache_rel = _maybe_auto_regen_org_source(note_path, nb_root)

    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    rel = note_path.relative_to(nb_root)
    subprocess.run(['git', 'add', str(rel)], cwd=str(nb_root),
                   capture_output=True, env=env)
    if regen_cache_rel:
        subprocess.run(['git', 'add', regen_cache_rel], cwd=str(nb_root),
                       capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', f'[nb] Edit: {note_path.name}'],
                   cwd=str(nb_root), capture_output=True, env=env)

    tw_link = _link_new_tw_refs(note_path, _old_text, content, user)
    return jsonify({'success': True, 'stderr': '', **({'merged': True} if merged else {}),
                    **({'tw_link': tw_link} if tw_link else {})})


# ---------------------------------------------------------------------------
# API: Decrypt / re-encrypt encrypted notes (openssl AES-256-CBC)
# ---------------------------------------------------------------------------

@app.route('/api/note/decrypt', methods=['POST'])
def api_decrypt_note():
    data     = request.get_json() or {}
    selector = data.get('selector', '')
    password = data.get('password', '')
    if not selector or not password:
        return jsonify({'error': 'selector and password required'}), 400
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': 'not found'}), 404
    if _place_refusal(session.get('user', {}), fpath.parent, write=False):
        return jsonify({'error': 'forbidden'}), 403
    if not fpath.name.endswith('.enc'):
        return jsonify({'error': 'not an encrypted file'}), 400
    decrypted, err = _decrypt_note_payload(fpath.read_bytes(), password)
    if err:
        return jsonify({'error': 'wrong password'}), 401
    return jsonify({'content': decrypted.decode('utf-8', errors='replace')})


@app.route('/api/note/encrypted', methods=['PUT'])
def api_save_encrypted_note():
    data     = request.get_json() or {}
    selector = data.get('selector', '')
    password = data.get('password', '')
    content  = data.get('content', '')
    if not selector or not password:
        return jsonify({'error': 'selector and password required'}), 400
    if not _can_write(session.get('user', {}), selector):
        return jsonify({'error': 'forbidden'}), 403
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': 'not found'}), 404
    blocked = _locked(fpath)
    if blocked:
        return blocked
    if not fpath.name.endswith('.enc'):
        return jsonify({'error': 'not an encrypted file'}), 400
    tmp = Path(tempfile.mktemp(suffix='.enc.tmp', dir=str(fpath.parent)))
    try:
        encrypted, enc_err = _encrypt_payload(content.encode('utf-8'), password)
        if enc_err:
            return jsonify({'error': 'encryption failed', 'detail': enc_err}), 500
        tmp.write_bytes(encrypted)
        tmp.replace(fpath)
        rel      = fpath.relative_to(NB_DIR)
        nb_dir   = NB_DIR / rel.parts[0]
        rel_in_nb = fpath.relative_to(nb_dir)
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        subprocess.run(['git', 'add', str(rel_in_nb)],
                       cwd=str(nb_dir), capture_output=True, env=env)
        subprocess.run(['git', 'commit', '-m', f'Updated {fpath.name}'],
                       cwd=str(nb_dir), capture_output=True, env=env)
        return jsonify({'success': True})
    except Exception as e:
        tmp.unlink(missing_ok=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/note/new-encrypted', methods=['POST'])
def api_create_encrypted_note():
    data     = request.get_json() or {}
    notebook = data.get('notebook', 'home')
    folder   = data.get('folder', '')
    title    = data.get('title', '') or 'Encrypted note'
    tags     = data.get('tags', [])
    content  = data.get('content', '')
    password = data.get('password', '')

    if not password:
        return jsonify({'error': 'password required'}), 400

    nb_root = NB_DIR / notebook
    if not nb_root.is_dir():
        return jsonify({'error': f'notebook {notebook!r} not found'}), 404

    note_dir = nb_root / folder if folder else nb_root
    blocked = _locked(note_dir, note=False)
    if blocked:
        return blocked
    note_dir.mkdir(parents=True, exist_ok=True)

    # Build markdown body same as nb add --title / --tags
    parts = [f'# {title}', '']
    if tags:
        parts.append(' '.join(f'#{t}' for t in tags))
        parts.append('')
    if content:
        parts.append(content)
    note_text = '\n'.join(parts)

    # Filename must not reveal the title — the whole point of encrypting the
    # note is that its subject isn't disclosed. Use an opaque timestamp +
    # random suffix rather than a slug of the title (which used to leak into
    # git history, .index, and every file listing even though the body was
    # encrypted).
    dated_filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(3)}.md.enc"
    fpath = note_dir / dated_filename
    tmp   = Path(tempfile.mktemp(suffix='.enc.tmp', dir=str(note_dir)))
    try:
        encrypted, enc_err = _encrypt_payload(note_text.encode('utf-8'), password)
        if enc_err:
            return jsonify({'error': 'encryption failed', 'detail': enc_err}), 500
        tmp.write_bytes(encrypted)
        tmp.replace(fpath)

        # Append to nb's .index so the file gets a numeric ID
        rel_in_nb = fpath.relative_to(nb_root)
        index_path = nb_root / '.index'
        with open(index_path, 'a') as f:
            f.write(str(rel_in_nb) + '\n')

        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        subprocess.run(['git', 'add', str(rel_in_nb), '.index'],
                       cwd=str(nb_root), capture_output=True, env=env)
        subprocess.run(['git', 'commit', '-m', f'Added {dated_filename}'],
                       cwd=str(nb_root), capture_output=True, env=env)

        return jsonify({'success': True, 'selector': f'{notebook}:{dated_filename}'})
    except Exception as e:
        tmp.unlink(missing_ok=True)
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# API: Delete note
# ---------------------------------------------------------------------------

@app.route('/api/note', methods=['DELETE'])
def api_delete_note():
    selector = request.args.get('selector', '')
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    user = session.get('user', {})
    dot_path = _dot_selector_to_path(selector)
    if dot_path is not None:
        if not _level_gte(user.get('level', ''), _dot_level(selector.partition(':')[0], write=True)):
            return jsonify({'error': 'forbidden'}), 403
        try:
            dot_path.unlink()
            return jsonify({'success': True, 'stderr': ''})
        except OSError as e:
            return jsonify({'error': str(e)}), 500
    if not _can_write(user, selector):
        return jsonify({'error': 'forbidden'}), 403
    blocked = _locked(_resolve_to_nb_path(selector))
    if blocked:
        return blocked
    r = run_nb('delete', selector, '--force')
    return jsonify({'success': nb_ok(r), 'stderr': r['stderr']})


# ---------------------------------------------------------------------------
# API: Todo toggle (do / undo)
# ---------------------------------------------------------------------------

@app.route('/api/todo', methods=['POST'])
def api_todo_toggle():
    data     = request.get_json() or {}
    selector = data.get('selector', '')
    done     = data.get('done', True)
    task_num = data.get('task', None)
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    user = session.get('user', {})
    if not _can_write(user, selector):
        return jsonify({'error': 'forbidden'}), 403
    blocked = _locked(_resolve_to_nb_path(selector))
    if blocked:
        return blocked
    cmd = 'do' if done else 'undo'
    args = [cmd, selector]
    if task_num is not None:
        args.append(str(task_num))
    r = run_nb(*args)
    return jsonify({'success': nb_ok(r), 'stderr': r['stderr']})


# ---------------------------------------------------------------------------
# API: Search tags
# ---------------------------------------------------------------------------

@app.route('/api/tags')
def api_tags():
    notebook = request.args.get('notebook', '')
    args = ['--tags'] if not notebook else [f'{notebook}:', '--tags']
    r = run_nb('list', *args)
    tags = [strip_ansi(t).strip().lstrip('#') for t in r['stdout'].splitlines() if t.strip()]
    return jsonify({'tags': sorted(set(tags))})


# ---------------------------------------------------------------------------
# API: Git log (recent commits for Done-with-commit UI)
# ---------------------------------------------------------------------------

@app.route('/api/git/show')
def api_git_show():
    """Look up a commit hash across known git repos and return formatted details."""
    h = request.args.get('hash', '').strip()
    if not re.match(r'^[0-9a-f]{7,40}$', h):
        return jsonify({'error': 'invalid hash'}), 400

    # Search: nb-web dir first, then each notebook (nb uses git for version control)
    search_dirs = [Path(__file__).parent]
    try:
        for d in NB_DIR.iterdir():
            if d.is_dir() and not d.name.startswith('.') and (d / '.git').exists():
                search_dirs.append(d)
    except Exception:
        pass

    for repo in search_dirs:
        try:
            r = subprocess.run(
                ['git', 'show', '-s',
                 '--format=commit %H%nauthor %an%ndate   %ad%n%n    %s%n%n%b',
                 '--date=short', h],
                capture_output=True, text=True, cwd=str(repo), timeout=5,
            )
            if r.returncode != 0 or not r.stdout.strip():
                continue
            # Append brief file-change stat
            stat_r = subprocess.run(
                ['git', 'show', '--stat', '--format=', h],
                capture_output=True, text=True, cwd=str(repo), timeout=5,
            )
            stat = stat_r.stdout.strip() if stat_r.returncode == 0 else ''
            text = r.stdout.strip()
            if stat:
                text += '\n\n' + stat
            return jsonify({'text': text, 'repo': repo.name})
        except Exception:
            continue

    return jsonify({'error': f'Commit {h} not found in known repos'}), 404


@app.route('/api/git/log')
def api_git_log():
    n = min(int(request.args.get('n', 8)), 20)
    try:
        result = subprocess.run(
            ['git', 'log', f'-{n}', '--format=%h\t%s\t%cd', '--date=short', '--abbrev=8'],
            capture_output=True, text=True,
            cwd=str(Path(__file__).parent),
        )
        commits = []
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split('\t', 2)
            commits.append({
                'hash':    parts[0] if len(parts) > 0 else '',
                'subject': parts[1] if len(parts) > 1 else '',
                'date':    parts[2] if len(parts) > 2 else '',
            })
        return jsonify({'commits': commits})
    except Exception as e:
        return jsonify({'commits': [], 'error': str(e)})


# ---------------------------------------------------------------------------
# API: Sync
# ---------------------------------------------------------------------------

@app.route('/api/nb/sync/status')
def api_nb_sync_status():
    """Unpushed commits + dirty files for one nb notebook."""
    notebook = request.args.get('notebook', '').strip()
    if not notebook or notebook == '_all':
        return jsonify({'changes': 0, 'has_remote': False, 'unpushed': 0, 'files': []})
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir() or not (nb_path / '.git').exists():
        return jsonify({'changes': 0, 'has_remote': False, 'unpushed': 0, 'files': []})
    env = {**os.environ, 'NO_COLOR': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_PAGER': 'cat'}
    remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                              cwd=str(nb_path), timeout=5, env=env)
    has_remote = bool(remote_r.stdout.strip())
    if not has_remote:
        default_remote = (_effective_setting('default_git_remote') or '').strip()
        return jsonify({'changes': 0, 'has_remote': False, 'unpushed': 0, 'files': [],
                        'default_remote': default_remote})
    unpushed = 0
    # Use origin/<notebook> explicitly — tracking branch may point at master:master
    up_r = subprocess.run(['git', 'rev-list', f'origin/{notebook}..HEAD', '--count'],
                          capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env)
    if up_r.returncode == 0:
        try: unpushed = int(up_r.stdout.strip())
        except: pass
    pending_commits = []
    if unpushed:
        log_r = subprocess.run(
            ['git', 'log', f'origin/{notebook}..HEAD', '--format=%h\t%s\t%cr'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env)
        for line in log_r.stdout.splitlines():
            parts = line.split('\t', 2)
            if len(parts) == 3:
                pending_commits.append({'hash': parts[0], 'subject': parts[1], 'age': parts[2]})
    dirty_r = subprocess.run(['git', 'status', '--porcelain'],
                             capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env)
    files = [{'status': l[:2].strip(), 'path': l[3:].strip()}
             for l in dirty_r.stdout.splitlines() if l.strip()]
    return jsonify({'changes': unpushed + len(files), 'has_remote': has_remote,
                    'unpushed': unpushed, 'files': files, 'pending_commits': pending_commits})


def _git_run_killable(args, cwd, timeout, env):
    """subprocess.run-alike for git pull/push specifically: on timeout, kills
    the whole process group, not just the immediate `git` PID.

    subprocess.run(..., timeout=N) only ever kills the direct child -- but
    `git push`/`pull` over SSH spawns `ssh` as ITS OWN child to handle the
    network transport, and a hung/slow connection means the timeout fires on
    `git` while `ssh` is orphaned and keeps running, invisible to the caller.
    Found live, 2026-07-19: a single Codeberg SSH hiccup (rare but real --
    the same class of transient network blip that also briefly failed one
    manual `git push` earlier tonight) turned a normal notebook sync into a
    30s hang, and the gunicorn *worker itself* crashed (SIGPIPE) shortly
    after -- most plausibly the orphaned `ssh` eventually writing to a pipe
    Python had already closed. `start_new_session=True` makes the child (and
    anything it spawns) its own process group, so `os.killpg` on timeout
    actually reaches `ssh` too, not just `git`.
    """
    proc = subprocess.Popen(args, cwd=cwd, env=env, start_new_session=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()  # reap, avoid a zombie
        raise


def _sync_station():
    """This station's name for conflict copies: gittw.device from ~/.task/local.rc (as m-sync
    reads it), else 'nb-web'."""
    try:
        for line in (Path.home() / '.task' / 'local.rc').read_text().splitlines():
            m = re.match(r'\s*gittw\.device\s*=\s*([\w.-]{1,64})\s*$', line)
            if m:
                return m.group(1)
    except OSError:
        pass
    return 'nb-web'


def _conflict_copy_name(nb_path, rel, station):
    """notes/plan.md -> notes/plan.conflict-yoga.md (-2, -3 ... when taken), as m-sync names them."""
    p = Path(rel)
    stem, ext = (p.stem, p.suffix) if p.suffix and p.stem else (p.name, '')
    n, name = 1, f'{stem}.conflict-{station}{ext}'
    while (nb_path / p.parent / name).exists():
        n += 1
        name = f'{stem}.conflict-{station}-{n}{ext}'
    return str(p.parent / name) if str(p.parent) != '.' else name


def _resolve_sync_conflicts(nb_path, notebook, git_env):
    """The pull stopped on conflicts (djp 2026-11-05: Sync left the half-done merge, and the
    next nb run committed its markers into a note). As m-sync does: the remote's version keeps
    each name, this station's goes to a conflict copy; deleted there and changed here keeps this
    station's. Commits the merge. Returns [(note, its copy)], or None when it isn't a conflict
    (the merge is then undone)."""
    g = lambda *a: subprocess.run(['git', *a], capture_output=True, cwd=str(nb_path), env=git_env, timeout=30)
    files = [f for f in g('diff', '--name-only', '--diff-filter=U', '-z').stdout.decode().split('\0') if f]
    if not files:
        g('merge', '--abort')
        return None
    station, copies = _sync_station(), []
    for f in files:
        ours, theirs = g('show', f':2:{f}'), g('show', f':3:{f}')
        if theirs.returncode == 0:
            if ours.returncode == 0:
                copy = _conflict_copy_name(nb_path, f, station)
                (nb_path / copy).write_bytes(ours.stdout)
                g('add', '--', copy)
                copies.append((f, copy))
            (nb_path / f).write_bytes(theirs.stdout)
            g('add', '--', f)
        elif ours.returncode == 0:              # deleted there, changed here: keep this station's
            (nb_path / f).write_bytes(ours.stdout)
            g('add', '--', f)
        else:
            g('rm', '-q', '--cached', '--', f)
    word = '1 conflict copy' if len(copies) == 1 else f'{len(copies)} conflict copies'
    r = g('commit', '-q', '--no-edit', '-m', f'[nb-web] Merge origin/{notebook}: {word} from {station}')
    if r.returncode != 0:
        g('merge', '--abort')
        return None
    return copies


def _sync_one_notebook(notebook, message=''):
    """Core sync logic for one notebook: commit optional message, pull, push,
    verify. Returns (success, no_remote, output_str). Factored out of
    api_sync so /api/sync's notebook='_all' path (and anything else that
    wants to sync a notebook programmatically) can reuse it directly rather
    than looping HTTP calls back into the same process."""
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir() or not (nb_path / '.git').exists():
        return False, False, f'Notebook "{notebook}" not found.'

    git_env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0',
               'GIT_ASKPASS': '/bin/true', 'NO_COLOR': '1', 'GIT_PAGER': 'cat'}

    remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                              cwd=str(nb_path), timeout=5, env=git_env)
    if not remote_r.stdout.strip():
        return False, True, (
            f'No remote configured for notebook "{notebook}".\n\n'
            f'Notes are committed locally — nothing is lost.\n\n'
            f'To push to a remote, go to Settings → Git and run git-wire,\n'
            f'or run:  nb {notebook}:remote set <git-url>'
        )

    lines = []
    git_push_ok = False

    # nb's .index is one filename per line: two stations adding notes both keep theirs (m-sync too)
    attrs = nb_path / '.git' / 'info' / 'attributes'
    try:
        attrs.parent.mkdir(parents=True, exist_ok=True)
        if '/.index merge=union' not in (attrs.read_text() if attrs.exists() else '').splitlines():
            with open(attrs, 'a') as f:
                f.write('/.index merge=union\n')
    except OSError:
        pass

    # Optional pre-commit with user message
    if message:
        cr = subprocess.run(
            ['git', 'commit', '-a', '-m', message],
            capture_output=True, text=True, cwd=str(nb_path), env=git_env,
        )
        if cr.returncode == 0:
            lines.append(f'Committed: {message}')
        elif 'nothing to commit' not in cr.stdout + cr.stderr:
            lines.append(cr.stderr.strip() or cr.stdout.strip())

    # Pull remote notebook branch first
    try:
        pull_r = _git_run_killable(
            ['git', 'pull', '--no-rebase', '--no-edit', 'origin', notebook],
            cwd=str(nb_path), timeout=30, env=git_env,
        )
    except subprocess.TimeoutExpired:
        lines.append('Pull timed out after 30s')
        return False, False, '\n'.join(lines)

    copies = []
    if pull_r.returncode != 0 and (nb_path / '.git' / 'MERGE_HEAD').exists():
        # stopped mid-merge: resolve it as m-sync does, or undo it; never leave it half done
        copies = _resolve_sync_conflicts(nb_path, notebook, git_env)
        if copies is None:
            lines.append(f'Pull failed, merge undone: {pull_r.stderr.strip() or pull_r.stdout.strip()}')
            return False, False, '\n'.join(lines)
        pull_r = subprocess.CompletedProcess(pull_r.args, 0, pull_r.stdout, '')
        for note, copy in copies:
            lines.append(f"⚠ Conflict in {note}: the remote's version kept; this station's is {copy}")

    if pull_r.returncode != 0:
        pull_combined = pull_r.stderr + pull_r.stdout
        if 'refusing to merge unrelated histories' in pull_combined:
            # Orphan remote branch — local is authoritative, force push
            lines.append(
                f'Remote branch "{notebook}" has unrelated history — '
                f'force-pushing local commits (local is authoritative).'
            )
            try:
                fp_r = _git_run_killable(
                    ['git', 'push', '--force', 'origin', f'HEAD:{notebook}'],
                    cwd=str(nb_path), timeout=30, env=git_env,
                )
                git_push_ok = fp_r.returncode == 0
                msg = fp_r.stderr.strip() or fp_r.stdout.strip() or f'Force-pushed to origin/{notebook}'
                lines.append(msg if git_push_ok else f'Force-push failed: {msg}')
            except subprocess.TimeoutExpired:
                lines.append('Force-push timed out after 30s')
        else:
            lines.append(f'Pull failed: {pull_r.stderr.strip() or pull_r.stdout.strip()}')
        return git_push_ok, False, '\n'.join(lines)

    pull_msg = pull_r.stdout.strip() or pull_r.stderr.strip()
    if pull_msg and pull_msg != 'Already up to date.' and not copies:
        lines.append(pull_msg)

    # Never push conflict markers, whoever wrote them (m-sync's rule)
    changed = subprocess.run(['git', 'diff', '--name-only', '--diff-filter=AM', '-z', f'origin/{notebook}', 'HEAD'],
                             capture_output=True, cwd=str(nb_path), env=git_env, timeout=30)
    marked = []
    for f in (x for x in changed.stdout.decode(errors='replace').split('\0') if x):
        try:
            if re.search(r'^(<<<<<<<|>>>>>>>) ', (nb_path / f).read_text(errors='replace'), re.M):
                marked.append(f)
        except OSError:
            pass
    if marked:
        lines.append(f"Not pushed: conflict markers in {', '.join(marked)}. Choose a version in "
                     f"each, save, and sync again.")
        return False, False, '\n'.join(lines)

    # Push
    try:
        push_r = _git_run_killable(
            ['git', 'push', 'origin', f'HEAD:{notebook}'],
            cwd=str(nb_path), timeout=30, env=git_env,
        )
    except subprocess.TimeoutExpired:
        lines.append('Push timed out after 30s')
        return False, False, '\n'.join(lines)

    if push_r.returncode == 0:
        git_push_ok = True
        lines.append(push_r.stderr.strip() or push_r.stdout.strip() or f'Pushed to origin/{notebook}')
    else:
        lines.append(f'Push failed: {push_r.stderr.strip()}')
        return False, False, '\n'.join(lines)

    # Post-sync integrity check (C): verify no commits left unpushed
    try:
        behind_r = subprocess.run(
            ['git', 'rev-list', f'origin/{notebook}..HEAD', '--count'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=git_env,
        )
        unpushed = int(behind_r.stdout.strip()) if behind_r.returncode == 0 else -1
        if unpushed > 0:
            lines.append(f'⚠ integrity check: {unpushed} commit(s) still unpushed after sync')
            git_push_ok = False
        elif unpushed == 0:
            local_files  = len([f for f in nb_path.iterdir()
                                 if not f.name.startswith('.')])
            lines.append(f'✓ verified: {local_files} files, 0 commits unpushed')
    except Exception:
        pass

    return git_push_ok, False, '\n'.join(lines)


@app.route('/api/sync', methods=['POST'])
def api_sync():
    """Sync one notebook, or every notebook (notebook='_all') — commit
    optional message, pull, push, verify per notebook via explicit git."""
    # It commits, pulls and pushes: `user` and up (invariant 17; it had only the login check,
    # so a guest could sync any notebook in scope, found 2026-11-05)
    if not _level_gte(session.get('user', {}).get('level', ''), 'user'):
        return jsonify({'success': False, 'output': 'Syncing needs a user account or higher.'}), 403
    data     = request.get_json() or {}
    notebook = data.get('notebook', '').strip()
    message  = data.get('message', '').strip()

    if not notebook:
        return jsonify({'success': False, 'output': 'Specify a notebook to sync.'})

    if notebook == '_all':
        results = []
        for entry in sorted(NB_DIR.iterdir()):
            if not entry.is_dir() or entry.name.startswith('.') or not (entry / '.git').exists():
                continue
            nb_name = entry.name
            try:
                _check_notebook(nb_name)
            except ValueError:
                continue  # not a real notebook (scope-restricted or otherwise invalid) — skip silently
            ok, no_remote, output = _sync_one_notebook(nb_name, message='')
            if no_remote:
                continue  # no remote configured — not a failure, just nothing to sync
            results.append({'notebook': nb_name, 'success': ok, 'output': output})
        all_ok = all(r['success'] for r in results) if results else True
        return jsonify({'success': all_ok, 'results': results})

    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'success': False, 'output': str(e)}), 400

    ok, no_remote, output = _sync_one_notebook(notebook, message)
    return jsonify({'success': ok, 'no_remote': no_remote, 'output': output})


@app.route('/api/nb/sync/preview')
def api_nb_sync_preview():
    """Fetch from remote and show incoming/outgoing commits without changing anything."""
    notebook = request.args.get('notebook', '').strip()
    if not notebook:
        return jsonify({'error': 'Notebook required'})
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir() or not (nb_path / '.git').exists():
        return jsonify({'error': f'Notebook "{notebook}" not found'})

    git_env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0',
               'GIT_ASKPASS': '/bin/true', 'NO_COLOR': '1', 'GIT_PAGER': 'cat'}

    remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                              cwd=str(nb_path), timeout=5, env=git_env)
    if not remote_r.stdout.strip():
        return jsonify({'error': 'No remote configured for this notebook.'})

    try:
        subprocess.run(['git', 'fetch', 'origin'], capture_output=True,
                       cwd=str(nb_path), timeout=20, env=git_env)
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Fetch timed out after 20s'})

    fmt = '--format=%h  %s  (%cr)'
    incoming_r = subprocess.run(
        ['git', 'log', f'HEAD..origin/{notebook}', fmt],
        capture_output=True, text=True, cwd=str(nb_path), env=git_env)
    outgoing_r = subprocess.run(
        ['git', 'log', f'origin/{notebook}..HEAD', fmt],
        capture_output=True, text=True, cwd=str(nb_path), env=git_env)
    dirty_r = subprocess.run(
        ['git', 'status', '--porcelain'],
        capture_output=True, text=True, cwd=str(nb_path), env=git_env)

    incoming = incoming_r.stdout.strip()
    outgoing = outgoing_r.stdout.strip()
    dirty    = [l[3:].strip() for l in dirty_r.stdout.splitlines() if l.strip()]

    lines = []
    if incoming:
        n = len(incoming.splitlines())
        lines.append(f'↓ Incoming — {n} commit{"s" if n != 1 else ""} to pull:')
        lines.append(incoming)
    else:
        lines.append('↓ Incoming: none (already up to date)')

    lines.append('')

    if outgoing:
        n = len(outgoing.splitlines())
        lines.append(f'↑ Outgoing — {n} commit{"s" if n != 1 else ""} to push:')
        lines.append(outgoing)
    else:
        lines.append('↑ Outgoing: none')

    if dirty:
        lines.append('')
        lines.append(f'~ Uncommitted: {len(dirty)} file{"s" if len(dirty) != 1 else ""}  '
                     f'(will be committed with sync message if provided)')

    return jsonify({
        'output': '\n'.join(lines),
        'incoming_count': len(incoming.splitlines()) if incoming else 0,
        'outgoing_count': len(outgoing.splitlines()) if outgoing else 0,
    })


@app.route('/api/nb/git-log')
def api_nb_git_log():
    """Git log for a specific nb notebook."""
    notebook = request.args.get('notebook', '').strip()
    n        = min(int(request.args.get('n', 20)), 100)
    if not notebook or notebook == '_all':
        return jsonify({'error': 'Specify a notebook name'})
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir() or not (nb_path / '.git').exists():
        return jsonify({'error': f'Notebook "{notebook}" not found or not a git repo'})
    try:
        env = {**os.environ, 'NO_COLOR': '1', 'GIT_PAGER': 'cat'}
        r = subprocess.run(
            ['git', 'log', f'-{n}', '--format=%h  %s  (%cr)'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=10, env=env,
        )
        remote_r = subprocess.run(
            ['git', 'remote', '-v'], capture_output=True, text=True,
            cwd=str(nb_path), timeout=5, env=env,
        )
        remote_info = remote_r.stdout.strip() or '(no remote configured)'
        header = f'notebook: {notebook}  |  {remote_info}\n{"─" * 60}\n'
        return jsonify({'output': header + (r.stdout or '(no commits)'), 'notebook': notebook})
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/nb/git-wire', methods=['POST'])
def api_nb_git_wire():
    """Configure default remote for all unremoted nb notebooks, branch = notebook name."""
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'error': 'forbidden'}), 403

    default_remote = (_effective_setting('default_git_remote') or '').strip()
    if not default_remote:
        return jsonify({'error': 'No default_git_remote set. Add it in Settings → Git or .nb.md.'})

    env = {**os.environ, 'GIT_PAGER': 'cat', 'NO_COLOR': '1',
           'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/bin/true'}
    try:
        notebooks = sorted(
            d for d in NB_DIR.iterdir()
            if d.is_dir()
            and not d.name.startswith('.')
            and not d.name.startswith('-')
            and (d / '.git').exists()
        )
    except Exception as e:
        return jsonify({'error': str(e)})

    results = []
    for nb_path in notebooks:
        name = nb_path.name
        # This endpoint has no per-notebook target -- it sweeps every
        # un-remoted notebook on the instance to a single shared
        # default_git_remote, so unlike the single-notebook siblings there's
        # no `notebook` request key for _notebook_scope_check to ever see
        # (it fails open for this whole endpoint). Filter here instead: an
        # admin-but-not-tech account shouldn't bulk-push a notebook it
        # couldn't itself open.
        if not _can_access(user, {}, _notebook_config(name)):
            results.append({'notebook': name, 'status': 'skip', 'message': 'access-restricted'})
            continue
        remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                                  cwd=str(nb_path), timeout=5, env=env)
        if remote_r.stdout.strip():
            url_r = subprocess.run(['git', 'remote', 'get-url', 'origin'],
                                   capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env)
            results.append({'notebook': name, 'status': 'skip',
                            'message': f'already configured → {url_r.stdout.strip()}'})
            continue

        add_r = subprocess.run(['git', 'remote', 'add', 'origin', default_remote],
                               capture_output=True, text=True, cwd=str(nb_path), timeout=10, env=env)
        if add_r.returncode != 0:
            results.append({'notebook': name, 'status': 'error', 'message': add_r.stderr.strip()})
            continue

        push_r = subprocess.run(
            ['git', 'push', '--set-upstream', 'origin', f'HEAD:{name}'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=20, env=env,
        )
        if push_r.returncode == 0:
            # Fix the tracking branch so nb sync (and @{u}) uses origin/<name> not origin/master
            subprocess.run(['git', 'config', 'branch.master.merge', f'refs/heads/{name}'],
                           capture_output=True, cwd=str(nb_path), timeout=5, env=env)
            results.append({'notebook': name, 'status': 'ok',
                            'message': f'wired → {default_remote}  (branch: {name})'})
        else:
            subprocess.run(['git', 'remote', 'remove', 'origin'], capture_output=True,
                           cwd=str(nb_path), env=env)
            results.append({'notebook': name, 'status': 'error',
                            'message': (push_r.stderr or push_r.stdout).strip()})

    return jsonify({'results': results})


_RE_GIT_REMOTE_URL = re.compile(
    r'^(https://[\w.\-]+(?::\d+)?/[\w.\-~]+(?:/[\w.\-~]+)*|'   # https://host[:port]/path
    r'ssh://[\w.\-]+@[\w.\-]+(?::\d+)?/[\w.\-~]+(?:/[\w.\-~]+)*|'  # ssh://user@host[:port]/path
    r'[\w.\-]+@[\w.\-]+:[\w.\-~/]+)$'                          # scp-like git@host:path
)

def _valid_git_remote_url(url: str) -> bool:
    """Reject anything but plain https://, ssh://, or scp-like (user@host:path) forms.

    Blocks git transport-helper schemes (ext::, file://, etc.) that would let a
    supplied remote_url run an arbitrary command as the transport for `git push`.
    """
    return bool(_RE_GIT_REMOTE_URL.match(url))


@app.route('/api/nb/wire-notebook', methods=['POST'])
def api_nb_wire_notebook():
    """Connect a single notebook to a remote: add origin, set tracking, push."""
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'success': False, 'output': 'Forbidden — admin access required.'}), 403

    data       = request.get_json() or {}
    notebook   = data.get('notebook', '').strip()
    remote_url = data.get('remote_url', '').strip()

    if not notebook:
        return jsonify({'success': False, 'output': 'Notebook name required.'})
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'success': False, 'output': str(e)}), 400

    nb_path = NB_DIR / notebook
    if not nb_path.is_dir() or not (nb_path / '.git').exists():
        return jsonify({'success': False, 'output': f'Notebook "{notebook}" not found.'})

    default_remote = (_effective_setting('default_git_remote') or '').strip()

    # Below 'tech', remote_url is a fixed use-the-configured-default-only
    # contract, not a free-text field -- a supplied value that doesn't match
    # is rejected outright rather than silently swapped for the default,
    # since accepting an arbitrary URL here means `git push` (full history,
    # ignores nb-web's own access: locks) to wherever the caller names.
    if (remote_url and remote_url != default_remote
            and not _level_gte(user.get('level', ''), 'tech')):
        return jsonify({'success': False,
                        'output': 'Only the configured default remote is allowed for your account level.'}), 403

    if not remote_url:
        remote_url = default_remote
    if not remote_url:
        return jsonify({'success': False,
                        'output': 'No remote URL provided and no default_git_remote set in Settings → Git or .nb.md.'})

    if not _valid_git_remote_url(remote_url):
        return jsonify({'success': False,
                        'output': 'Remote URL rejected — only https://, ssh://, or git@host:path forms are allowed.'}), 400

    git_env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/bin/true',
               'NO_COLOR': '1', 'GIT_PAGER': 'cat', 'GIT_PROTOCOL_FROM_USER': '0'}
    lines = []

    remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                              cwd=str(nb_path), timeout=5, env=git_env)
    already_had_remote = bool(remote_r.stdout.strip())

    if not already_had_remote:
        add_r = subprocess.run(['git', 'remote', 'add', 'origin', remote_url],
                               capture_output=True, text=True, cwd=str(nb_path),
                               timeout=5, env=git_env)
        if add_r.returncode != 0:
            return jsonify({'success': False,
                            'output': f'Failed to add remote: {add_r.stderr.strip()}'})
        lines.append(f'Remote added: {remote_url}')

    # Assert correct tracking config
    subprocess.run(['git', 'config', 'branch.master.merge', f'refs/heads/{notebook}'],
                   cwd=str(nb_path), timeout=5, env=git_env)
    subprocess.run(['git', 'config', 'branch.master.remote', 'origin'],
                   cwd=str(nb_path), timeout=5, env=git_env)

    try:
        push_r = subprocess.run(
            ['git', 'push', '--set-upstream', 'origin', f'HEAD:{notebook}'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=30, env=git_env,
        )
    except subprocess.TimeoutExpired:
        if not already_had_remote:
            subprocess.run(['git', 'remote', 'remove', 'origin'], capture_output=True,
                           cwd=str(nb_path), env=git_env)
        return jsonify({'success': False, 'output': '\n'.join(lines) + '\nPush timed out after 30s'})

    if push_r.returncode == 0:
        lines.append(push_r.stderr.strip() or push_r.stdout.strip() or f'Pushed to origin/{notebook}')
        return jsonify({'success': True, 'output': '\n'.join(lines)})
    else:
        if not already_had_remote:
            subprocess.run(['git', 'remote', 'remove', 'origin'], capture_output=True,
                           cwd=str(nb_path), env=git_env)
        lines.append(f'Push failed: {push_r.stderr.strip()}')
        return jsonify({'success': False, 'output': '\n'.join(lines)})


@app.route('/api/nb/github-create', methods=['POST'])
def api_nb_github_create():
    """Create a new GitHub repo for a notebook via gh CLI, then add remote and push."""
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'success': False, 'output': 'Forbidden — admin access required.'}), 403

    data       = request.get_json() or {}
    notebook   = data.get('notebook', '').strip()
    visibility = data.get('visibility', 'private')

    if not notebook:
        return jsonify({'success': False, 'output': 'Notebook name required.'})
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'success': False, 'output': str(e)}), 400

    if not _can_access(user, {}, _notebook_config(notebook)):
        return jsonify({'success': False, 'output': f'Notebook "{notebook}" is access-restricted.'}), 403

    nb_path = NB_DIR / notebook
    if not nb_path.is_dir() or not (nb_path / '.git').exists():
        return jsonify({'success': False, 'output': f'Notebook "{notebook}" not found or has no git repo.'})

    env = {**os.environ, 'NO_COLOR': '1', 'GIT_TERMINAL_PROMPT': '0',
           'GIT_ASKPASS': '/bin/true', 'GIT_PAGER': 'cat'}
    lines = []

    # Get authenticated GitHub username
    user_r = subprocess.run(['gh', 'api', 'user', '--jq', '.login'],
                            capture_output=True, text=True, timeout=10, env=env)
    if user_r.returncode != 0:
        return jsonify({'success': False,
                        'output': 'gh auth check failed — run: gh auth login\n' + user_r.stderr.strip()})
    username = user_r.stdout.strip()
    full_name = f'{username}/{notebook}'

    # Create the repo
    vis_flag = '--private' if visibility == 'private' else '--public'
    create_r = subprocess.run(['gh', 'repo', 'create', full_name, vis_flag],
                              capture_output=True, text=True, timeout=30, env=env)
    if create_r.returncode != 0:
        return jsonify({'success': False,
                        'output': create_r.stderr.strip() or create_r.stdout.strip() or 'gh repo create failed'})
    lines.append(create_r.stdout.strip() or f'Created {full_name} ({visibility})')

    # Add remote (skip if already exists)
    remote_url = f'git@github.com:{full_name}.git'
    existing_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                                cwd=str(nb_path), timeout=5, env=env)
    if not existing_r.stdout.strip():
        add_r = subprocess.run(['git', 'remote', 'add', 'origin', remote_url],
                               capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env)
        if add_r.returncode != 0:
            return jsonify({'success': False,
                            'output': '\n'.join(lines) + f'\nFailed to add remote: {add_r.stderr.strip()}'})
        lines.append(f'Remote: {remote_url}')

    # Set tracking config
    subprocess.run(['git', 'config', 'branch.master.merge', f'refs/heads/{notebook}'],
                   cwd=str(nb_path), timeout=5, env=env)
    subprocess.run(['git', 'config', 'branch.master.remote', 'origin'],
                   cwd=str(nb_path), timeout=5, env=env)

    # Push
    push_r = subprocess.run(['git', 'push', '--set-upstream', 'origin', f'HEAD:{notebook}'],
                            capture_output=True, text=True, cwd=str(nb_path), timeout=30, env=env)
    if push_r.returncode == 0:
        lines.append(push_r.stderr.strip() or f'Pushed → origin/{notebook}')
        # Set the notebook branch as the default so GitHub doesn't show an empty 'main'
        subprocess.run(
            ['gh', 'api', f'repos/{username}/{notebook}',
             '--method', 'PATCH', '--field', f'default_branch={notebook}'],
            capture_output=True, text=True, timeout=10, env=env)
        lines.append(f'Default branch set to {notebook}')
        return jsonify({'success': True, 'output': '\n'.join(lines)})
    else:
        lines.append(f'Push failed: {push_r.stderr.strip()}')
        # Roll back: remote remove so user can retry
        subprocess.run(['git', 'remote', 'remove', 'origin'], capture_output=True,
                       cwd=str(nb_path), env=env)
        return jsonify({'success': False, 'output': '\n'.join(lines)})


@app.route('/api/nb/delete-notebook', methods=['POST'])
def api_nb_delete_notebook():
    """Delete a notebook locally or its remote branch. Scope must be explicit."""
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'success': False, 'output': 'Forbidden — admin access required.'}), 403

    data     = request.get_json() or {}
    notebook = data.get('notebook', '').strip()
    scope    = data.get('scope', '').strip()  # 'local' or 'remote'

    if not notebook or scope not in ('local', 'remote'):
        return jsonify({'success': False, 'output': 'notebook and scope (local|remote) required.'})
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'success': False, 'output': str(e)}), 400

    # An admin-but-not-tech account can be 'admin' level yet still be locked
    # out of this specific notebook by its own access: config (username lock,
    # or an access: level this account doesn't meet) -- the level gate above
    # only says "admin enough to delete *some* notebook," not this one.
    if not _can_access(user, {}, _notebook_config(notebook)):
        return jsonify({'success': False, 'output': f'Notebook "{notebook}" is access-restricted.'}), 403

    nb_path = NB_DIR / notebook
    git_env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0',
               'GIT_ASKPASS': '/bin/true', 'NO_COLOR': '1', 'GIT_PAGER': 'cat'}

    if scope == 'remote':
        if not nb_path.is_dir() or not (nb_path / '.git').exists():
            return jsonify({'success': False, 'output': f'Notebook "{notebook}" not found locally.'})
        remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                                  cwd=str(nb_path), timeout=5, env=git_env)
        if not remote_r.stdout.strip():
            return jsonify({'success': False, 'output': 'No remote configured for this notebook.'})
        try:
            r = subprocess.run(
                ['git', 'push', 'origin', '--delete', notebook],
                capture_output=True, text=True, cwd=str(nb_path), timeout=30, env=git_env,
            )
        except subprocess.TimeoutExpired:
            return jsonify({'success': False, 'output': 'Timed out after 30s'})
        msg = r.stderr.strip() or r.stdout.strip() or f'Remote branch "{notebook}" deleted.'
        return jsonify({'success': r.returncode == 0, 'output': msg})

    # scope == 'local'
    try:
        with _nb_lock():   # invariant 72
            r = subprocess.run(
                [NB_BIN, 'notebooks', 'delete', notebook, '--force'],
                capture_output=True, text=True, timeout=15,
                env={**os.environ, 'NO_COLOR': '1'},
            )
        msg = r.stdout.strip() or r.stderr.strip() or f'Notebook "{notebook}" deleted.'
        return jsonify({'success': r.returncode == 0, 'output': msg})
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'output': 'Timed out after 15s'})


# ---------------------------------------------------------------------------
# API: Notebook archive (.nbz)

_SKIP_NAMES = frozenset({'.DS_Store', 'Thumbs.db', 'desktop.ini'})
_SKIP_DIRS  = frozenset({'__pycache__', '.mypy_cache', '.ruff_cache'})


def _encrypt_payload(data: bytes, password: str) -> tuple:
    """Encrypt bytes with AES-256-CBC. Returns (encrypted_bytes, None) or (None, error)."""
    proc = subprocess.run(
        ['openssl', 'enc', '-aes-256-cbc', '-pbkdf2', '-salt', '-pass', f'pass:{password}'],
        input=data, capture_output=True, timeout=60,
    )
    if proc.returncode != 0:
        return None, proc.stderr.decode(errors='replace').strip()
    return proc.stdout, None


def _decrypt_payload(data: bytes, password: str) -> tuple:
    """Decrypt AES-256-CBC bytes. Returns (decrypted_bytes, None) or (None, error)."""
    proc = subprocess.run(
        ['openssl', 'enc', '-d', '-aes-256-cbc', '-pbkdf2', '-pass', f'pass:{password}'],
        input=data, capture_output=True, timeout=60,
    )
    if proc.returncode != 0:
        return None, 'Wrong password or corrupted archive.'
    return proc.stdout, None


def _decrypt_note_payload(data: bytes, password: str) -> tuple:
    """Decrypt a per-note .md.enc payload. Tries the current -pbkdf2 scheme
    first (same as archive encryption, see _encrypt_payload), then falls
    back to the legacy -md sha256 / -md md5 schemes used by notes encrypted
    before the KDF unification (2026-07-14) so old notes stay readable.
    Returns (decrypted_bytes, None) or (None, error)."""
    decrypted, err = _decrypt_payload(data, password)
    if not err:
        return decrypted, None
    for md in ('sha256', 'md5'):
        proc = subprocess.run(
            ['openssl', 'enc', '-d', '-aes-256-cbc', '-md', md, '-pass', f'pass:{password}'],
            input=data, capture_output=True, timeout=10,
        )
        if proc.returncode == 0:
            return proc.stdout, None
    return None, 'Wrong password or corrupted note.'


def _open_nbz_inner(outer_zf: zipfile.ZipFile, password: str = '') -> tuple:
    """Return (inner_zipfile_or_None, error_str) for encrypted archives.

    For unencrypted archives the caller uses outer_zf directly — this is only
    called when meta['encrypted'] is True.  Returns (None, None) when the
    archive is encrypted but no password was provided (caller should prompt).
    """
    try:
        payload = outer_zf.read('payload.enc')
    except KeyError:
        return None, 'Encrypted archive is missing payload.enc.'
    if not password:
        return None, None   # signal: need password
    decrypted, err = _decrypt_payload(payload, password)
    if err:
        return None, err
    try:
        return zipfile.ZipFile(io.BytesIO(decrypted), 'r'), None
    except zipfile.BadZipFile:
        return None, 'Wrong password or corrupted archive.'


@app.route('/api/nb/archive', methods=['POST'])
def api_nb_archive():
    """Create a .nbz notebook archive (notebook content only) and stream it as a download.

    Earlier versions could also bundle plugin JS / check scripts / global templates
    into the archive as an install-time payload. Removed 2026-07-29: those bundles
    were never scoped to the requester and doubled as an executable-file delivery
    path via the matching import options (see the isolation-hardening design doc).
    An archive is notebook content, nothing else.
    """
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'user'):
        return jsonify({'ok': False, 'error': 'forbidden'}), 403

    data              = request.get_json() or {}
    notebook          = data.get('notebook', '').strip()
    includes_git      = bool(data.get('includes_git', False))
    description       = str(data.get('description', '')).strip()
    password          = str(data.get('password', '')).strip()

    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400

    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'ok': False, 'error': f'Notebook "{notebook}" not found.'}), 404

    max_bytes = int(_settings.get('archive_max_file_mb', 50)) * 1024 * 1024

    try:
        with _nb_lock():
            vr = subprocess.run([NB_BIN, '--version'], capture_output=True, text=True, timeout=5)
        parts = vr.stdout.strip().split()
        nb_version = parts[-1] if vr.returncode == 0 and parts else ''
    except Exception:
        nb_version = ''

    note_count = sum(
        1 for p in nb_path.rglob('*.md')
        if p.is_file() and '.git' not in p.relative_to(nb_path).parts
    )

    meta = {
        'format':            2,
        'name':              notebook,
        'archived_at':       datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
        'nb_version':        nb_version,
        'note_count':        note_count,
        'includes_git':      includes_git,
        'encrypted':         bool(password),
        'description':       description,
    }

    date_str = datetime.now().strftime('%Y%m%d')
    filename  = f'{notebook.replace(" ", "-")}-{date_str}.nbz'
    skipped   = []
    nb_meta   = _notebook_config(notebook)

    def _add_notebook_files(zf, skipped):
        # Per-file _can_access check -- a whole-notebook archive previously
        # bypassed individual note access: locks entirely (only OS-housekeeping
        # names were filtered), so any account cleared to archive the notebook
        # at all got every note inside it, including ones locked to a single
        # other username that same account couldn't even open in the UI.
        # .md files carry their own frontmatter (checked against it directly,
        # falling back through _effective_access's own chain to the notebook's
        # access: default); non-.md files (attachments, etc.) have no
        # frontmatter of their own, so they're checked against the notebook
        # default only ({} note_meta).
        for dirpath, dirnames, filenames in os.walk(str(nb_path)):
            dp      = Path(dirpath)
            rel_dir = dp.relative_to(nb_path)
            parts_d = rel_dir.parts
            if not includes_git and parts_d and parts_d[0] == '.git':
                dirnames.clear(); continue
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for fname in filenames:
                if fname in _SKIP_NAMES: continue
                fpath = dp / fname
                rel   = rel_dir / fname
                note_meta = {}
                if fname.endswith('.md'):
                    try:
                        note_meta, _ = parse_frontmatter(fpath.read_text(errors='replace'))
                    except Exception:
                        note_meta = {}
                if not _can_access(user, note_meta, nb_meta):
                    skipped.append(str(rel)); continue
                try:
                    if fpath.stat().st_size > max_bytes:
                        skipped.append(str(rel)); continue
                    zf.write(str(fpath), f'{notebook}/{rel}')
                except Exception:
                    skipped.append(str(rel))

    out_buf = io.BytesIO()
    if password:
        # Encrypted format: only the notebook notes are private.
        inner_buf = io.BytesIO()
        with zipfile.ZipFile(inner_buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as inner_zf:
            _add_notebook_files(inner_zf, skipped)
        inner_buf.seek(0)
        encrypted_payload, enc_err = _encrypt_payload(inner_buf.read(), password)
        if enc_err:
            return jsonify({'ok': False, 'error': f'Encryption failed: {enc_err}'}), 500
        with zipfile.ZipFile(out_buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as ozf:
            ozf.writestr('.nb_archive', json.dumps(meta, indent=2))
            ozf.writestr('payload.enc', encrypted_payload)
    else:
        with zipfile.ZipFile(out_buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr(f'{notebook}/.nb_archive', json.dumps(meta, indent=2))
            _add_notebook_files(zf, skipped)

    out_buf.seek(0)
    resp = send_file(out_buf, mimetype='application/zip',
                     as_attachment=True, download_name=filename)
    if skipped:
        resp.headers['X-Nb-Skipped'] = ','.join(skipped[:20])
    return resp


# ---------------------------------------------------------------------------
# API: Notebook import (.nbz)

@app.route('/api/nb/import-preview', methods=['POST'])
def api_nb_import_preview():
    """Read .nb_archive metadata from a .nbz upload without extracting."""
    f = request.files.get('archive')
    if not f:
        return jsonify({'ok': False, 'error': 'No file provided.'}), 400
    try:
        buf = io.BytesIO(f.read())
        with zipfile.ZipFile(buf, 'r') as outer_zf:
            names = outer_zf.namelist()
            meta_name = next(
                (n for n in names if n.endswith('/.nb_archive') or n == '.nb_archive'),
                None,
            )
            if not meta_name:
                return jsonify({'ok': False, 'error': 'Not a valid .nbz archive (missing .nb_archive).'}), 400

            meta     = json.loads(outer_zf.read(meta_name))
            notebook = meta.get('name') or meta_name.split('/')[0]
            conflict = (NB_DIR / notebook).is_dir()

            return jsonify({
                'ok':        True,
                'meta':      meta,
                'notebook':  notebook,
                'conflict':  conflict,
                'suggested': (notebook + '-import') if conflict else notebook,
            })
    except zipfile.BadZipFile:
        return jsonify({'ok': False, 'error': 'Not a valid zip file.'}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/nb/import-dry-run', methods=['POST'])
def api_nb_import_dry_run():
    """Simulate a notebook import and return what would happen — no files written."""
    f = request.files.get('archive')
    if not f:
        return jsonify({'ok': False, 'error': 'No file provided.'}), 400

    name_override = request.form.get('name', '').strip()
    password      = (request.form.get('password') or '').strip()

    try:
        buf = io.BytesIO(f.read())
        with zipfile.ZipFile(buf, 'r') as outer_zf:
            names     = outer_zf.namelist()
            meta_name = next(
                (n for n in names if n.endswith('/.nb_archive') or n == '.nb_archive'), None
            )
            if not meta_name:
                return jsonify({'ok': False, 'error': 'Not a valid .nbz archive.'}), 400

            meta     = json.loads(outer_zf.read(meta_name))
            src_name = meta.get('name') or meta_name.split('/')[0]
            notebook = name_override or src_name

            prefix      = src_name + '/'
            nb_dest     = NB_DIR / notebook
            nb_conflict = nb_dest.exists()

            # For encrypted archives, notebook files are in payload.enc.
            if meta.get('encrypted'):
                if password:
                    inner_zf, err = _open_nbz_inner(outer_zf, password)
                    if err:
                        return jsonify({'ok': False, 'encrypted': True, 'error': err}), 400
                    nb_names = inner_zf.namelist()
                else:
                    nb_names = []
            else:
                nb_names = [n for n in outer_zf.namelist() if n.startswith(prefix)]

            nb_files = [n for n in nb_names if n.startswith(prefix) and not n.endswith('/')]

    except zipfile.BadZipFile:
        return jsonify({'ok': False, 'error': 'Not a valid zip file.'}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

    return jsonify({
        'ok':                True,
        'notebook':          notebook,
        'notebook_conflict': nb_conflict,
        'notebook_dest':     str(nb_dest),
        'notebook_files':    len(nb_files),
    })


@app.route('/api/nb/import', methods=['POST'])
def api_nb_import():
    """Extract a .nbz archive into ~/.nb/ as a notebook — notebook content only.

    Earlier versions accepted install_plugins/install_checks/install_templates
    form fields that copied archive-bundled files into ~/.nb/.checks/,
    ~/.nb/.templates/, and the plugins directory — including chmod'd-executable
    check scripts. Removed 2026-07-29: that was an arbitrary-file-write (and,
    via /api/check/run, arbitrary-command-execution) primitive available to any
    authenticated account. See the isolation-hardening design doc. Import now
    only ever writes into the new notebook's own directory.
    """
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'user'):
        return jsonify({'ok': False, 'error': 'forbidden'}), 403

    f             = request.files.get('archive')
    name_override = request.form.get('name', '').strip()
    password      = (request.form.get('password') or '').strip()
    if not f:
        return jsonify({'ok': False, 'error': 'No file provided.'}), 400

    dest = None

    try:
        buf = io.BytesIO(f.read())
        with zipfile.ZipFile(buf, 'r') as outer_zf:
            names     = outer_zf.namelist()
            meta_name = next(
                (n for n in names if n.endswith('/.nb_archive') or n == '.nb_archive'),
                None,
            )
            if not meta_name:
                return jsonify({'ok': False, 'error': 'Not a valid .nbz archive.'}), 400

            meta     = json.loads(outer_zf.read(meta_name))
            src_name = meta.get('name') or meta_name.split('/')[0]
            notebook = name_override or src_name

            try:
                _check_notebook(notebook)
            except ValueError as e:
                return jsonify({'ok': False, 'error': str(e)}), 400

            dest = NB_DIR / notebook
            if dest.exists():
                return jsonify({'ok': False, 'error': f'Notebook "{notebook}" already exists.', 'conflict': True}), 409

            prefix = src_name + '/'

            # Notebook extraction — encrypted archives use inner zip, unencrypted use outer
            if meta.get('encrypted'):
                if not password:
                    return jsonify({'ok': False, 'encrypted': True, 'error': 'Archive is encrypted — provide password.'}), 400
                nb_zf, err = _open_nbz_inner(outer_zf, password)
                if err:
                    return jsonify({'ok': False, 'encrypted': True, 'error': err}), 400
            else:
                nb_zf = outer_zf

            dest_resolved = dest.resolve()
            dest.mkdir(parents=True)
            for item in nb_zf.infolist():
                if item.is_dir() or not item.filename.startswith(prefix):
                    continue
                if item.filename == meta_name:
                    continue
                rel = item.filename[len(prefix):]
                if not rel or rel.startswith('/'):
                    continue
                target = dest / rel
                try:
                    target.resolve().relative_to(dest_resolved)
                except ValueError:
                    # Archive member path (e.g. containing "..") would land outside
                    # the notebook's own directory — skip it (Zip Slip containment).
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(nb_zf.read(item.filename))

    except zipfile.BadZipFile:
        if dest and dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        return jsonify({'ok': False, 'error': 'Not a valid zip file.'}), 400
    except Exception as e:
        if dest and dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        return jsonify({'ok': False, 'error': str(e)}), 500

    # Ownership + scope hand-off — only for accounts already scope-restricted
    # (non-empty notebooks:). An unrestricted account (djp, Lena — empty
    # notebooks:) already sees every notebook via _notebook_scope_check's
    # fail-open path; stamping access: on the notebook would lock non-tech
    # admins out of an import they didn't personally make, and appending to
    # notebooks: would newly *restrict* an until-now-unrestricted account
    # rather than grant it anything. For a scope-restricted importer (the
    # actual self-service beta case) both are required: without the access:
    # stamp, any other unrestricted account can see the import (bystander
    # leak); without the notebooks: entry, the importer's own next request
    # 403s on _notebook_scope_check before ever reaching _can_access.
    if user.get('notebooks'):
        nb_cfg_path = dest / f'.{notebook}.md'
        nb_meta, nb_body = {}, ''
        if nb_cfg_path.exists():
            try:
                nb_meta, nb_body = parse_frontmatter(nb_cfg_path.read_text())
            except Exception:
                nb_meta, nb_body = {}, ''
        nb_meta['access'] = user['username']
        fm_lines = '\n'.join(f'{k}: {_yaml.dump(v, default_flow_style=True).strip()}' for k, v in nb_meta.items())
        nb_cfg_path.write_text(f'---\n{fm_lines}\n---\n{nb_body}', encoding='utf-8')

        user_path = USERS_DIR / f"{user['username']}.md"
        if user_path.exists():
            try:
                u_meta, u_body = parse_frontmatter(user_path.read_text(errors='replace'))
                nbs = list(u_meta.get('notebooks') or [])
                if notebook not in nbs:
                    nbs.append(notebook)
                    u_meta['notebooks'] = nbs
                    u_fm_lines = '\n'.join(f'{k}: {_yaml.dump(v, default_flow_style=True).strip()}' for k, v in u_meta.items())
                    user_path.write_text(f'---\n{u_fm_lines}\n---\n{u_body}', encoding='utf-8')
                    s = dict(session['user'])
                    s['notebooks'] = nbs
                    session['user'] = s
            except Exception:
                pass

    # Write import-stamped metadata
    import_meta = {**meta, 'name': notebook,
                   'imported_at': datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')}
    (dest / '.nb_archive').write_text(json.dumps(import_meta, indent=2))

    _nb_index_reconcile(dest)

    if not (dest / '.git').exists():
        git_env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/bin/true'}
        subprocess.run(['git', 'init'],      cwd=str(dest), capture_output=True, env=git_env)
        subprocess.run(['git', 'add', '-A'], cwd=str(dest), capture_output=True, env=git_env)
        subprocess.run(['git', 'commit', '-m', f'[nb] Import: {notebook}'],
                       cwd=str(dest), capture_output=True, env=git_env)

    return jsonify({
        'ok':         True,
        'notebook':   notebook,
        'note_count': meta.get('note_count', '?'),
    })


# ---------------------------------------------------------------------------
# API: Grep — ripgrep with context, structured per-file results
# ---------------------------------------------------------------------------

def _resolve_file_to_note(fpath_str, user=None):
    """Resolve a filesystem path to nb note metadata dict, or None. When user is given, a note
    outside that account's scope or access (invariant 79) resolves to None."""
    fpath = Path(fpath_str)
    if not fpath.exists():
        return None
    for nb_dir in NB_DIR.iterdir():
        if not nb_dir.is_dir() or nb_dir.name.startswith('.'):
            continue
        try:
            fpath.relative_to(nb_dir)   # raises ValueError if not under nb_dir
        except ValueError:
            continue
        nb_name = nb_dir.name
        fname   = fpath.name
        idx     = read_index(nb_name)
        note_id = (idx.index(fname) + 1) if fname in idx else None
        try:
            raw = fpath.read_text(errors='replace')
        except OSError:
            return None
        meta, body = parse_frontmatter(raw)
        if user is not None and (not _notebook_in_scope(user, nb_name)
                                 or not _can_access(user, meta, _folder_config(nb_name, fpath))):
            return None
        itype       = classify(fname, nb_name)
        todo_status = None
        if itype == 'todo':
            first = next((l.strip() for l in body.splitlines() if l.strip()), '')
            todo_status = 'closed' if first.startswith('# [x]') else 'open'
        return {
            'notebook':  nb_name,
            'id':        note_id,
            'filename':  fname,
            'selector':  f"{nb_name}:{fname}",
            'title':     note_title(fname, body),
            'type':      itype,
            'indicator': _indicator(itype, todo_status, fpath),
        }
    return None


def _parse_rg_json(stdout, limit=100, user=None):
    """Parse ripgrep --json NDJSON output into per-file result dicts."""
    results = []
    current = None
    for raw_line in stdout.splitlines():
        try:
            obj = json.loads(raw_line)
        except (json.JSONDecodeError, ValueError):
            continue
        t    = obj.get('type')
        data = obj.get('data', {})
        if t == 'begin':
            path = data.get('path', {}).get('text', '')
            current = {'path': path, 'lines': []}
        elif t in ('match', 'context') and current is not None:
            text = data.get('lines', {}).get('text', '').rstrip('\n')
            current['lines'].append({'text': text, 'match': t == 'match'})
        elif t == 'end' and current is not None:
            if current['lines'] and len(results) < limit:
                note = _resolve_file_to_note(current['path'], user=user)
                if note:
                    note['lines'] = current['lines']
                    results.append(note)
            current = None
    return results


@app.route('/api/grep')
def api_grep():
    query    = request.args.get('q', '').strip()
    notebook = request.args.get('notebook', 'home')
    before   = int(request.args.get('B', 0))
    after    = int(request.args.get('A', 0))
    case_sen = request.args.get('sensitive', '0') == '1'
    fixed    = request.args.get('fixed', '0') == '1'
    word     = request.args.get('word', '0') == '1'
    limit    = int(request.args.get('limit', 100))

    if not query:
        return jsonify({'results': []})

    if notebook and notebook != '_all' and not _safe_notebook(notebook):
        return jsonify({'error': 'invalid notebook'}), 400
    search_dir = str(NB_DIR / notebook) if notebook and notebook != '_all' else str(NB_DIR)

    rg_args = ['rg', '--json',
               f'-B{before}', f'-A{after}',
               '--glob=!.git', '--glob=!.index']
    if not case_sen:
        rg_args.append('--smart-case')
    if fixed:
        rg_args.append('--fixed-strings')
    if word:
        rg_args.append('--word-regexp')
    rg_args += ['--', query, search_dir]

    try:
        proc    = subprocess.run(rg_args, capture_output=True, text=True, timeout=30)
        results = _parse_rg_json(proc.stdout, limit, user=session.get('user', {}))
    except FileNotFoundError:
        # rg not available — fall back to plain nb search (no context lines)
        nb_prefix = '' if notebook == '_all' else notebook
        args = ([f'{nb_prefix}:search', query, '--list']
                if nb_prefix else ['search', query, '--list'])
        r = run_nb(*args)
        user = session.get('user', {})
        results = []
        pat = re.compile(r'^\[([^\]]+)\]\s+(.+)$')
        for line in strip_ansi(r['stdout']).splitlines():
            if len(results) >= limit:
                break
            m = pat.match(line.strip())
            if m:
                raw_sel = m.group(1).strip()
                title   = re.sub(r'^[\U00010000-\U0010ffff✔️✅📌🔖🔒📂🌄]+\s*', '',
                                 m.group(2).strip()).strip()
                nb_part = raw_sel.split(':')[0] if ':' in raw_sel else ''
                dp      = _selector_disk_path(raw_sel) if ':' in raw_sel else None
                if not nb_part or dp is None:
                    continue
                try:
                    _m, _ = parse_frontmatter(dp.read_text(errors='replace'))
                except OSError:
                    continue
                if not _notebook_in_scope(user, nb_part) or not _can_access(user, _m, _folder_config(nb_part, dp)):
                    continue  # invariant 79
                results.append({'selector': raw_sel, 'title': title,
                                'type': 'note', 'indicator': '', 'lines': []})

    return jsonify({'results': results})


# ---------------------------------------------------------------------------
# API: nb-config — git repo at ~/.nb/ tracking dotfolders + global templates
# ---------------------------------------------------------------------------

_NB_CONFIG_ENV = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/bin/true',
                  'GIT_PAGER': 'cat', 'NO_COLOR': '1'}

def _nb_config_git(*args, timeout=10):
    return subprocess.run(['git', *args], cwd=str(NB_DIR), capture_output=True,
                          text=True, timeout=timeout, env=_NB_CONFIG_ENV)

def _nb_config_level_check():
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'error': 'Admin access required'}), 403
    return None

@app.route('/api/nb-config/status')
def api_nb_config_status():
    err = _nb_config_level_check()
    if err: return err
    status_r  = _nb_config_git('status', '--porcelain')
    remote_r  = _nb_config_git('remote', 'get-url', 'origin')
    log_r     = _nb_config_git('log', '--oneline', '-1')
    unpushed_r = _nb_config_git('rev-list', 'origin/master..HEAD', '--count')
    files = []
    for line in status_r.stdout.splitlines():
        if line.strip():
            files.append({'status': line[:2].strip(), 'path': line[3:]})
    return jsonify({
        'files':      files,
        'has_remote': remote_r.returncode == 0,
        'remote':     remote_r.stdout.strip() if remote_r.returncode == 0 else '',
        'last_commit': log_r.stdout.strip(),
        'unpushed':   int(unpushed_r.stdout.strip()) if unpushed_r.returncode == 0 else 0,
    })

@app.route('/api/nb-config/commit', methods=['POST'])
def api_nb_config_commit():
    err = _nb_config_level_check()
    if err: return err
    msg = (request.get_json() or {}).get('message', '').strip() or '[nb-config] Update'
    _nb_config_git('add', '.users', '.tools', '.changes', '.images', '.rules', '.templates')
    r = _nb_config_git('commit', '-m', msg)
    return jsonify({'success': r.returncode == 0, 'output': r.stdout + r.stderr})

@app.route('/api/nb-config/sync', methods=['POST'])
def api_nb_config_sync():
    err = _nb_config_level_check()
    if err: return err
    remote_r = _nb_config_git('remote', 'get-url', 'origin')
    if remote_r.returncode != 0:
        return jsonify({'error': 'No remote configured'}), 400
    pull_r = _nb_config_git('pull', '--no-edit', 'origin', 'nb-config', timeout=30)
    push_r = _nb_config_git('push', 'origin', 'HEAD:nb-config', timeout=30)
    return jsonify({
        'success': push_r.returncode == 0,
        'output':  pull_r.stdout + pull_r.stderr + push_r.stdout + push_r.stderr,
    })

@app.route('/api/nb-config/remote', methods=['GET', 'POST'])
def api_nb_config_remote():
    err = _nb_config_level_check()
    if err: return err
    if request.method == 'GET':
        r = _nb_config_git('remote', 'get-url', 'origin')
        return jsonify({'remote': r.stdout.strip() if r.returncode == 0 else ''})
    url = (request.get_json() or {}).get('url', '').strip()
    if not url:
        return jsonify({'error': 'url required'}), 400
    # Replace or add remote
    _nb_config_git('remote', 'remove', 'origin')
    r = _nb_config_git('remote', 'add', 'origin', url)
    return jsonify({'success': r.returncode == 0, 'output': r.stderr})

@app.route('/api/nb-config/log')
def api_nb_config_log():
    err = _nb_config_level_check()
    if err: return err
    r = _nb_config_git('log', '--oneline', '-20')
    return jsonify({'log': r.stdout.strip()})


# ---------------------------------------------------------------------------
# API: System repos — .manifest.md app/plugin/upstream repos, local git
# hygiene only (status + sync). Not a diff/log viewer — every repo already
# has a real remote (github/codeberg); link out to it for anything deeper.
# ---------------------------------------------------------------------------

_REPO_GIT_ENV = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/bin/true',
                 'GIT_PAGER': 'cat', 'NO_COLOR': '1'}

def _repo_git(path, *args, timeout=10):
    return subprocess.run(['git', *args], cwd=str(path), capture_output=True,
                          text=True, timeout=timeout, env=_REPO_GIT_ENV)

def _repo_level_check():
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'Tech access required'}), 403
    return None

def _manifest_repos():
    """Parse .manifest.md's ## Repos CSV section, excluding type=config
    (nb-notes / ~/.nb root has its own section — see api_nb_config_*)."""
    manifest = NB_DIR / '.manifest.md'
    if not manifest.is_file():
        return []
    m = re.search(r'^## Repos\s*$.*?```csv\s*\n(.*?)```', manifest.read_text(), re.S | re.M)
    if not m:
        return []
    lines = [l for l in m.group(1).splitlines() if l.strip()]
    if not lines:
        return []
    return [row for row in csv.DictReader(lines) if row.get('type') != 'config']

# Files graphify may emit into a repo's graphify-out/ dir, keyed by the
# query-string `report=` value the frontend requests. Each generated HTML
# hardcodes a CDN <script src> for its one JS dependency (graphify's own
# templates, not ours to edit at the source) -- _GRAPHIFY_CDN_REWRITES maps
# each report to the exact substring to replace with a local vendored path,
# applied at serve time so it survives every `graphify update`/`label`
# regeneration without needing to re-patch the file itself.
_GRAPHIFY_REPORTS = {
    'graph': 'graph.html',
    'tree': 'GRAPH_TREE.html',
    'callflow': None,  # filename varies by repo (graphify uses the repo's own name) — resolved via glob
}
_GRAPHIFY_CDN_REWRITES = {
    'graph':    [('https://unpkg.com/vis-network@9.1.6/standalone/umd/vis-network.min.js', '/vendor/vis-network.min.js')],
    'tree':     [('https://d3js.org/d3.v7.min.js', '/vendor/d3.v7.min.js')],
    'callflow': [('https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js', '/vendor/mermaid.min.js')],
}

def _graphify_out_dir(repo_path):
    d = repo_path / 'graphify-out'
    return d if d.is_dir() else None

def _graphify_report_path(repo_path, report):
    d = _graphify_out_dir(repo_path)
    if not d:
        return None
    if report == 'callflow':
        matches = sorted(d.glob('*-callflow.html'))
        return matches[0] if matches else None
    fname = _GRAPHIFY_REPORTS.get(report)
    if not fname:
        return None
    f = d / fname
    return f if f.is_file() else None

@app.route('/api/system/repos')
def api_system_repos():
    err = _repo_level_check()
    if err: return err
    repos = []
    for row in _manifest_repos():
        path = Path(os.path.expanduser(row['local']))
        entry = {'name': row['name'], 'type': row['type'], 'local': str(path),
                  'primary': row['primary'], 'mirror': row['mirror'],
                  'upstream': row['upstream'], 'notes': row['notes'],
                  'exists': (path / '.git').is_dir()}
        gdir = _graphify_out_dir(path)
        if gdir:
            entry['graphify'] = {report: _graphify_report_path(path, report) is not None
                                  for report in _GRAPHIFY_REPORTS}
        if entry['exists']:
            status_r = _repo_git(path, 'status', '--porcelain')
            entry['files'] = [{'status': l[:2].strip(), 'path': l[3:]}
                               for l in status_r.stdout.splitlines() if l.strip()]
            branch = _repo_git(path, 'branch', '--show-current').stdout.strip()
            entry['branch'] = branch
            entry['ahead'] = entry['behind'] = 0
            if branch:
                ab_r = _repo_git(path, 'rev-list', '--left-right', '--count',
                                  f'origin/{branch}...HEAD')
                parts = ab_r.stdout.split()
                if ab_r.returncode == 0 and len(parts) == 2:
                    entry['behind'], entry['ahead'] = int(parts[0]), int(parts[1])
        repos.append(entry)
    return jsonify({'repos': repos})

@app.route('/api/system/repos/graphify-view')
def api_system_repos_graphify_view():
    err = _repo_level_check()
    if err: return err
    name = (request.args.get('name') or '').strip()
    report = (request.args.get('report') or '').strip()
    if report not in _GRAPHIFY_REPORTS:
        return jsonify({'error': 'Unknown report'}), 400
    match = next((r for r in _manifest_repos() if r['name'] == name), None)
    if not match:
        return jsonify({'error': 'Unknown repo'}), 404
    repo_path = Path(os.path.expanduser(match['local']))
    report_path = _graphify_report_path(repo_path, report)
    if not report_path:
        return jsonify({'error': 'Report not generated for this repo'}), 404
    html = report_path.read_text()
    for needle, replacement in _GRAPHIFY_CDN_REWRITES.get(report, []):
        html = html.replace(needle, replacement)
    return Response(html, mimetype='text/html')

@app.route('/api/system/repos/sync', methods=['POST'])
def api_system_repos_sync():
    err = _repo_level_check()
    if err: return err
    name = (request.get_json() or {}).get('name', '').strip()
    match = next((r for r in _manifest_repos() if r['name'] == name), None)
    if not match:
        return jsonify({'error': 'Unknown repo'}), 404
    path = Path(os.path.expanduser(match['local']))
    if not (path / '.git').is_dir():
        return jsonify({'error': 'Not a git repo on disk'}), 400
    branch = _repo_git(path, 'branch', '--show-current').stdout.strip()
    if not branch:
        return jsonify({'error': 'Could not determine current branch'}), 400
    pull_r = _repo_git(path, 'pull', '--no-rebase', '--no-edit', 'origin', branch, timeout=30)
    push_r = _repo_git(path, 'push', 'origin', f'HEAD:{branch}', timeout=30)
    return jsonify({
        'success': push_r.returncode == 0,
        'output':  pull_r.stdout + pull_r.stderr + push_r.stdout + push_r.stderr,
    })


# ---------------------------------------------------------------------------
# API: Cal — return structured dated-note entries for a date range
# ---------------------------------------------------------------------------

@app.route('/api/nb/notebooks')
def api_nb_notebooks():
    """List all notebooks with note counts, mtimes, git sync status, and current marker."""
    notebooks = []
    env = {**os.environ, 'NO_COLOR': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_PAGER': 'cat'}
    current_nb = 'home'
    try:
        cur_path = NB_DIR / '.current'
        if cur_path.exists():
            current_nb = cur_path.read_text().strip() or 'home'
    except Exception:
        pass
    try:
        for entry in sorted(NB_DIR.iterdir()):
            if not entry.is_dir() or entry.name.startswith('.'):
                continue
            index_path = entry / '.index'
            count = 0
            mtime = entry.stat().st_mtime
            if index_path.exists():
                lines = [l for l in index_path.read_text().splitlines() if l.strip()]
                count = len(lines)
                mtime = max(mtime, index_path.stat().st_mtime)

            folder_count = sum(1 for c in entry.iterdir()
                               if c.is_dir() and not c.name.startswith('.'))

            has_remote = False
            unpushed   = 0
            if (entry / '.git').exists():
                remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                                          cwd=str(entry), timeout=3, env=env)
                has_remote = bool(remote_r.stdout.strip())
                if has_remote:
                    up_r = subprocess.run(
                        ['git', 'rev-list', f'origin/{entry.name}..HEAD', '--count'],
                        capture_output=True, text=True, cwd=str(entry), timeout=3, env=env)
                    if up_r.returncode == 0:
                        try: unpushed = int(up_r.stdout.strip())
                        except: pass

            website = None
            website_json = entry / '.nb-website.json'
            if website_json.exists():
                try:
                    website = json.loads(website_json.read_text())
                except Exception:
                    website = {}

            cine_json    = entry / '.nb-cine.json'
            hledger_json = entry / '.nb-hledger.json'
            _manifest    = None   # lazy-loaded once if either JSON file is absent

            cine = None
            if cine_json.exists():
                try:
                    cine = json.loads(cine_json.read_text())
                except Exception:
                    cine = {}
            else:
                _manifest = _notebook_config(entry.name)
                cine = _manifest.get('cine') or None

            hledger = None
            if hledger_json.exists():
                try:
                    hledger = json.loads(hledger_json.read_text())
                except Exception:
                    hledger = {}
            else:
                if _manifest is None:
                    _manifest = _notebook_config(entry.name)
                hledger = _manifest.get('hledger') or None

            notebooks.append({
                'name': entry.name, 'count': count, 'mtime': mtime,
                'folder_count': folder_count,
                'has_remote': has_remote, 'unpushed': unpushed,
                'is_current': entry.name == current_nb,
                'website': website,
                'cine': cine,
                'hledger': hledger,
                'locked': (entry / '.nb-lock').exists(),
                'sweep': _sweep_summary(entry.name),
            })
    except Exception as e:
        return jsonify({'error': str(e), 'notebooks': []})
    notebooks.sort(key=lambda n: n['mtime'], reverse=True)
    user = session.get('user', {})
    user_level = user.get('level', '')
    notebooks = [n for n in notebooks
                 if _can_access(user, {}, _notebook_config(n['name']))
                 and _notebook_in_scope(user, n['name'])]
    if _level_gte(user_level, 'admin'):
        for df in DOTFOLDERS:
            df_path = NB_DIR / df
            if not df_path.is_dir() or not _notebook_in_scope(user, df):
                continue
            count = sum(1 for f in df_path.iterdir()
                        if f.is_file() and not f.name.startswith('.'))
            mtime = df_path.stat().st_mtime
            notebooks.append({
                'name': df, 'count': count, 'mtime': mtime,
                'virtual': True, 'dot': True,
                'has_remote': False, 'unpushed': 0, 'folder_count': 0,
                'is_current': False, 'website': None, 'cine': None,
                'hledger': None, 'locked': False,
            })
    return jsonify({'notebooks': notebooks, 'current_notebook': current_nb})


@app.route('/api/website/config', methods=['GET', 'POST'])
def api_website_config():
    notebook = request.args.get('notebook') or (request.get_json() or {}).get('notebook', '')
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    nb_path = NB_DIR / notebook
    cfg_path = nb_path / '.nb-website.json'
    if request.method == 'GET':
        if cfg_path.exists():
            return jsonify(json.loads(cfg_path.read_text()))
        return jsonify({})
    data = {k: v for k, v in (request.get_json() or {}).items() if k != 'notebook'}
    cfg_path.write_text(json.dumps(data, indent=2) + '\n')
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', '-C', str(nb_path), 'add', '.nb-website.json'],
                   capture_output=True, env=env)
    subprocess.run(['git', '-C', str(nb_path), 'commit', '-m', '[nb] Update .nb-website.json'],
                   capture_output=True, env=env)
    return jsonify({'ok': True})


@app.route('/api/website/deploy', methods=['POST'])
def api_website_deploy():
    data = request.get_json() or {}
    notebook = data.get('notebook', '')
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'ok': False, 'output': str(e)}), 400
    cfg_path = NB_DIR / notebook / '.nb-website.json'
    if not cfg_path.exists():
        return jsonify({'ok': False, 'output': 'No .nb-website.json found for this notebook.'})
    try:
        cfg = json.loads(cfg_path.read_text())
    except Exception as e:
        return jsonify({'ok': False, 'output': f'Bad .nb-website.json: {e}'})
    quartz_path = Path(cfg.get('quartz_path', '')).expanduser()
    deploy_cmd  = cfg.get('deploy_command', 'npx quartz sync')
    if not quartz_path.is_dir():
        return jsonify({'ok': False, 'output': f'Quartz path not found: {quartz_path}'})
    # Prepend nvm's node bin so deploy commands (npx quartz) use node v22+
    nvm_node = Path.home() / '.nvm' / 'versions' / 'node'
    node_bins = sorted(nvm_node.glob('*/bin'), reverse=True)  # newest first
    extra_path = ':'.join(str(p) for p in node_bins)
    env = {**os.environ, 'NO_COLOR': '1', 'FORCE_COLOR': '0'}
    if extra_path:
        env['PATH'] = extra_path + ':' + env.get('PATH', '')
    try:
        r = subprocess.run(
            deploy_cmd, shell=True, capture_output=True, text=True,
            cwd=str(quartz_path), timeout=180, env=env
        )
        output = (r.stdout + r.stderr).strip()
        return jsonify({'ok': r.returncode == 0, 'output': output})
    except subprocess.TimeoutExpired:
        return jsonify({'ok': False, 'output': 'Deploy timed out after 3 minutes.'})
    except Exception as e:
        return jsonify({'ok': False, 'output': str(e)})


@app.route('/api/website/summary')
def api_website_summary():
    notebook  = request.args.get('notebook', '')
    summary_path = NB_DIR / notebook / '.nb-website-summary.md'
    if not summary_path.exists():
        return jsonify({'ok': False, 'markdown': ''})
    return jsonify({'ok': True, 'markdown': summary_path.read_text()})


@app.route('/api/nb/plugin-help')
def api_nb_plugin_help():
    """Extract comment-header help text from an installed nb CLI plugin."""
    import re as _re
    name = request.args.get('name', '')
    if not name or '/' in name or '..' in name:
        return jsonify({'ok': False, 'text': ''}), 400
    plugin_path = NB_DIR / '.plugins' / name
    if not plugin_path.exists():
        return jsonify({'ok': False, 'text': ''}), 404

    lines = plugin_path.read_text(errors='replace').splitlines()
    comment_lines = []
    started = False
    for line in lines:
        if line.startswith('#!'):
            continue
        if line.startswith('#'):
            started = True
            comment_lines.append(line)
        elif line.strip() == '' and started:
            comment_lines.append('')
        else:
            if started:
                break

    while comment_lines and comment_lines[-1] == '':
        comment_lines.pop()

    cleaned = []
    for line in comment_lines:
        if _re.match(r'^#{3,}\s*$', line):
            continue
        if line.startswith('# '):
            cleaned.append(line[2:])
        elif line == '#':
            cleaned.append('')
        else:
            cleaned.append(line.lstrip('#').lstrip())

    text = '\n'.join(cleaned).strip()
    return jsonify({'ok': True, 'text': text})


@app.route('/api/nb/file-exists')
def api_nb_file_exists():
    notebook = request.args.get('notebook', '')
    filename = request.args.get('filename', '')
    relpath  = request.args.get('relpath', '')   # full relative path from notebook root (may contain /)
    if not notebook:
        return jsonify({'exists': False}), 400
    nb_path = NB_DIR / notebook
    if relpath:
        path = nb_path / relpath
    elif filename:
        if '/' in filename or '..' in filename:
            return jsonify({'exists': False}), 400
        path = nb_path / filename
    else:
        return jsonify({'exists': False}), 400
    try:
        path.relative_to(nb_path)
    except ValueError:
        return jsonify({'exists': False}), 400
    return jsonify({'exists': path.exists()})


@app.route('/api/nb/create-from-template', methods=['POST'])
def api_nb_create_from_template():
    data     = request.get_json() or {}
    notebook = data.get('notebook', '')
    filename = data.get('filename', '')
    content  = data.get('content', '')
    scope    = data.get('scope', '')  # '' (singleton) | 'notebook' | 'folder:X'

    if not notebook or not filename or '/' in filename or '..' in filename:
        return jsonify({'ok': False, 'error': 'invalid parameters'}), 400
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400

    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'ok': False, 'error': f'notebook not found: {notebook}'}), 404

    # Compute target directory and git-relative path from scope
    if scope.startswith('folder:'):
        folder = scope.split(':', 1)[1].strip('/')
        if not folder or '..' in folder:
            return jsonify({'ok': False, 'error': 'invalid folder in scope'}), 400
        dest_dir  = nb_path / folder / '.templates'
        git_relp  = f'{folder}/.templates/{filename}'
        is_seed   = True
    elif scope == 'notebook':
        dest_dir  = nb_path / '.templates'
        git_relp  = f'.templates/{filename}'
        is_seed   = True
    else:
        dest_dir  = nb_path
        git_relp  = filename
        is_seed   = False

    dest = dest_dir / filename
    try:
        dest.relative_to(nb_path)
    except ValueError:
        return jsonify({'ok': False, 'error': 'path traversal rejected'}), 400

    if dest.exists():
        return jsonify({'ok': False, 'error': f'{filename} already exists'}), 409

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding='utf-8')

    if not is_seed:
        # Singleton notes live in the notebook root — register with nb's index.
        # `nb index add <basename> <folder-path>` is purely positional (confirmed
        # directly in nb.sh's own source, _index()'s `add` branch) -- it has no
        # --notebook flag at all. The previous call passed '--notebook', notebook
        # (a bare notebook name) as the third/fourth positional args; _index()'s
        # add handler reads $3 as _folder_path unconditionally, so it was
        # literally using the string "--notebook" as the folder path every time,
        # silently failing the `-e "${_folder_path}/${_basename}"` existence
        # check and never actually registering the note. dest_dir (the real
        # notebook-root Path) is what belongs here.
        run_nb('index', 'add', filename, str(dest_dir))

    commit_msg = f'[nb] Seed template: {filename}' if is_seed else f'[nb] Add: {filename}'
    subprocess.run(['git', '-C', str(nb_path), 'add', git_relp], capture_output=True)
    subprocess.run(['git', '-C', str(nb_path), 'commit', '-m', commit_msg], capture_output=True)

    return jsonify({'ok': True, 'path': str(dest)})


@app.route('/api/website/publish', methods=['POST'])
def api_website_publish():
    import re as _re
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'ok': False, 'output': 'Forbidden — admin access required.'}), 403

    data     = request.get_json() or {}
    notebook = data.get('notebook', '')
    # Unlike every sibling git/publish endpoint, this one never validated
    # `notebook` at all -- a plain, unchecked Path join with an unvalidated
    # string can walk out of NB_DIR via '../' (the OS resolves '..' in the
    # path string itself; Python does nothing to stop it), the same class of
    # bug as the absolute-path-selector bypass fixed 2026-07-30, just via a
    # different field. Belt-and-suspenders: _check_notebook rejects that
    # shape outright.
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'ok': False, 'output': str(e)}), 400

    if not _can_access(user, {}, _notebook_config(notebook)):
        return jsonify({'ok': False, 'output': f'Notebook "{notebook}" is access-restricted.'}), 403

    nb_path  = NB_DIR / notebook
    cfg_path = nb_path / '.nb-website.json'
    if not cfg_path.exists():
        return jsonify({'ok': False, 'output': 'No .nb-website.json found for this notebook.'})
    try:
        cfg = json.loads(cfg_path.read_text())
    except Exception as e:
        return jsonify({'ok': False, 'output': f'Bad .nb-website.json: {e}'})

    env   = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    parts = []

    # Push nb notebook so GitHub has the latest content
    push = subprocess.run(
        ['git', '-C', str(nb_path), 'push', 'origin', f'HEAD:{notebook}'],
        capture_output=True, text=True, env=env, timeout=60,
    )
    push_out = (push.stdout + push.stderr).strip()
    parts.append('notebook push:\n' + (push_out or '(nothing to push)'))

    # Resolve quartz_path and github_repo
    quartz_path = Path(cfg.get('quartz_path', '')).expanduser()
    github_repo = cfg.get('github_repo', '').strip()
    if not github_repo and quartz_path.is_dir():
        r = subprocess.run(
            ['git', '-C', str(quartz_path), 'remote', 'get-url', 'origin'],
            capture_output=True, text=True,
        )
        m = _re.search(r'[:/]([^/:]+/[^/]+?)(?:\.git)?$', r.stdout.strip())
        if m:
            github_repo = m.group(1)

    if not github_repo:
        parts.append('Could not detect GitHub repo. Add a "github_repo" field in Settings.')
        return jsonify({'ok': False, 'output': '\n\n'.join(parts)})

    # Push Quartz config repo so the workflow builds from the latest components/CSS
    if quartz_path.is_dir():
        qpush = subprocess.run(
            ['git', '-C', str(quartz_path), 'push', 'origin', 'main'],
            capture_output=True, text=True, env=env, timeout=60,
        )
        qpush_out = (qpush.stdout + qpush.stderr).strip()
        parts.append('quartz config push:\n' + (qpush_out or '(nothing to push)'))
    else:
        parts.append('quartz config push:\n(quartz_path not set or not found — skipped)')

    # Trigger immediate workflow dispatch. Wrapped, matching sibling
    # endpoints (api_website_deploy): an unhandled FileNotFoundError here
    # (gh missing or misconfigured) previously 500'd the whole request
    # instead of degrading to a normal {'ok': False, 'output': ...} JSON
    # response -- found live, 2026-07-19, before gh was installed at all.
    try:
        gh = subprocess.run(
            ['gh', 'workflow', 'run', 'deploy.yml', '--repo', github_repo],
            capture_output=True, text=True, timeout=30,
        )
        gh_out = (gh.stdout + gh.stderr).strip()
        parts.append(f'workflow dispatch ({github_repo}):\n' + (gh_out or 'triggered'))
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        parts.append(f'workflow dispatch ({github_repo}):\nFAILED — {e}')
        return jsonify({'ok': False, 'output': '\n\n'.join(parts)})

    # Grab the run ID so the frontend can poll build status
    run_id = None
    if gh.returncode == 0:
        import time as _time
        _time.sleep(3)
        try:
            list_r = subprocess.run(
                ['gh', 'run', 'list', '--workflow', 'deploy.yml', '--repo', github_repo,
                 '--limit', '3', '--json', 'databaseId,status'],
                capture_output=True, text=True, timeout=15,
            )
            if list_r.returncode == 0:
                runs = json.loads(list_r.stdout or '[]')
                if runs:
                    run_id = str(runs[0]['databaseId'])
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass  # run_id stays None; frontend just won't get build-status polling

    ok = push.returncode == 0 and gh.returncode == 0
    return jsonify({'ok': ok, 'output': '\n\n'.join(parts),
                    'run_id': run_id, 'github_repo': github_repo})


@app.route('/api/website/build-status')
def api_website_build_status():
    run_id = request.args.get('run_id', '').strip()
    repo   = request.args.get('repo', '').strip()
    if not run_id or not repo:
        return jsonify({'error': 'run_id and repo required'}), 400
    r = subprocess.run(
        ['gh', 'run', 'view', run_id, '--repo', repo,
         '--json', 'status,conclusion,url'],
        capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0:
        return jsonify({'status': 'unknown', 'conclusion': None})
    data = json.loads(r.stdout)
    if data.get('conclusion') == 'failure':
        log_r = subprocess.run(
            ['gh', 'run', 'view', run_id, '--repo', repo, '--log-failed'],
            capture_output=True, text=True, timeout=30,
        )
        lines = log_r.stdout.splitlines()
        error_lines = [l for l in lines if 'ERROR' in l or 'Failed to process' in l or 'Error' in l]
        data['error_excerpt'] = '\n'.join(error_lines[-6:]) if error_lines else log_r.stdout[-600:]
    return jsonify(data)


@app.route('/api/nb/use', methods=['POST'])
def api_nb_use():
    """Call 'nb use <notebook>' to set nb's current notebook persistently."""
    data     = request.get_json() or {}
    notebook = data.get('notebook', '').strip()
    if not notebook:
        return jsonify({'success': False, 'error': 'notebook required'})
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'success': False, 'error': f'Notebook "{notebook}" not found'})
    try:
        r = subprocess.run(
            ['nb', 'use', notebook],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, 'NO_COLOR': '1'},
        )
        if r.returncode == 0:
            return jsonify({'success': True})
        return jsonify({'success': False, 'error': r.stderr.strip() or r.stdout.strip()})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/nb/notebook-detail')
def api_nb_notebook_detail():
    """Detailed info for one notebook: git status, note count, stored prefs."""
    notebook = request.args.get('notebook', '').strip()
    if not notebook:
        return jsonify({'error': 'notebook required'})
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'error': f'Notebook "{notebook}" not found'})

    # Note count
    index_path = nb_path / '.index'
    count = 0
    mtime = nb_path.stat().st_mtime
    if index_path.exists():
        lines = [l for l in index_path.read_text().splitlines() if l.strip()]
        count = len(lines)
        mtime = max(mtime, index_path.stat().st_mtime)

    # Git info
    git_info = {'has_git': False, 'has_remote': False, 'remote_url': '',
                'branch': '', 'unpushed': 0, 'last_commit': None}
    if (nb_path / '.git').exists():
        git_info['has_git'] = True
        env = {**os.environ, 'NO_COLOR': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_PAGER': 'cat'}

        remote_r = subprocess.run(['git', 'remote', 'get-url', 'origin'],
                                  capture_output=True, text=True, cwd=str(nb_path),
                                  timeout=5, env=env)
        if remote_r.returncode == 0:
            git_info['has_remote'] = True
            git_info['remote_url'] = remote_r.stdout.strip()

        branch_r = subprocess.run(['git', 'branch', '--show-current'],
                                  capture_output=True, text=True, cwd=str(nb_path),
                                  timeout=5, env=env)
        git_info['branch'] = branch_r.stdout.strip()

        if git_info['has_remote']:
            up_r = subprocess.run(
                ['git', 'rev-list', f'origin/{notebook}..HEAD', '--count'],
                capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env)
            if up_r.returncode == 0:
                try: git_info['unpushed'] = int(up_r.stdout.strip())
                except: pass

        log_r = subprocess.run(
            ['git', 'log', '-1', '--format=%h\t%s\t%cr'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env)
        if log_r.returncode == 0 and log_r.stdout.strip():
            parts = log_r.stdout.strip().split('\t', 2)
            if len(parts) == 3:
                git_info['last_commit'] = {'hash': parts[0], 'subject': parts[1], 'age': parts[2]}

    cfg = _load_settings()
    nb_prefs = _effective_notebook_prefs([notebook], cfg.get('notebook_prefs', {})).get(notebook, {})
    default_remote = (_effective_setting('default_git_remote') or '').strip()

    lk_path = nb_path / '.nb-lock'
    nb_locked = lk_path.exists()
    nb_lock_reason = lk_path.read_text(errors='replace').strip() or None if nb_locked else None

    return jsonify({
        'name': notebook, 'count': count, 'mtime': mtime,
        'path': str(nb_path),
        'git': git_info,
        'prefs': nb_prefs,
        'default_remote': default_remote,
        'locked': nb_locked,
        'can_lock': _may_lock(session.get('user', {}), notebook),
        'lock_reason': nb_lock_reason,
    })


@app.route('/api/nb/notebook-config', methods=['GET', 'PUT'])
def api_nb_notebook_config():
    """Read or write .<notebook>.md — the per-notebook config file."""
    if request.method == 'GET':
        notebook = request.args.get('notebook', '').strip()
    else:
        notebook = (request.get_json() or {}).get('notebook', '').strip()
    if not notebook or not _safe_notebook(notebook):
        return jsonify(error='invalid notebook'), 400
    config_path = NB_DIR / notebook / f'.{notebook}.md'
    if request.method == 'GET':
        merged_meta = _notebook_config(notebook)   # global + notebook merged
        if config_path.exists():
            raw = config_path.read_text(errors='replace')
            return jsonify(content=raw, exists=True, meta=merged_meta)
        return jsonify(content='---\n# access: guest\n---\n', exists=False, meta=merged_meta)
    # PUT — admin+ only
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify(error='forbidden'), 403
    content = (request.get_json() or {}).get('content', '')
    try:
        config_path.write_text(content)
        return jsonify(ok=True)
    except OSError as e:
        return jsonify(error=str(e)), 500


@app.route('/api/nb/notebook-prefs', methods=['POST'])
def api_nb_notebook_prefs():
    """Save per-notebook preferences."""
    data     = request.get_json() or {}
    notebook = data.get('notebook', '').strip()
    prefs    = data.get('prefs', {})
    if not notebook:
        return jsonify({'success': False, 'error': 'notebook required'})
    cfg = _load_settings()
    nb_prefs = dict(cfg.get('notebook_prefs', {}))
    nb_prefs[notebook] = {**nb_prefs.get(notebook, {}), **prefs}
    try:
        _save_settings({'notebook_prefs': nb_prefs})
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


_GIT_ALLOWED = {'log', 'status', 'diff', 'show', 'branch', 'shortlog',
                 'stash', 'tag', 'describe', 'ls-files', 'remote'}

# git has write-capable corners even behind a read-only subcommand list (found 2026-10-13):
#   - diff/log/show --output=<file> (and -o) write to any path -> arbitrary file write;
#   - stash / branch <name> / tag <name> mutate the repo.
# So: no output-file option on any git block, and stash/branch/tag only in listing/showing forms.
_GIT_OUTPUT_OPT = lambda a: a in ('-o', '--output') or a.startswith('--output=') or (a.startswith('-o') and len(a) > 2)  # noqa: E731
# branch/tag: flags that mutate; a bare positional also mutates unless a listing flag is present.
_GIT_MUTATING_FLAGS = {
    'branch': {'-d', '-D', '--delete', '-m', '-M', '--move', '-c', '-C', '--copy', '-f', '--force',
               '--edit-description', '-u', '--set-upstream', '--set-upstream-to', '--unset-upstream',
               '--track', '--no-track', '--create-reflog'},
    'tag':    {'-a', '--annotate', '-s', '--sign', '-u', '--local-user', '-d', '--delete', '-m',
               '--message', '-F', '--file', '-f', '--force', '-e', '--edit', '--create-reflog'},
}
_GIT_LISTING_FLAGS = {
    'branch': {'-l', '--list', '-a', '--all', '-r', '--remotes', '--contains', '--no-contains',
               '--merged', '--no-merged', '--points-at'},
    'tag':    {'-l', '--list', '-n', '--contains', '--no-contains', '--merged', '--no-merged',
               '--points-at'},
}


def _git_read_only(subcmd, args):
    """Raise ValueError if these git args would write (output file, or a mutating stash/branch/tag)."""
    for a in args:
        if _GIT_OUTPUT_OPT(a):
            raise ValueError('output-file option not allowed')
    if subcmd == 'stash':
        if not args or args[0] not in ('list', 'show'):
            raise ValueError('only `stash list` and `stash show` are allowed')
    elif subcmd in ('branch', 'tag'):
        has_listing = any(a in _GIT_LISTING_FLAGS[subcmd] for a in args)
        for a in args:
            if a in _GIT_MUTATING_FLAGS[subcmd]:
                raise ValueError(f'git {subcmd}: {a} would change the repo')
            if not a.startswith('-') and not has_listing:
                raise ValueError(f'git {subcmd}: a name here would change the repo (use -l to list)')

@app.route('/api/nb/git')
def api_nb_git():
    """Run a read-only git command in a configured repo alias."""
    repo_alias = request.args.get('repo', '').strip()
    args_raw   = request.args.get('args', '').strip()
    cfg   = _load_settings()
    repos = cfg.get('git_repos', {})
    if not repo_alias:
        return jsonify({'error': 'No repo specified'})
    if repo_alias not in repos:
        known = ', '.join(repos.keys()) or 'none configured'
        return jsonify({'error': f'Unknown repo "{repo_alias}". Known: {known}. Add to git_repos in settings.'})
    repo_path = repos[repo_alias]
    if not Path(repo_path).is_dir():
        return jsonify({'error': f'Repo path not found: {repo_path}'})
    try:
        parts = shlex.split(args_raw) if args_raw else []
    except ValueError as e:
        return jsonify({'error': f'Bad arguments: {e}'})
    if not parts:
        return jsonify({'error': 'No git subcommand given (e.g. "log --oneline -10")'})
    subcmd = parts[0]
    if subcmd not in _GIT_ALLOWED:
        return jsonify({'error': f'git {subcmd} not allowed. Permitted: {", ".join(sorted(_GIT_ALLOWED))}'})
    try:
        _git_read_only(subcmd, parts[1:])
    except ValueError as e:
        return jsonify({'error': str(e)})
    try:
        env = {**os.environ, 'GIT_PAGER': 'cat', 'NO_COLOR': '1', 'TERM': 'dumb'}
        r = subprocess.run(
            ['git', '-C', repo_path] + parts,
            capture_output=True, text=True, timeout=10, env=env,
        )
        output = r.stdout or r.stderr or '(no output)'
        return jsonify({'output': output, 'repo': repo_alias, 'path': repo_path})
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'git command timed out'})
    except Exception as e:
        return jsonify({'error': str(e)})


@app.route('/api/nb/backlinks')
def api_nb_backlinks():
    """Find notes that wiki-link to the given title, using ripgrep for speed."""
    title    = request.args.get('title', '').strip()
    self_sel = request.args.get('selector', '').strip()
    limit    = min(int(request.args.get('limit', 20)), 100)
    if not title:
        return jsonify({'backlinks': []})

    user = session.get('user', {})

    def _allowed(nb_name, path):
        # invariant 79: a scan across notes filters by account scope and per-note access
        if not _notebook_in_scope(user, nb_name):
            return False
        try:
            meta, _ = parse_frontmatter(Path(path).read_text(errors='replace'))
        except OSError:
            return False
        return _can_access(user, meta, _folder_config(nb_name, Path(path)))

    pattern = f'[[{title}]]'
    try:
        proc = subprocess.run(
            ['rg', '--fixed-strings', '-l',
             '--glob=!.git', '--glob=!.index',
             '--glob=!*.{jpg,jpeg,png,gif,pdf,mp4,mp3,wav,zip}',
             pattern, str(NB_DIR)],
            capture_output=True, text=True, timeout=15,
        )
        files = proc.stdout.splitlines()
    except FileNotFoundError:
        # rg not available — fall back to nb search
        r = run_nb('search', pattern, '--all', '--list')
        sel_pat = re.compile(r'^\[([^\]]+)\]\s+(.+)$')
        backlinks, seen = [], set()
        for line in strip_ansi(r['stdout']).splitlines():
            m = sel_pat.match(line.strip())
            if not m: continue
            raw_sel   = m.group(1).strip()
            hit_title = m.group(2).strip()
            nb_part   = raw_sel.split(':')[0] if ':' in raw_sel else ''
            selector  = raw_sel
            if (self_sel and selector == self_sel) or selector in seen: continue
            _p = _selector_disk_path(selector) if ':' in selector else None
            if not nb_part or _p is None or not _allowed(nb_part, _p): continue
            seen.add(selector)
            backlinks.append({'selector': selector, 'notebook': nb_part, 'title': hit_title})
            if len(backlinks) >= limit: break
        return jsonify({'backlinks': backlinks})

    backlinks, seen = [], set()
    for filepath in files:
        if len(backlinks) >= limit:
            break
        p = Path(filepath)
        try:
            rel     = p.relative_to(NB_DIR)
            parts   = rel.parts
            if len(parts) < 2:
                continue
            nb_name = parts[0]
            fname   = parts[-1]
            if fname.startswith('.'):
                continue
            # Build selector via .index for numeric ID
            idx = read_index(nb_name)
            selector = f"{nb_name}:{idx.index(fname) + 1}" if fname in idx else f"{nb_name}:{fname}"
            if (self_sel and selector == self_sel) or selector in seen:
                continue
            if not _allowed(nb_name, p):
                continue
            seen.add(selector)
            # Derive title from file
            try:
                _, body = parse_frontmatter(p.read_text(errors='replace'))
                hit_title = note_title(fname, body)
            except Exception:
                hit_title = fname
            backlinks.append({'selector': selector, 'notebook': nb_name, 'title': hit_title})
        except Exception:
            continue

    return jsonify({'backlinks': backlinks})


_CAL_LINE        = re.compile(r'\[([^\]]+)\]\s+(\d{4}-\d{2}-\d{2})\s+(.*)')
_CAL_GREP_HEADER = re.compile(r'[─\-]{2,}\s+(\d{4}-\d{2}-\d{2})\s+(\S+)\s+[─\-]{2,}')
_CAL_GREP_MATCH  = re.compile(r'^\d+:(.*)')


def _parse_cal_grep(raw, nb_name):
    """Parse `nb cal … g <term>` output into entry dicts.

    Output format (one block per matching file):
        ── YYYY-MM-DD  filename.md ──
        N:matched line content
        N:another matched line
    We emit one entry per file, using the first match line for the title/excerpt.
    """
    entries = []
    seen = set()
    cur_date = cur_fname = cur_excerpt = None

    def _flush():
        if not cur_fname or cur_fname in seen:
            return
        seen.add(cur_fname)
        # Resolve filename → numeric selector via .index
        fpath = NB_DIR / nb_name / cur_fname
        selector = f"{nb_name}:{cur_fname}"   # fallback
        if fpath.exists():
            idx = read_index(nb_name)
            if cur_fname in idx:
                selector = f"{nb_name}:{idx.index(cur_fname) + 1}"
        # Derive title from file content (first heading)
        title = cur_fname
        try:
            _, body = parse_frontmatter(fpath.read_text(errors='replace'))
            title = note_title(cur_fname, body)
        except OSError:
            pass
        entries.append({
            'selector': selector,
            'date':     cur_date,
            'title':    title,
            'excerpt':  cur_excerpt or '',
            'done':     False,
        })

    for line in raw.splitlines():
        line = line.strip()
        hm = _CAL_GREP_HEADER.search(line)
        if hm:
            _flush()
            cur_date, cur_fname, cur_excerpt = hm.group(1), hm.group(2), None
            continue
        if cur_fname and cur_excerpt is None:
            mm = _CAL_GREP_MATCH.match(line)
            if mm:
                cur_excerpt = mm.group(1).strip()
    _flush()
    return entries


@app.route('/api/toolbar-notes')
def api_toolbar_notes():
    """Scan a full notebook for notes with  toolbar: true  in frontmatter.

    Recurses into subfolders so toolbar shortcuts work regardless of which
    folder is currently open in the list pane.  Results are intentionally
    lightweight — just enough to render the shortcut button.
    """
    # A real notebook in the account's scope, and only notes it can open: `notebook` used to be a
    # raw path ('..' walked out of ~/.nb) with no access check (2026-10-14, invariant 79).
    user     = session.get('user', {})
    notebook = request.args.get('notebook', '').strip()
    if not notebook or not _safe_notebook(notebook) or not _notebook_in_scope(user, notebook):
        return jsonify({'notes': []})
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'notes': []})

    result = []
    for fpath in sorted(nb_path.rglob('*.md')):
        rel = fpath.relative_to(nb_path)
        if any(part.startswith('.') for part in rel.parts):
            continue
        try:
            raw  = fpath.read_text(errors='replace')
            meta, _ = parse_frontmatter(raw)
            if not bool(meta.get('toolbar')):
                continue
            if not _can_access(user, meta, _folder_config(notebook, fpath.parent)):
                continue
            fname = fpath.name
            itype = _apply_meta_type(classify(fname, notebook), meta)
            result.append({
                'selector':     f"{notebook}:{'/'.join(rel.parts)}",
                'title':        meta.get('title') or note_title(fname, ''),
                'toolbar_icon': str(meta.get('toolbar_icon') or '').strip(),
                'type':         itype,
                'indicator':    INDICATORS.get(itype, ''),
            })
        except Exception:
            continue

    return jsonify({'notes': result})


@app.route('/api/cal')
def api_cal():
    start    = request.args.get('start', '').strip()
    end      = request.args.get('end',   '').strip()
    notebook = request.args.get('notebook', '')
    query    = request.args.get('q', '').strip()

    if not start and not end:
        return jsonify({'error': 'start or end required'}), 400

    nb_name = notebook if notebook and notebook not in ('_all', '') else 'home'

    # Build args: dates first, then optional notebook scope, then optional grep
    args = ['cal']
    if start: args += ['--start', start]
    if end:   args += ['--end',   end]
    if notebook and notebook not in ('_all', ''):
        args.append(f'{notebook}:')

    if query:
        args += ['g', query]
        r   = run_nb(*args)
        raw = strip_ansi(r['stdout'])
        entries = _parse_cal_grep(raw, nb_name)
    else:
        r   = run_nb(*args)
        raw = strip_ansi(r['stdout'])
        entries = []
        for line in raw.splitlines():
            m = _CAL_LINE.match(line.strip())
            if m:
                title = m.group(3).strip()
                entries.append({
                    'selector': m.group(1),
                    'date':     m.group(2),
                    'title':    title,
                    'done':     title.startswith('[x]'),
                })

    return jsonify({'entries': entries})


# ---------------------------------------------------------------------------
# API: Import file(s) into a notebook
# ---------------------------------------------------------------------------

def _nb_notebook_dir(notebook):
    """Return the Path for a notebook's directory inside NB_DIR."""
    if notebook in ('home', ''):
        return NB_DIR / 'home'
    return NB_DIR / notebook


@app.route('/api/browse-path', methods=['POST'])
def api_browse_path():
    """Open a native OS file dialog and return selected paths."""
    data     = request.get_json(silent=True) or {}
    multiple = data.get('multiple', True)

    # Try zenity first (GNOME — GTK theme, looks native)
    try:
        cmd = ['zenity', '--file-selection', '--title=Select files']
        if multiple:
            cmd += ['--multiple', '--separator=\n']
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        paths = [p.strip() for p in r.stdout.strip().splitlines() if p.strip()] if r.returncode == 0 else []
        return jsonify({'paths': paths})
    except FileNotFoundError:
        pass
    except Exception:
        pass

    # Try kdialog (KDE)
    try:
        cmd = ['kdialog', '--getopenfilename', str(Path.home())]
        if multiple:
            cmd.append('--multiple')
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        paths = [p.strip() for p in r.stdout.strip().split() if p.strip()] if r.returncode == 0 else []
        return jsonify({'paths': paths})
    except FileNotFoundError:
        pass
    except Exception:
        pass

    # Fallback: tkinter (may look dated at HiDPI but works)
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.lift()
        root.attributes('-topmost', True)
        try:
            root.tk.call('tk', 'scaling', 2.0)   # HiDPI hint
        except Exception:
            pass
        if multiple:
            paths = list(filedialog.askopenfilenames(title='Select files', parent=root))
        else:
            p = filedialog.askopenfilename(title='Select file', parent=root)
            paths = [p] if p else []
        root.destroy()
        return jsonify({'paths': paths})
    except Exception:
        pass

    return jsonify({'paths': None, 'error': 'no native file dialog available'})


@app.route('/api/import', methods=['POST'])
def api_import():
    # ── Path-based import (native file browser) ──────────────
    if request.is_json:
        data     = request.get_json()
        paths    = data.get('paths', [])
        notebook = (data.get('notebook') or 'home').strip()
        folder   = (data.get('folder')   or '').strip().strip('/')
        if not _safe_notebook(notebook):
            return jsonify({'success': False, 'error': 'invalid notebook'}), 400
        if folder and ('..' in folder or folder.startswith('/')):
            return jsonify({'success': False, 'error': 'invalid folder'}), 400
        target = f'{notebook}:{folder}/' if folder else f'{notebook}:'
        lines = []; selectors = []
        for path_str in paths:
            p = Path(path_str)
            if not p.exists():
                lines.append(f'✗ {p.name}: not found')
                continue
            r = run_nb('import', str(p), target)
            if r['returncode'] == 0:
                lines.append(f'✓ {p.name}')
                m = re.search(r'\[(\d+)\]', strip_ansi(r['stdout']))
                if m:
                    selectors.append(f'{notebook}:{m.group(1)}')
            else:
                lines.append(f'✗ {p.name}: {r["stderr"].strip() or "failed"}')
        return jsonify({'success': True, 'lines': lines, 'selectors': selectors})

    # ── Upload-based import (browser file picker fallback) ───
    f        = request.files.get('file')
    notebook = request.form.get('notebook', 'home').strip() or 'home'
    folder   = request.form.get('folder', '').strip().strip('/')
    if not _safe_notebook(notebook):
        return jsonify({'success': False, 'error': 'invalid notebook'}), 400
    if folder and ('..' in folder or folder.startswith('/')):
        return jsonify({'success': False, 'error': 'invalid folder'}), 400
    if not f or not f.filename:
        return jsonify({'success': False, 'error': 'no file provided'}), 400

    cfg       = _load_settings()
    max_bytes = cfg['import_max_mb'] * 1024 * 1024
    safe_name = Path(f.filename).name.replace('/', '_').replace('..', '_')

    # Size check — read up to limit+1 bytes to detect overflow without loading all
    chunk = f.read(max_bytes + 1)
    if len(chunk) > max_bytes:
        return jsonify({'success': False,
                        'error': f'{safe_name} exceeds {cfg["import_max_mb"]} MB limit'}), 400
    f.stream.seek(0)  # reset for save()

    # Duplicate check — does this name already exist in the target notebook?
    nb_dir = _nb_notebook_dir(notebook)
    if nb_dir.exists():
        existing = {p.name for p in nb_dir.iterdir() if p.is_file() or p.is_symlink()}
        if safe_name in existing:
            return jsonify({'success': False,
                            'error': f'{safe_name} already exists in {notebook} — rename or delete it first'}), 409

    # vCard files → parse into contact notes
    if safe_name.lower().endswith('.vcf'):
        try:
            text     = chunk.decode('utf-8', errors='replace')
            contacts = _parse_vcard(text)
            created  = []
            for c in contacts:
                md   = _contact_to_md(c)
                slug = _contact_slug(c.get('name') or c.get('fn', 'contact'))
                fname = f"{slug}.md"
                dest  = NB_DIR / 'contacts' / fname
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    import uuid
                    fname = f"{slug}_{uuid.uuid4().hex[:4]}.md"
                    dest  = NB_DIR / 'contacts' / fname
                dest.write_text(md)
                _nb_index_reconcile(dest.parent)
                created.append(c.get('name', fname))
            return jsonify({'success': True, 'output': f"Imported {len(created)} contact(s): {', '.join(created)}"})
        except Exception as e:
            return jsonify({'success': False, 'error': f'vCard parse error: {e}'})

    tmp_dir  = Path(tempfile.mkdtemp())
    tmp_path = tmp_dir / safe_name
    try:
        f.save(str(tmp_path))
        target = f'{notebook}:{folder}/' if folder else f'{notebook}:'
        r = run_nb('import', str(tmp_path), target)
        success = r['returncode'] == 0
        selector = None
        if success:
            m = re.search(r'\[(\d+)\]', strip_ansi(r['stdout']))
            if m:
                selector = f'{notebook}:{m.group(1)}'
        return jsonify({'success': success, 'output': r['stdout'], 'stderr': r['stderr'],
                        'selector': selector,
                        'error': r['stderr'] if not success else None})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.route('/api/item/new', methods=['POST'])
def api_item_new():
    """Create one shop item, with one or more images, from an upload -- the
    nb-web-native equivalent of the nb-new-item desktop script (Caja
    right-click -> Add New Item), triggered instead from the item specialty
    header's "+ New" button.

    One item per call, not one item per file: `code` (filename/accounting
    reference, e.g. ABC123 -- convention, not enforced) and `title`
    (descriptive text) are distinct and both required. The first uploaded
    file becomes the primary image (`{code}.ext`); any further files are
    supplemental images of the *same* item, auto-suffixed `{code}-1.ext`,
    `{code}-2.ext`, ... so multi-select maps to "one item, several photos",
    not several items. images/ and items/ are fixed targets (matching
    nb-new-item; there's no folder picker there either), so this only needs
    `notebook`, not a folder param.

    `tags` is optional, a comma-separated string (e.g. from Pix's embedded
    IPTC/XMP Keywords) -- pre-fills the item's `tags:` list instead of
    leaving it empty for the user to fill in later.
    """
    notebook = request.form.get('notebook', '').strip()
    if not _safe_notebook(notebook):
        return jsonify({'success': False, 'error': 'invalid notebook'}), 400

    code  = request.form.get('code', '').strip()
    title = request.form.get('title', '').strip()
    if not code:
        return jsonify({'success': False, 'error': 'item code required'}), 400
    if not title:
        return jsonify({'success': False, 'error': 'title required'}), 400

    # Optional, comma-separated -- e.g. tags read off the source images'
    # embedded IPTC/XMP Keywords by the calling script (Pix carries tags
    # this way when "store metadata in files" is on).
    raw_tags = request.form.get('tags', '')
    tags     = [t.strip() for t in raw_tags.split(',') if t.strip()]

    files = request.files.getlist('files')
    if not files:
        return jsonify({'success': False, 'error': 'no files provided'}), 400

    safe_code = re.sub(r'[^A-Za-z0-9_-]', '_', code)

    nb_path    = NB_DIR / notebook
    images_dir = nb_path / 'images'
    items_dir  = nb_path / 'items'
    images_dir.mkdir(parents=True, exist_ok=True)
    items_dir.mkdir(parents=True, exist_ok=True)

    template_path = items_dir / '.templates' / 'item.md'
    template_text = template_path.read_text(errors='replace') if template_path.exists() else None

    cfg       = _load_settings()
    max_bytes = cfg['import_max_mb'] * 1024 * 1024
    today     = datetime.now().strftime('%Y-%m-%d')

    existing_items  = {p.stem for p in items_dir.glob('*.md') if not p.name.startswith('.')}
    existing_images = {p.name for p in images_dir.iterdir() if p.is_file()} if images_dir.is_dir() else set()

    # Auto-suffix the item code itself on collision -- against existing item
    # notes on disk and against any existing image already using that stem.
    base = safe_code
    n = 2
    while base in existing_items or any(Path(name).stem == base for name in existing_images):
        base = f'{safe_code}_{n}'
        n += 1

    image_names   = []
    failures      = []

    for f in files:
        if not f or not f.filename:
            continue
        safe_name = Path(f.filename).name.replace('/', '_').replace('..', '_')
        chunk = f.read(max_bytes + 1)
        if len(chunk) > max_bytes:
            failures.append({'file': safe_name, 'error': f'exceeds {cfg["import_max_mb"]} MB limit'})
            continue

        ext      = Path(safe_name).suffix
        img_name = f'{base}{ext}' if not image_names else f'{base}-{len(image_names)}{ext}'
        try:
            (images_dir / img_name).write_bytes(chunk)
        except OSError as e:
            failures.append({'file': safe_name, 'error': str(e)})
            continue
        image_names.append(img_name)

    if not image_names:
        return jsonify({'success': False, 'error': 'no images could be saved', 'failures': failures}), 400

    item_name = f'{base}.md'
    # Comma-separated, not a YAML list -- matches nbweb-quartz.js's existing
    # (m.image || '').split(',') convention for multi-image items.
    image_fm = ', '.join(image_names)
    tags_fm  = '[' + ', '.join(tags) + ']'

    if template_text:
        item_text = (template_text
                     .replace('{{title}}', title)
                     .replace('{{date}}', today))
        item_text = re.sub(r'^image:.*$', f'image: {image_fm}', item_text, count=1, flags=re.MULTILINE)
        if tags:
            item_text = re.sub(r'^tags:.*$', f'tags: {tags_fm}', item_text, count=1, flags=re.MULTILINE)
    else:
        item_text = (
            f'---\ntitle: {title}\ntype: item\ndate: {today}\nstatus: available\n'
            f'category:\ncaption:\ndescription:\nprice:\nqtty:\nimage: {image_fm}\n'
            f'condition:\nplatform:\nlisting:\ntags: {tags_fm}\n---\n'
        )
    (items_dir / item_name).write_text(item_text)

    _nb_index_reconcile(images_dir)
    _nb_index_reconcile(items_dir)

    created_paths = [f'images/{n}' for n in image_names] + [f'items/{item_name}']
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add'] + created_paths + ['images/.index', 'items/.index'],
                   cwd=str(nb_path), capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', f'[nb] New item: {base} ({len(image_names)} image(s))'],
                   cwd=str(nb_path), capture_output=True, env=env)

    return jsonify({
        'success':  True,
        'item':     base,
        'selector': f'{notebook}:items/{item_name}',
        'images':   image_names,
        'failures': failures,
    })


@app.route('/api/contacts/vcf')
def api_contacts_vcf():
    """Return parsed contacts from the configured VCF source file."""
    settings = _load_settings()
    vcf_path = Path(settings.get('vcf_source', '~/Downloads/contacts.vcf')).expanduser()
    if not vcf_path.exists():
        return jsonify({'error': f'VCF file not found: {vcf_path}', 'contacts': []}), 404
    text     = vcf_path.read_text(errors='replace')
    contacts = _parse_vcard(text)
    contacts.sort(key=lambda c: (c.get('name') or c.get('fn', '')).lower())
    return jsonify({'contacts': contacts, 'count': len(contacts)})


@app.route('/api/contacts/from-vcf', methods=['POST'])
def api_contact_from_vcf():
    """Create a contact note in the contacts notebook from a parsed vCard dict."""
    data    = request.get_json(silent=True) or {}
    contact = data.get('contact')
    if not contact or not isinstance(contact, dict):
        return jsonify({'error': 'contact dict required'}), 400

    settings    = _load_settings()
    contact_tag = settings.get('contact_tag', 'djp').strip().lstrip('#')
    if contact_tag:
        existing = contact.get('tags') or []
        if isinstance(existing, str):
            existing = [t.strip() for t in existing.replace(',', ' ').split() if t.strip()]
        if contact_tag not in existing:
            existing = [contact_tag] + existing
        contact = dict(contact, tags=existing)

    md    = _contact_to_md(contact)
    name  = contact.get('name') or contact.get('fn', 'contact')
    slug  = _contact_slug(name)
    fname = f'{slug}.md'

    contacts_dir = NB_DIR / 'contacts'
    contacts_dir.mkdir(parents=True, exist_ok=True)
    dest = contacts_dir / fname
    if dest.exists():
        import uuid as _uuid
        fname = f'{slug}_{_uuid.uuid4().hex[:4]}.md'
        dest  = contacts_dir / fname

    dest.write_text(md)
    _nb_index_reconcile(contacts_dir)

    idx      = read_index('contacts')
    note_id  = (idx.index(fname) + 1) if fname in idx else None
    selector = f'contacts:{note_id}' if note_id else None
    return jsonify({'success': True, 'selector': selector, 'filename': fname, 'name': name})


def _find_project_name(dir_path):
    """Best-effort project name for a suggested link destination -- walks up
    from the file's directory looking for a git repo root (.git), since
    that's a much better proxy for "which project is this" than the
    immediate parent folder (often just a subdirectory like docs/ or
    frontend/, not the project itself). Falls back to the immediate parent
    directory name if no repo root turns up within a few levels (e.g. a
    file that isn't inside any git repo).
    """
    home = Path.home()
    current = dir_path
    for _ in range(8):
        if (current / '.git').exists():
            return current.name
        if current == current.parent or current == home:
            break
        current = current.parent
    return dir_path.name


@app.route('/api/link-file/suggest-name', methods=['GET'])
def api_link_file_suggest_name():
    """Suggested destination name for the Link-file dialog -- read-only, no
    side effects, safe to call on every keystroke while the path is still
    being typed. Server-side because the git-repo-root walk needs real
    filesystem access the browser doesn't have.
    """
    src_str = (request.args.get('path') or '').strip()
    if not src_str:
        return jsonify({'name': ''})
    src = Path(os.path.expanduser(src_str))
    if not src.is_absolute() or not src.exists() or not src.is_file():
        return jsonify({'name': ''})
    src = src.resolve()
    project = _find_project_name(src.parent)
    return jsonify({'name': f'{project}-{src.name}' if project else src.name})


@app.route('/api/link-file', methods=['POST'])
def api_link_file():
    """Create a symlink inside a notebook (optionally a subfolder) pointing
    to an existing filesystem path. Collision/dedup checks are scoped to the
    exact target folder, not the whole notebook -- each folder has its own
    .index (see read_index), and there's no actual notebook-wide filename
    constraint anywhere in nb-web's own note-creation path (api_add_note
    checks the same way), so two same-named files (e.g. two plugins each
    with their own README.md) coexist fine in sibling folders without
    needing a disambiguating prefix.
    """
    data     = request.get_json(silent=True) or {}
    src_str  = data.get('path', '').strip()
    notebook = data.get('notebook', 'home').strip() or 'home'
    name_str = (data.get('name') or '').strip()
    folder   = (data.get('folder') or '').strip().strip('/')

    if not _safe_notebook(notebook):
        return jsonify({'success': False, 'error': 'invalid notebook'}), 400
    if not src_str:
        return jsonify({'success': False, 'error': 'path is required'}), 400
    if folder and ('..' in folder or folder.startswith('/')):
        return jsonify({'success': False, 'error': 'invalid folder'}), 400

    src = Path(os.path.expanduser(src_str)).resolve()
    if not src.exists():
        return jsonify({'success': False, 'error': f'Path not found: {src}'}), 404
    if not src.is_file():
        return jsonify({'success': False, 'error': f'Not a file: {src}'}), 400

    # Path(name_str).name strips any directory components a caller sent --
    # defensive, this is a filename, never a path.
    base_name = Path(name_str).name if name_str else src.name
    if not base_name:
        return jsonify({'success': False, 'error': 'invalid name'}), 400

    nb_dir     = _nb_notebook_dir(notebook)
    target_dir = (nb_dir / folder) if folder else nb_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    # Reconcile every intermediate folder level, not just the leaf --
    # api/folders' recursive walker (_list_folders_recursive) requires an
    # .index at every level to descend, so a freshly created nested folder
    # (mkdir parents=True can create several levels at once) needs each
    # ancestor indexed too, or everything under the un-indexed one is
    # invisible in the UI even though the files and their own .index exist.
    # The leaf (target_dir) is reconciled again below, after the symlink is
    # actually created, so it picks up the new file.
    if folder:
        cur = nb_dir
        for part in Path(folder).parts[:-1]:
            cur = cur / part
            _nb_index_reconcile(cur)

    def _selector(filename):
        rel = f'{folder}/{filename}' if folder else filename
        return f'{notebook}:{rel}'

    # Re-linking a file already linked into this exact folder is a no-op,
    # not a duplicate -- common when a project's README (same basename as
    # dozens of other projects') gets linked again after forgetting it's
    # already there.
    for existing in target_dir.iterdir():
        if existing.is_symlink():
            try:
                if existing.resolve() == src:
                    return jsonify({'success': True, 'name': existing.name,
                                    'target': str(src), 'selector': _selector(existing.name),
                                    'already_linked': True})
            except OSError:
                pass  # broken symlink -- not a match, fall through

    # Collision on the chosen (or default) name -- auto-suffix as a fallback
    # rather than failing outright; the dialog already lets the user pick a
    # disambiguated name up front (e.g. <project>-<filename>), so this only
    # fires when that still wasn't enough.
    dest = target_dir / base_name
    if dest.exists() or dest.is_symlink():
        stem, suffix = Path(base_name).stem, Path(base_name).suffix
        for n in range(2, 100):
            candidate = target_dir / f'{stem}-{n}{suffix}'
            if not candidate.exists() and not candidate.is_symlink():
                dest = candidate
                break
        else:
            return jsonify({'success': False,
                            'error': f'too many existing files named like {base_name} in {notebook}'}), 409

    try:
        os.symlink(src, dest)
        _nb_index_reconcile(target_dir)
        # Explicit, scoped commit -- same pattern api_add_note's direct-write
        # path uses -- rather than leaving the symlink + .index change
        # sitting uncommitted for some other process to eventually pick up.
        rel_link  = dest.relative_to(nb_dir)
        rel_index = (target_dir / '.index').relative_to(nb_dir)
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        subprocess.run(['git', 'add', str(rel_link), str(rel_index)],
                       cwd=str(nb_dir), capture_output=True, env=env)
        subprocess.run(['git', 'commit', '-m', f'[nb] Linked: {dest.name}'],
                       cwd=str(nb_dir), capture_output=True, env=env)
        return jsonify({'success': True, 'name': dest.name, 'target': str(src), 'selector': _selector(dest.name)})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/export')
def api_export():
    import io
    selector = request.args.get('selector', '').strip()
    fmt      = request.args.get('fmt', 'md').strip().lower()
    if not selector:
        return jsonify({'error': 'selector required'}), 400

    fpath = _resolve_to_nb_path(selector)
    if not fpath:
        return jsonify({'error': 'not found'}), 404

    stem = fpath.stem

    if fmt == 'md':
        return send_file(str(fpath), as_attachment=True,
                         download_name=fpath.name, mimetype='text/markdown')

    FORMAT_MAP = {
        'html': ('.html', 'text/html'),
        'docx': ('.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
        'odt':  ('.odt',  'application/vnd.oasis.opendocument.text'),
    }
    if fmt not in FORMAT_MAP:
        return jsonify({'error': f'unsupported format: {fmt}'}), 400

    suffix, mimetype = FORMAT_MAP[fmt]
    extra = ['--standalone'] if fmt == 'html' else []
    try:
        import tempfile
        tmp_fd, tmp_str = tempfile.mkstemp(suffix=suffix)
        os.close(tmp_fd)
        tmp = Path(tmp_str)
        r = subprocess.run(
            ['pandoc', str(fpath), '-t', fmt, '-o', str(tmp)] + extra,
            capture_output=True, timeout=30)
        if r.returncode != 0:
            tmp.unlink(missing_ok=True)
            return jsonify({'error': r.stderr.decode(errors='replace')}), 500
        data = tmp.read_bytes()
        tmp.unlink(missing_ok=True)
        return send_file(io.BytesIO(data), as_attachment=True,
                         download_name=f'{stem}{suffix}', mimetype=mimetype)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _inline_images(html: str) -> str:
    """Replace /api/file?selector=… img srcs with base64 data URIs for standalone export."""
    import base64, mimetypes
    from urllib.parse import urlparse, parse_qs
    def _replace(m):
        src = m.group(2)
        if not src.startswith('/api/file?'):
            return m.group(0)
        sel = parse_qs(urlparse(src).query).get('selector', [''])[0]
        if not sel:
            return m.group(0)
        fpath = _resolve_to_nb_path(sel)
        if not fpath or not fpath.exists():
            return m.group(0)
        mime = mimetypes.guess_type(str(fpath))[0] or 'image/png'
        data = base64.b64encode(fpath.read_bytes()).decode()
        return m.group(1) + f'data:{mime};base64,{data}' + m.group(3)
    return re.sub(r'(<img\b[^>]*?\bsrc=")([^"]+)(")', _replace, html)


@app.route('/api/export-html', methods=['POST'])
def api_export_html():
    """Export the rendered preview HTML (with codeblock output) to html/docx/odt."""
    import io, tempfile
    data     = request.get_json() or {}
    html     = data.get('html', '')
    fmt      = data.get('fmt', 'html').lower()
    filename = data.get('filename', 'export')
    title    = data.get('title', filename.rsplit('.', 1)[0] if '.' in filename else filename)
    notebook = data.get('notebook', '').strip()

    if not html:
        return jsonify({'error': 'html required'}), 400

    html = _inline_images(html)   # embed notebook images as base64 data URIs

    # Use .export.template.html if present, else built-in fallback
    tmpl = _find_export_template(notebook)
    if tmpl:
        full_html = tmpl.replace('{{content}}', html).replace('{{title}}', title)
    else:
        full_html = f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><title>{title}</title>
<style>
  body {{ font-family: Georgia, serif; max-width: 800px; margin: 2cm auto; color: #000; font-size: 12pt; }}
  h1,h2,h3 {{ margin-top: 1.4em; }}
  pre, code {{ font-family: monospace; font-size: 0.88em; background: #f4f4f4; padding: 2px 4px; border-radius: 3px; }}
  pre {{ padding: 10px; overflow-x: auto; }}
  table {{ border-collapse: collapse; width: 100%; }}
  th, td {{ border: 1px solid #ccc; padding: 4px 8px; text-align: left; }}
  img {{ max-width: 100%; }}
  a {{ color: #2255aa; }}
</style></head><body>{html}</body></html>'''

    if fmt == 'html':
        buf = io.BytesIO(full_html.encode('utf-8'))
        return send_file(buf, as_attachment=True,
                         download_name=filename, mimetype='text/html')

    FORMAT_MAP = {
        'docx': ('.docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
        'odt':  ('.odt',  'application/vnd.oasis.opendocument.text'),
    }
    if fmt not in FORMAT_MAP:
        return jsonify({'error': f'unsupported format: {fmt}'}), 400

    suffix, mimetype = FORMAT_MAP[fmt]
    tmp_in = tmp_out = None
    try:
        tmp_in_fd, tmp_in_str = tempfile.mkstemp(suffix='.html')
        with os.fdopen(tmp_in_fd, 'w', encoding='utf-8') as f:
            f.write(full_html)
        tmp_in = Path(tmp_in_str)

        tmp_out_fd, tmp_out_str = tempfile.mkstemp(suffix=suffix)
        os.close(tmp_out_fd)
        tmp_out = Path(tmp_out_str)

        r = subprocess.run(
            ['pandoc', str(tmp_in), '-f', 'html', '-t', fmt, '-o', str(tmp_out), '--standalone'],
            capture_output=True, timeout=30)
        if r.returncode != 0:
            return jsonify({'error': r.stderr.decode(errors='replace')}), 500

        data_bytes = tmp_out.read_bytes()
        return send_file(io.BytesIO(data_bytes), as_attachment=True,
                         download_name=filename, mimetype=mimetype)
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        if tmp_in:  tmp_in.unlink(missing_ok=True)
        if tmp_out: tmp_out.unlink(missing_ok=True)


def _slug(text):
    """ASCII slug from arbitrary text."""
    text = unicodedata.normalize('NFKD', str(text)).encode('ascii', 'ignore').decode()
    text = re.sub(r'[^\w\s-]', '', text).strip().lower()
    return re.sub(r'[-\s]+', '_', text) or 'contact'


def _contact_slug(name):
    return _slug(name)[:48]


def _parse_vcard(text):
    """Parse a vCard string (one or many contacts) into list of dicts."""
    contacts = []
    card = None
    # unfold: join lines starting with whitespace to previous line
    lines = []
    for raw in text.splitlines():
        if raw and raw[0] in (' ', '\t') and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)

    for line in lines:
        line = line.rstrip('\r')
        if line.upper() == 'BEGIN:VCARD':
            card = {}
        elif line.upper() == 'END:VCARD':
            if card is not None:
                contacts.append(card)
            card = None
        elif card is not None and ':' in line:
            prop, _, val = line.partition(':')
            prop_parts   = prop.upper().split(';')
            prop_name    = prop_parts[0]
            params       = {}
            for p in prop_parts[1:]:
                if '=' in p:
                    pk, _, pv = p.partition('=')
                    params[pk] = pv
                else:
                    params['TYPE'] = p

            ptype = params.get('TYPE', '').lower().split(',')[0] or 'default'

            if prop_name == 'FN':
                card['fn'] = val
            elif prop_name == 'N':
                parts = val.split(';')
                given  = parts[1].strip() if len(parts) > 1 else ''
                family = parts[0].strip()
                card['given']  = given
                card['family'] = family
                card['name']   = f"{given} {family}".strip() or family
            elif prop_name == 'EMAIL':
                card.setdefault('email', {})
                card['email'][ptype or 'email'] = val
            elif prop_name == 'TEL':
                card.setdefault('phone', {})
                card['phone'][ptype or 'phone'] = val
            elif prop_name == 'ORG':
                card['org'] = val.split(';')[0].strip()
            elif prop_name == 'TITLE':
                card['title'] = val
            elif prop_name == 'URL':
                card['url'] = val
            elif prop_name == 'BDAY':
                card['birthday'] = val[:10] if len(val) >= 8 else val
            elif prop_name == 'NOTE':
                card['note'] = val.replace('\\n', '\n')
            elif prop_name == 'ADR':
                parts = (val + ';;;;;;').split(';')
                addr  = ', '.join(p.strip() for p in parts[2:6] if p.strip())
                card['address'] = addr
            elif prop_name == 'CATEGORIES':
                card['tags'] = [t.strip().lower() for t in val.split(',') if t.strip()]

    return contacts


def _contact_to_md(c):
    """Serialise a parsed vCard dict to nb contact markdown."""
    import io
    fm = {}
    name = c.get('name') or c.get('fn', '')
    if name:       fm['name']     = name
    if c.get('given'):   fm['given']   = c['given']
    if c.get('family'):  fm['family']  = c['family']
    if c.get('email'):   fm['email']   = c['email']
    if c.get('phone'):   fm['phone']   = c['phone']
    if c.get('org'):     fm['org']     = c['org']
    if c.get('title'):   fm['title']   = c['title']
    if c.get('address'): fm['address'] = c['address']
    if c.get('birthday'):fm['birthday']= c['birthday']
    if c.get('url'):     fm['url']     = c['url']
    if c.get('tags'):
        raw = c['tags']
        if isinstance(raw, list):
            fm['tags'] = [str(t).strip() for t in raw if t]
        else:
            fm['tags'] = [t.strip() for t in str(raw).replace(',', ' ').split() if t.strip()]

    if _YAML_OK:
        yaml_block = _yaml.dump(fm, allow_unicode=True, default_flow_style=False).rstrip()
    else:
        yaml_block = '\n'.join(f"{k}: {v}" for k, v in fm.items())

    body = c.get('note', '')
    return f"---\n{yaml_block}\n---\n\n{body}\n" if body else f"---\n{yaml_block}\n---\n"


# ---------------------------------------------------------------------------
# API: Run read-only nb command (daily, info, weather, notebooks)
# ---------------------------------------------------------------------------

@app.route('/api/which')
def api_which():
    """Check whether a command is available on PATH."""
    cmd = request.args.get('cmd', '').strip()
    if not cmd or re.search(r'[/\s]', cmd):
        return jsonify({'found': False, 'path': None}), 400
    path = shutil.which(cmd)
    return jsonify({'found': path is not None, 'path': path})


@app.route('/api/cmds')
def api_cmds():
    items = []
    try:
        for line in CMDS_FILE.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            if line == '---':
                items.append({'type': 'divider'})
            elif line.startswith('#'):
                label = line[1:].strip()
                if label:
                    items.append({'type': 'section', 'label': label})
            elif '|' in line:
                cmd, _, label = line.partition('|')
                items.append({'type': 'item', 'cmd': cmd.strip(), 'label': label.strip()})
    except OSError:
        pass
    return jsonify({'items': items})


@app.route('/api/run')
def api_run():
    cmd = request.args.get('cmd', '').strip()
    ALLOWED = {'info', 'weather', 'cal', 'daily', 'notebooks', 'version',
               'status', 'remote', 'plugins', 'import', 'export'}
    if cmd not in ALLOWED:
        return jsonify({'error': f'command not in allowed list: {cmd}'}), 400
    extra = []
    selector = request.args.get('selector')
    if selector and cmd == 'info':
        extra.append(selector)   # nb info <selector>
    for flag in ('month', 'year'):
        v = request.args.get(flag)
        if v: extra += [f'--{flag}', v]
    date = request.args.get('date')
    if date and cmd == 'daily':
        extra.append(date)   # nb daily 2026-04-30 (positional)
    r = run_nb(cmd, *extra)
    return jsonify({
        'output':  strip_ansi(r['stdout']),
        'success': nb_ok(r),
        'stderr':  strip_ansi(r['stderr']),
    })


# ---------------------------------------------------------------------------
# API: Check codeblock runner
# ---------------------------------------------------------------------------

_CHECK_SCRIPT_TIMEOUT = 30   # seconds, per script run


def _check_script_path(script_name):
    """Validate a check script name and resolve it under CHECK_DIR.

    Returns (path, None) on success, or (None, (message, http_status)).
    A bare name ('nb-dirty') resolves to 'nb-dirty.sh' when only that exists.
    """
    if not script_name:
        return None, ('no script name', 400)
    if '/' in script_name or script_name.startswith('.'):
        return None, ('invalid script name', 400)
    path = CHECK_DIR / script_name
    if not path.exists() and not script_name.endswith('.sh'):
        path = CHECK_DIR / (script_name + '.sh')
    if not path.exists():
        return None, (f'script not found: {script_name} (looked in {CHECK_DIR})', 404)
    return path, None


def _check_env(note_path, selector=''):
    """Environment a check script runs with, for one note (or none).

    The single definition of the check-script contract -- /api/check/run,
    /api/check/batch and the server-side sweep all build it here, so the
    variables a script can rely on can't drift between callers again (batch
    used to omit NB_FM_LINES, 2026-10-02).
    """
    notebook = _notebook_for_path(note_path) if note_path else ''
    fm_lines = 0
    if note_path:
        try:
            raw = Path(note_path).read_text(errors='replace')
            if raw.startswith('---'):
                parts = raw.split('---', 2)
                if len(parts) >= 3:
                    fm_lines = len(('---' + parts[1] + '---').splitlines())
        except OSError:
            pass
    return {
        **os.environ,
        'NB_DIR':           str(NB_DIR),
        'NB_APP_DIR':       str(Path(__file__).parent),
        'NB_NOTE_SELECTOR': selector,
        'NB_NOTEBOOK':      notebook,
        'NB_NOTE_PATH':     str(note_path) if note_path else '',
        'NB_FM_LINES':      str(fm_lines),
        'NO_COLOR':         '1',
    }


def _run_check_script(script_path, env, demo=False):
    """Run one check script. Returns {'stdout', 'stderr', 'exit_code'}, or
    {'error', 'exit_code': 1, 'stdout': ''} if it couldn't run or timed out."""
    cmd = ['bash', str(script_path)]
    if demo:
        cmd.append('--demo')
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=env,
                           timeout=_CHECK_SCRIPT_TIMEOUT)
        return {'stdout': r.stdout, 'stderr': r.stderr, 'exit_code': r.returncode}
    except subprocess.TimeoutExpired:
        return {'error': f'script timed out ({_CHECK_SCRIPT_TIMEOUT}s)', 'exit_code': 1, 'stdout': '',
                'timed_out': True}
    except Exception as e:
        return {'error': str(e), 'exit_code': 1, 'stdout': ''}


def _run_check_cached(script_name, selector, env, force=False, demo=False):
    """Resolve, cache-check and run one script for a note.

    `env` is a dict, or a zero-argument function returning one -- called only
    on a cache miss, so a cached result never pays for resolving the note
    (which runs `nb show`). Returns (result, http_status). Results are cached per (script, selector)
    for _CHECK_CACHE_TTL; force bypasses the cache. Demo runs are never read
    from or written to the cache -- their output is fake by design, and used to
    be served to the note's real automatic check within the TTL (2026-10-02).
    """
    script_path, err = _check_script_path(script_name)
    if err:
        message, status = err
        return {'error': message, 'exit_code': 1, 'stdout': ''}, status
    cache_key = (script_name, selector)
    now = time.time()
    if not force and not demo:
        entry = _check_cache.get(cache_key)
        if entry and (now - entry['ts']) < _CHECK_CACHE_TTL:
            return entry['result'], 200
    if callable(env):
        env = env()
    result = _run_check_script(script_path, env, demo=demo)
    if not demo and 'error' not in result:
        _check_cache[cache_key] = {'result': result, 'ts': now}
    return result, 200


@app.route('/api/check/run', methods=['POST'])
def api_check_run():
    """Run a script from ~/.nb/.checks/ with note context env vars."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user'):
        return jsonify({'error': 'forbidden', 'exit_code': 1}), 403
    data        = request.get_json(force=True) or {}
    script_name = (data.get('script') or '').strip()
    selector    = (data.get('selector') or '').strip()

    def env():   # only on a cache miss -- resolving runs `nb show`
        note_path = _resolve_to_nb_path(selector) if selector else None
        return _check_env(note_path, selector)

    result, status = _run_check_cached(script_name, selector, env,
                                       force=bool(data.get('force', False)),
                                       demo=bool(data.get('demo', False)))
    return jsonify(result), status


@app.route('/api/check/glob')
def api_check_glob():
    """List check scripts matching a prefix, e.g. ?prefix=nb-schem- returns
    ['nb-schem-fields.sh', 'nb-schem-values.sh', ...] sorted alphabetically.

    The prefix must end with '-' (dangling dash convention) and contain only
    safe characters — no path separators or dots beyond the .sh extension.
    """
    prefix = request.args.get('prefix', '').strip()
    if prefix and not prefix.endswith('-'):
        return jsonify({'error': 'prefix must end with -'}), 400
    if '/' in prefix or '\\' in prefix or prefix.startswith('.'):
        return jsonify({'error': 'invalid prefix'}), 400
    return jsonify(_check_family_scripts(prefix))


@app.route('/api/check/batch', methods=['POST'])
def api_check_batch():
    """Run multiple check scripts in parallel with a single round trip.

    Request:  { "scripts": ["hl-ok", "nb-dirty", ...], "selector": "accts:review.md", "force": false }
    Response: { "hl-ok": { "stdout": "", "exit_code": 0 }, ... }

    Scripts are deduplicated before running. Each script goes through the same
    _run_check_cached as /api/check/run: same env, same cache (shared, so a
    result from either endpoint serves the other), and "force": true bypasses
    it for a guaranteed-fresh run (a sweep/cron caller checking current state
    shouldn't silently get a stale pass from an unrelated UI view within the
    last 30s). A missing or invalid script name gets an error entry, not a
    failed request. Same 'user' floor as /api/check/run (invariant 17) --
    batch had none until 2026-10-02.
    """
    from concurrent.futures import ThreadPoolExecutor

    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user'):
        return jsonify({'error': 'forbidden', 'exit_code': 1}), 403

    data     = request.get_json(force=True) or {}
    scripts  = [s for s in (data.get('scripts') or []) if isinstance(s, str)]
    selector = (data.get('selector') or '').strip()
    force    = bool(data.get('force', False))

    if not scripts:
        return jsonify({})

    # Resolve the note at most once, and only if some script misses the cache
    # (resolving runs `nb show`). Shared by the worker threads below.
    env_lock, env_box = threading.Lock(), []

    def env():
        with env_lock:
            if not env_box:
                note_path = _resolve_to_nb_path(selector) if selector else None
                env_box.append(_check_env(note_path, selector))
            return env_box[0]

    def run_one(script_name):
        result, _status = _run_check_cached(script_name, selector, env, force=force)
        return script_name, result

    unique = list(dict.fromkeys(scripts))   # deduplicate, preserve order
    results = {}
    with ThreadPoolExecutor(max_workers=min(len(unique), 8)) as pool:
        for name, result in pool.map(run_one, unique):
            results[name] = result

    return jsonify(results)


# ---------------------------------------------------------------------------
# Check sweep -- every applicable check across a notebook, server-side
# (check sweep v2, step 3: claude:check_sweep_v2_design_2026-10-02).
#
# Never runs `nb`: notes come from a file walk and paths are known, so there's
# no selector resolution and no .index race (the 2026-10-02 churn incident,
# claude:check_sweep_index_churn_2026-10-02). "changed" mode re-checks only
# notes changed since the last sweep and merges into the stored result.
# ---------------------------------------------------------------------------

_sweep_locks: dict = {}
_sweep_locks_guard = threading.Lock()
_script_scope_cache: dict = {}

# A script can only vary per note through these. One that never mentions them
# (and sources nothing) gives the same answer for every note in a notebook.
_PER_NOTE_CHECK_RE = re.compile(r'NB_NOTE_|NB_FM_LINES|^\s*(source|\.)\s', re.MULTILINE)
# A script that mentions per-note variables without depending on the note (check-env-guard
# greps other scripts for NB_NOTE_PATH) says so on a line of its own (2026-11-04).
_NOTEBOOK_SCOPE_MARK_RE = re.compile(r'^#\s*check-scope:\s*notebook\s*$', re.MULTILINE)
# A line that is only an HTML tag (<div data-xref-heading=...>, </div>): never a headline.
_BARE_TAG_LINE_RE = re.compile(r'^</?[A-Za-z][^<>]*>$')


def _sweep_lock_for(notebook):
    """One sweep per notebook at a time (single-process gunicorn, invariant 60)."""
    with _sweep_locks_guard:
        return _sweep_locks.setdefault(notebook, threading.Lock())


def _sweep_result_path(notebook):
    # ~/.nb/.logs/ is gitignored by the root repo and outside every notebook
    # repo -- writing here can't move a notebook's HEAD (the churn loop's cause).
    return NB_DIR / '.logs' / 'sweep' / f'{notebook}.json'


def _load_sweep_result(notebook):
    try:
        return json.loads(_sweep_result_path(notebook).read_text())
    except (OSError, ValueError):
        return None


def _check_script_scope(script_path):
    """'note' if the script can depend on which note it runs for, else 'notebook'.

    Decided from the script's text: any per-note variable (NB_NOTE_*,
    NB_FM_LINES) or any `source`/`.` include makes it per-note. Errs toward
    'note' -- a mention in a comment counts too -- so a check is never wrongly
    run only once. Replaces check-sweep.py's sampling shortcut, which treated
    two identical *passing* results as notebook-wide and then skipped per-note
    checks for every later note."""
    try:
        st = script_path.stat()
    except OSError:
        return 'note'
    key = (str(script_path), st.st_mtime_ns, st.st_size)
    if key not in _script_scope_cache:
        text = script_path.read_text(errors='replace')
        per_note = _PER_NOTE_CHECK_RE.search(text) and not _NOTEBOOK_SCOPE_MARK_RE.search(text)
        _script_scope_cache[key] = 'note' if per_note else 'notebook'
    return _script_scope_cache[key]


def _sweep_fingerprint():
    """Changes whenever a check script or the global .nb.md changes -- either
    can change any note's result, so the next sweep must be full."""
    import hashlib
    h = hashlib.sha256()
    files = sorted(CHECK_DIR.glob('*.sh')) if CHECK_DIR.is_dir() else []
    for f in files + [NB_DIR / '.nb.md']:
        try:
            st = f.stat()
        except OSError:
            continue
        h.update(f'{f.name}:{st.st_size}:{st.st_mtime_ns}\n'.encode())
    return h.hexdigest()


def _sweep_notes(nb_root):
    """Every note in a notebook, as posix paths relative to its root: all files
    except dotfiles and anything under a dot-directory (invariant 24)."""
    notes = []
    for root, dirs, files in os.walk(nb_root):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        for f in sorted(files):
            if not f.startswith('.'):
                notes.append((Path(root) / f).relative_to(nb_root).as_posix())
    return notes


def _git_out(nb_root, *args):
    """(returncode, stdout) of a git command in a notebook; (1, '') if git fails."""
    try:
        r = subprocess.run(['git', '-C', str(nb_root), *args],
                           capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ''


def _sweep_changed_paths(nb_root, since):
    """Paths changed since commit `since`, committed or not (incl. untracked,
    deleted and both sides of a rename). None if `since` isn't in history."""
    rc, out = _git_out(nb_root, 'diff', '--name-only', '-z', since, 'HEAD')
    if rc:
        return None
    paths = {p for p in out.split('\0') if p}
    rc, out = _git_out(nb_root, 'status', '--porcelain=v1', '-z', '-uall')
    entries = out.split('\0') if rc == 0 else []
    i = 0
    while i < len(entries):
        entry = entries[i]
        if len(entry) > 3:
            paths.add(entry[3:])
            if entry[0] in 'RC':          # rename/copy: the old path follows
                i += 1
                if i < len(entries) and entries[i]:
                    paths.add(entries[i])
        i += 1
    return paths


def _sweep_scope(notebook, nb_root, previous):
    """What a "changed" sweep must re-check.

    Returns (None, reason) for a full sweep, else ((notes, folder_prefixes),
    reason): notes changed directly, plus every note under a folder whose
    config changed (config cascades). An annotation sidecar's change re-checks
    its note (annotation FM feeds the note's meta, invariant 39)."""
    if previous is None:
        return None, 'no previous sweep'
    if previous.get('fingerprint') != _sweep_fingerprint():
        return None, 'check scripts or global config changed'
    rc, _ = _git_out(nb_root, 'rev-parse', 'HEAD')
    if rc:
        return None, 'not a git repository'
    since = previous.get('commit')
    paths = _sweep_changed_paths(nb_root, since) if since else None
    if paths is None:
        return None, 'previous commit not found in history'

    notes, prefixes = set(), set()
    for path in paths:
        parts = path.split('/')
        name = parts[-1]
        if len(parts) == 1 and name == f'.{notebook}.md':
            return None, 'notebook config changed'
        if len(parts) >= 2 and name == f'.{parts[-2]}.md':
            prefixes.add('/'.join(parts[:-1]) + '/')
        elif name.startswith('.') and name.endswith('.annotations.md'):
            notes.add('/'.join(parts[:-1] + [name[1:-len('.annotations.md')]]))
        elif not any(part.startswith('.') for part in parts):
            notes.add(path)
    return (notes, prefixes), 'changes since the last sweep'


def _sweep_run_one(script_name, env):
    script_path, err = _check_script_path(script_name)
    if err:
        return {'error': err[0], 'exit_code': 1, 'stdout': ''}
    return _run_check_script(script_path, env)


def _sweep_finding(result):
    """{'level', 'message'} for a failing result, None for a pass. A timeout is
    'skipped' -- it says nothing about the note (decided 2026-10-02)."""
    if result.get('timed_out'):
        return {'level': 'skipped', 'message': result['error']}
    if 'error' in result:
        return {'level': 'error', 'message': result['error']}
    code = result.get('exit_code', 0)
    if code == 0:
        return None
    lines = [l.strip() for l in (result.get('stdout') or '').splitlines() if l.strip()]
    text = [l for l in lines if not _BARE_TAG_LINE_RE.match(l)]   # twin: _checkHeadline (js)
    head = text[0] if text else (lines[0] if lines else '(no output)')
    return {'level': 'warn' if code == 2 else 'error', 'message': head}


def _frontmatter_yaml_error(text):
    """Why a note's frontmatter isn't valid YAML ('line 25: ...'), or None. parse_frontmatter
    falls back to reading lines when YAML fails, which can invent values (a literal '|' check
    list, 2026-10-07); the sweep reports the file instead."""
    m = re.match(r'\A---\n(.*?)\n---', text, re.S)
    if not m or not _YAML_OK:
        return None
    try:
        _yaml.safe_load(m.group(1))
    except _yaml.YAMLError as e:
        mark = getattr(e, 'problem_mark', None)
        where = f'line {mark.line + 2}: ' if mark else ''
        return where + str(getattr(e, 'problem', None) or e).splitlines()[0]
    return None


def _sweep_config_findings(notebook, nb_root):
    """({config rel path: YAML error}, ~/.nb/.nb.md's YAML error or None) for the notebook's
    config notes (its own and every folder's .{folder}.md): a config that doesn't parse is
    reported once, on itself, instead of as fallout on every note it governs."""
    broken = {}
    cfgs = [nb_root / f'.{notebook}.md']
    for d, dirs, _files in os.walk(nb_root):
        dirs[:] = [x for x in dirs if not x.startswith('.')]
        if Path(d) != nb_root:
            cfgs.append(Path(d) / f'.{Path(d).name}.md')
    for f in cfgs:
        if not f.is_file():
            continue
        err = _frontmatter_yaml_error(f.read_text(errors='replace'))
        if err:
            rel = f.relative_to(nb_root).as_posix()
            broken[rel] = err
    glob_err = _frontmatter_yaml_error((NB_DIR / '.nb.md').read_text(errors='replace')) \
        if (NB_DIR / '.nb.md').is_file() else None
    if glob_err:
        broken['~/.nb/.nb.md'] = glob_err
    return broken, glob_err


def _sweep_config_findings_list(broken):
    return [{'path': rel, 'script': 'config', 'level': 'error',
             'message': f"### ⚠ Frontmatter isn't valid YAML\n\n{err}"}
            for rel, err in sorted(broken.items()) if not rel.startswith('~')]


def _run_sweep(notebook, mode):
    """Sweep one notebook and store the result. Caller holds _sweep_lock_for."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timezone

    nb_root = NB_DIR / notebook
    previous = _load_sweep_result(notebook)
    all_notes = _sweep_notes(nb_root)

    scope, reason = (None, 'full sweep requested') if mode == 'full' else _sweep_scope(notebook, nb_root, previous)
    if scope is None:
        mode_used, recheck = 'full', set(all_notes)
    else:
        changed, prefixes = scope
        mode_used = 'changed'
        recheck = {n for n in all_notes if n in changed or any(n.startswith(px) for px in prefixes)}

    # Resolve every note's scripts (cheap: config reads, no script runs) -- a
    # notebook-wide script runs once and needs to know how many notes it covers.
    per_note, wide_notes, chain_by_dir = {}, {}, {}
    broken_cfgs, global_err = _sweep_config_findings(notebook, nb_root)
    unknown = {}   # script -> {'notes': [...], 'src': config that set it}
    for rel in all_notes:
        path = nb_root / rel
        own = {}
        if path.suffix.lower() in ('.md', '.markdown'):
            try:
                own, _ = parse_frontmatter(path.read_text(errors='replace'))
            except Exception:
                own = {}
        meta = _merged_meta(path, own or {})
        if path.parent not in chain_by_dir:
            chain_by_dir[path.parent] = _folder_config(notebook, path)
        tokens = _effective_check_tokens(notebook, path, meta, chain_by_dir[path.parent])
        for script in _expand_check_tokens(tokens):
            if script.startswith('sys-'):
                continue   # about the machine, not the notebook (2026-10-07); they still show in a note's check badge
            script_path, _err = _check_script_path(script)
            if script_path is None:
                # no such check: reported once below, naming where it was set (2026-10-07)
                u = unknown.setdefault(script, {'notes': [], 'src': None})
                u['notes'].append(rel)
                if u['src'] is None:
                    name = script[:-3] if script.endswith('.sh') else script
                    if any(name in _split_check_tokens(_js_str(own.get(k) or '')) for k in ('check', 'check_add')):
                        u['src'] = rel
                    else:
                        _c, srcs = _folder_config_sources(notebook, path)
                        u['src'] = srcs.get('check') or srcs.get('check_add') or '~/.nb/.nb.md'
                continue
            if script_path and _check_script_scope(script_path) == 'notebook':
                wide_notes.setdefault(script, []).append(rel)
            else:
                per_note.setdefault(rel, []).append(script)

    new_findings = []
    checked = 0
    for rel in sorted(recheck):
        scripts = per_note.get(rel)
        if not scripts:
            continue
        checked += 1
        env = _check_env(nb_root / rel, f'{notebook}:{rel}')
        with ThreadPoolExecutor(max_workers=min(len(scripts), 8)) as pool:
            results = list(pool.map(lambda s: _sweep_run_one(s, env), scripts))
        for script, result in zip(scripts, results):
            finding = _sweep_finding(result)
            if finding:
                new_findings.append({'path': rel, 'script': script, **finding})

    notebook_findings = []
    if global_err:
        notebook_findings.append({'script': 'config', 'level': 'error', 'notes': len(all_notes),
                                  'message': f"### ⚠ ~/.nb/.nb.md: frontmatter isn't valid YAML\n\n{global_err}"})
    for script, u in sorted(unknown.items()):
        if u['src'] in broken_cfgs:
            continue   # that config doesn't parse; its own finding says so
        name = script[:-3] if script.endswith('.sh') else script
        notebook_findings.append({
            'script': name, 'level': 'error', 'notes': len(u['notes']),
            'message': f"### ⚠ No check called `{name}`\n\nIt's in the check list set by `{u['src']}`, "
                       f"but there's no such script in `.checks/`."})
    for script in sorted(wide_notes):
        rels = wide_notes[script]
        env = _check_env(nb_root / rels[0], f'{notebook}:{rels[0]}')
        finding = _sweep_finding(_sweep_run_one(script, env))
        if finding:
            notebook_findings.append({'script': script, **finding, 'notes': len(rels)})

    if mode_used == 'full' or previous is None:
        kept = []
    else:
        existing = set(all_notes)
        kept = [f for f in previous.get('note_findings', [])
                if f['path'] in existing and f['path'] not in recheck]

    rc, head = _git_out(nb_root, 'rev-parse', 'HEAD')
    result = {
        'notebook':          notebook,
        'commit':            head.strip() if rc == 0 else None,
        'date':              datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'mode_used':         mode_used,
        'reason':            reason,
        'checked':           checked,
        'fingerprint':       _sweep_fingerprint(),
        'note_findings':     sorted(kept + new_findings + _sweep_config_findings_list(broken_cfgs),
                                    key=lambda f: (f['path'], f['script'])),
        'notebook_findings': notebook_findings,
    }
    out = _sweep_result_path(notebook)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(result, indent=2) + '\n')
    tmp.replace(out)
    return result


def _sweep_summary(notebook):
    """{date, errors, warnings, skipped} for a notebook's last sweep, or None if
    never swept -- the Notebooks page row badge. A notebook-wide finding counts
    once, however many notes it covers."""
    stored = _load_sweep_result(notebook)
    if not stored:
        return None
    findings = stored.get('note_findings', []) + stored.get('notebook_findings', [])
    count = lambda level: sum(1 for f in findings if f.get('level') == level)
    return {'date': stored.get('date'), 'errors': count('error'),
            'warnings': count('warn'), 'skipped': count('skipped')}


@app.route('/api/check/sweep', methods=['GET', 'POST'])
def api_check_sweep():
    """Sweep a notebook's checks (POST {notebook, mode: "changed"|"full"}), or
    fetch the last stored result (GET ?notebook=).

    'user' floor plus the notebook's own access (invariant 17). A second POST
    for a notebook already being swept gets 409 and the last stored result.
    """
    user = session.get('user') or {}
    if not _level_gte(user.get('level', ''), 'user'):
        return jsonify({'error': 'forbidden'}), 403
    data = (request.get_json(silent=True) or {}) if request.method == 'POST' else request.args
    notebook = (data.get('notebook') or '').strip()
    try:
        _check_notebook(notebook)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if notebook.startswith('.') or not (NB_DIR / notebook).is_dir():
        return jsonify({'error': f'no notebook named {notebook!r}'}), 404
    if not _can_access(user, {}, _notebook_config(notebook)):
        return jsonify({'error': f'notebook {notebook!r} is access-restricted'}), 403

    if request.method == 'GET':
        stored = _load_sweep_result(notebook)
        return (jsonify(stored), 200) if stored else (jsonify({'error': 'never swept'}), 404)

    mode = data.get('mode') or 'changed'
    if mode not in ('changed', 'full'):
        return jsonify({'error': f'mode must be "changed" or "full", not {mode!r}'}), 400
    lock = _sweep_lock_for(notebook)
    if not lock.acquire(blocking=False):
        return jsonify({'error': 'a sweep of this notebook is already running',
                        'result': _load_sweep_result(notebook)}), 409
    try:
        return jsonify(_run_sweep(notebook, mode))
    finally:
        lock.release()


def _insert_before_today(text: str, line: str) -> str:
    """Insert `line` immediately before the literal '> TODAY:' marker line
    -- not calendar today, the marker's own literal text -- or append at
    the end if no TODAY marker exists in `text`. Shared by
    api_write_marker's own 'before_today' position and
    api_t_invoice_generate's INVOICED marker append, which used to
    hand-roll a plain end-of-file append instead: new diary content is
    always inserted before TODAY (NbMain.insertBeforeToday, invariant 42),
    so an append-to-end INVOICED marker landed structurally after all
    future work, permanently mis-scoping the very cutoff it defines. See
    nb-web CLAUDE.md invariant 54's "deferred consistency gap" callout,
    closed by this extraction. `line` is the complete '> TYPE: ref' text,
    with no leading/trailing newline."""
    if '> TODAY:' in text:
        return text.replace('> TODAY:', f'{line}\n\n> TODAY:', 1)
    return text.rstrip('\n') + f'\n\n{line}\n'


@app.route('/api/project/write-marker', methods=['POST'])
def api_write_marker():
    """Insert a state-transition marker into a project note.

    Body: { selector, marker, ref, position }
      marker   — ALLCAPS name, e.g. PAUSED, CLOSED, DELIVERED
      ref      — optional reason/label appended after the colon
      position — 'before_today' (default) | 'today_section' | 'end'

    before_today: inserts the line immediately before > TODAY:
    today_section: appends to today's ## YYYY-MM-DD section (creates it if absent)
    end: appends at end of file
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'user'):
        return jsonify(error='forbidden'), 403

    data     = request.get_json(force=True) or {}
    selector = (data.get('selector') or '').strip()
    marker   = (data.get('marker') or '').strip().upper()
    ref      = (data.get('ref') or '').strip()
    position = (data.get('position') or 'before_today').strip()

    if not selector:
        return jsonify(error='selector required'), 400
    if not re.match(r'^[A-Z]{2,20}$', marker):
        return jsonify(error='invalid marker name'), 400

    note_path = _resolve_to_nb_path(selector)
    if not note_path or not Path(note_path).exists():
        return jsonify(error='note not found'), 404

    note_path = Path(note_path)
    text      = note_path.read_text(errors='replace')
    line      = f'> {marker}: {ref}' if ref else f'> {marker}:'

    if position == 'before_today':
        text = _insert_before_today(text, line)
    elif position == 'today_section':
        today   = datetime.now().strftime('%Y-%m-%d')
        heading = f'## {today}'
        if heading in text:
            idx  = text.index(heading) + len(heading)
            text = text[:idx] + f'\n\n{line}' + text[idx:]
        elif '> TODAY:' in text:
            text = text.replace('> TODAY:', f'{heading}\n\n{line}\n\n> TODAY:', 1)
        else:
            text = text.rstrip('\n') + f'\n\n{line}\n'
    else:  # 'end'
        text = text.rstrip('\n') + f'\n\n{line}\n'

    note_path.write_text(text)

    notebook = selector.split(':')[0]
    nb_root  = NB_DIR / notebook
    rel      = note_path.relative_to(nb_root)
    env      = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    subprocess.run(['git', 'add', str(rel)], cwd=str(nb_root), capture_output=True, env=env)
    subprocess.run(['git', 'commit', '-m', f'[nb] {marker}: {ref or selector}'],
                   cwd=str(nb_root), capture_output=True, env=env)

    return jsonify(ok=True, line=line)


# Test battery snapshot: the app can't run its own pytest/Playwright suite, so the snapshot of the
# last run lives in .test-status.json committed in THIS repo (2026-10-15) -- so COPY . . ships it
# into the container image, where the badge is actually read (the first cut read the sibling
# nb-web-tests repo, absent from the image, so the badge never showed there). .tools/run-tests.sh
# (in nb-web-tests) writes it after a run; djp commits it to bless a number, and a rebuild ships
# it. _TESTS_DIR is only for can_run -- whether the suite can be launched from here at all.
_APP_DIR   = Path(__file__).resolve().parent
_TESTS_DIR = _APP_DIR.parent / 'nb-web-tests'


def _test_snapshot_behind(ran_commit):
    """Real commits on HEAD since the run, ignoring a commit that only re-blesses the snapshot
    file (committing .test-status.json shouldn't make the badge call itself stale). None when git
    isn't available here (e.g. the container image has no .git)."""
    if not ran_commit:
        return None
    try:
        r = subprocess.run(['git', '-C', str(_APP_DIR), 'rev-list', '--count',
                            f'{ran_commit}..HEAD', '--', '.', ':(exclude).test-status.json'],
                           capture_output=True, text=True, timeout=5)
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


@app.route('/api/test-status')
def api_test_status():
    """The test battery's last recorded run (tech), for the test_badge pill and `sysadmin tests`.
    Reads the committed snapshot .test-status.json; `stale` when real code has landed since the
    run; `can_run` when the tests repo is present (so the Run links only show where they work)."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403
    can_run = _TESTS_DIR.is_dir()
    try:
        data = json.loads((_APP_DIR / '.test-status.json').read_text())
    except (OSError, ValueError):
        return jsonify({'available': False, 'reason': 'never-run', 'can_run': can_run})
    ran = str(data.get('nb_web_commit') or '')
    behind = _test_snapshot_behind(ran)
    return jsonify({
        'available': True,
        'passed': data.get('passed'), 'total': data.get('total'), 'failed': data.get('failed'),
        'ran': data.get('ran'), 'commit': ran or None,
        'tests_commit': data.get('tests_commit'),
        'files': data.get('files'), 'failures': data.get('failures') or [],
        'stale': bool(behind), 'behind': behind, 'can_run': can_run,
    })


@app.route('/api/sysadmin')
def api_sysadmin():
    """Return sysadmin dashboard data: notebook inventory, plugin list, config file status."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify(error='forbidden'), 403

    # ── Notebook inventory ────────────────────────────────────────────────────
    notebooks = []
    for entry in sorted(NB_DIR.iterdir()):
        if not entry.is_dir() or entry.name.startswith('.'):
            continue
        dotfile = entry / f'.{entry.name}.md'
        has_dot = dotfile.exists()
        plugins_list = []
        wired = False
        remote = ''
        branch = ''
        if has_dot:
            try:
                meta, _ = parse_frontmatter(dotfile.read_text())
                plugins_list = meta.get('plugins') or []
                if isinstance(plugins_list, str):
                    plugins_list = [plugins_list]
            except Exception:
                pass
        git_dir = entry / '.git'
        if git_dir.exists():
            try:
                r = subprocess.run(['git', 'remote', 'get-url', 'origin'],
                                   cwd=str(entry), capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    wired = True
                    remote = r.stdout.strip().split('/')[-1].replace('.git', '')
            except Exception:
                pass
            try:
                r = subprocess.run(['git', 'rev-parse', '--abbrev-ref', 'HEAD'],
                                   cwd=str(entry), capture_output=True, text=True, timeout=5)
                branch = r.stdout.strip()
            except Exception:
                pass
        has_checks = (entry / '.checks').is_dir()
        try:
            count = len([f for f in entry.rglob('*.md')
                         if not f.name.startswith('.') and f.is_file()])
        except Exception:
            count = 0
        notebooks.append({
            'name':       entry.name,
            'has_dotfile': has_dot,
            'wired':      wired,
            'remote':     remote,
            'branch':     branch,
            'plugins':    plugins_list,
            'has_checks': has_checks,
            'note_count': count,
            'selector':   f'{entry.name}:.{entry.name}.md' if has_dot else None,
        })

    # ── Plugin list ───────────────────────────────────────────────────────────
    settings_path = Path(__file__).parent / 'nb-settings.json'
    plugins = []
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text())
            plugins = settings.get('plugins') or []
        except Exception:
            pass

    # ── Key config files ──────────────────────────────────────────────────────
    # Note: 'Global dotfile' keeps the special-cased '.nb:.nb.md' selector (see
    # api_note()'s admin-gated special case above) rather than an absolute path --
    # the other four never had a real selector form (no notebook is ever named
    # '.nb', and '/api/note' rejects any dotfolder filename containing '/'), so
    # they resolve as plain absolute paths instead.
    config_files = [
        {'label': 'Global dotfile',  'selector': '.nb:.nb.md',           'exists': (NB_DIR / '.nb.md').exists()},
        {'label': 'Manifest',        'selector': str(NB_DIR / '.manifest.md'),               'exists': (NB_DIR / '.manifest.md').exists()},
        {'label': 'Checks index',    'selector': str(NB_DIR / '.checks' / 'check-index.md'), 'exists': (NB_DIR / '.checks' / 'check-index.md').exists()},
        {'label': 'Guards rule',     'selector': str(NB_DIR / '.rules' / 'guards.md'),       'exists': (NB_DIR / '.rules' / 'guards.md').exists()},
        {'label': 'Tools index',     'selector': str(NB_DIR / '.tools' / 'tools.md'),        'exists': (NB_DIR / '.tools' / 'tools.md').exists()},
        {'label': 'nb-settings',     'path': str(settings_path),         'exists': settings_path.exists()},
    ]

    return jsonify({
        'notebooks':    notebooks,
        'plugins':      plugins,
        'config_files': config_files,
        'check_count':  len(list(CHECK_DIR.glob('*.sh'))) if CHECK_DIR.is_dir() else 0,
    })


@app.route('/api/sysadmin/crontab')
def api_sysadmin_crontab():
    """Return the current user's crontab, parsed into schedule/command/description.

    A `#`-comment line (or contiguous run of them) immediately above an entry
    is taken as that entry's description -- the convention already used for
    the publish-sweep entry (see nb-sweep-log/check-sweep.py). No crontab at
    all (crontab -l exits 1) is a normal, valid state, not an error.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify(error='forbidden'), 403

    try:
        r = subprocess.run(['crontab', '-l'], capture_output=True, text=True, timeout=5)
    except Exception as e:
        return jsonify({'entries': [], 'error': str(e)})

    entries = []
    pending_desc = []
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            line = line.rstrip()
            if not line.strip():
                pending_desc = []
                continue
            if line.lstrip().startswith('#'):
                pending_desc.append(line.lstrip('#').strip())
                continue
            m = re.match(r'^(\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+(.*)$', line)
            if m:
                entries.append({
                    'schedule':    m.group(1),
                    'command':     m.group(2),
                    'description': ' '.join(pending_desc),
                })
            pending_desc = []

    return jsonify({'entries': entries})


# ---------------------------------------------------------------------------
# API: User management (admin+)
# ---------------------------------------------------------------------------

def _may_manage_user(caller, username, target_level):
    """An admin manages only accounts below its own level (itself too, for name and password);
    tech manages anyone. Before 2026-10-13 only the NEW level was checked, so an admin could set
    a tech account's password and log in as it (test_admin_escalation.py, invariant 80)."""
    if caller.get('level') == 'tech' or caller.get('username') == username:
        return True
    lv = lambda x: LEVELS.index(x) if x in LEVELS else 0  # noqa: E731
    return lv(target_level) < lv(caller.get('level', 'guest'))


def _set_fm_lines(text, updates):
    """Rewrite top-level frontmatter keys in `text` (a key's indented lines go with it), keeping
    every other line and the body. updates: {key: yaml-text value}, the value already rendered."""
    if not text.startswith('---\n'):
        text = '---\n---\n' + text
    end = text.index('\n---', 3)
    lines, out, skip = text[4:end].split('\n'), [], False
    for ln in lines:
        key = ln.split(':', 1)[0] if ln[:1].strip() and ':' in ln else None
        if key is not None:
            skip = key in updates
        elif not ln[:1].strip() and ln.strip() and skip:
            continue
        if not skip:
            out.append(ln)
    out += [f'{k}:{v}' for k, v in updates.items()]
    return '---\n' + '\n'.join(l for l in out if l != '') + text[end:]


def _admin_check():
    """Return error response or None. Requires admin+ level."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify(error='forbidden'), 403
    return None

def _read_all_users():
    """Return sorted list of user dicts (no password_hash)."""
    users = []
    if not USERS_DIR.exists():
        return users
    for path in sorted(USERS_DIR.glob('*.md')):
        stem = path.stem
        if not _RE_USERNAME.match(stem):
            continue
        try:
            meta, _ = parse_frontmatter(path.read_text())
            nbs = meta.get('notebooks')
            users.append({
                'username':  stem,
                'name':      str(meta.get('name', stem)),
                'level':     str(meta.get('level', 'user')),
                'notebooks': list(nbs) if isinstance(nbs, (list, tuple)) else [],
                'selector':  f'.users:{stem}.md',
            })
        except Exception:
            continue
    users.sort(key=lambda u: (LEVELS.index(u['level']) if u['level'] in LEVELS else 0, u['username']), reverse=True)
    return users

@app.route('/api/users')
def api_list_users():
    err = _admin_check()
    if err: return err
    return jsonify({'users': _read_all_users()})

@app.route('/api/users', methods=['POST'])
def api_create_user():
    err = _admin_check()
    if err: return err
    data     = request.get_json(force=True) or {}
    username = (data.get('username') or '').strip().lower()
    name     = (data.get('name') or '').strip()
    level    = (data.get('level') or 'user').strip()
    password = (data.get('password') or '').strip()
    notebooks = data.get('notebooks') or []

    if not username or not _RE_USERNAME.match(username):
        return jsonify(error='Invalid username'), 400
    if level not in LEVELS:
        return jsonify(error='Invalid level'), 400
    if not password:
        return jsonify(error='Password required'), 400

    # Prevent privilege escalation: can't create user with higher level than yourself
    caller = session.get('user', {})
    if LEVELS.index(level) > LEVELS.index(caller.get('level', 'guest')):
        return jsonify(error='Cannot create user with higher level than your own'), 403
    # notebooks: is a hard access-scope boundary (enforced in _notebook_scope_check) --
    # only tech may set it, at creation or later, same as editing an existing user.
    if notebooks and caller.get('level') != 'tech':
        return jsonify(error='Only tech can set notebooks scope'), 403

    path = USERS_DIR / f'{username}.md'
    if path.exists():
        return jsonify(error=f'User {username!r} already exists'), 409

    pw_hash = generate_password_hash(password)
    nb_yaml = '\n'.join(f'  - {nb}' for nb in notebooks) if notebooks else ''
    nb_line  = f'notebooks:\n{nb_yaml}' if nb_yaml else 'notebooks: []'
    content  = f'---\nname: {name or username}\nlevel: {level}\n{nb_line}\npassword_hash: "{pw_hash}"\n---\n'
    USERS_DIR.mkdir(exist_ok=True)
    path.write_text(content)
    return jsonify({'success': True, 'selector': f'.users:{username}.md'})

@app.route('/api/users/<username>', methods=['PUT'])
def api_update_user(username):
    err = _admin_check()
    if err: return err
    if not _RE_USERNAME.match(username):
        return jsonify(error='Invalid username'), 400

    path = USERS_DIR / f'{username}.md'
    if not path.exists():
        return jsonify(error='User not found'), 404

    data     = request.get_json(force=True) or {}
    caller   = session.get('user', {})

    try:
        raw = path.read_text()
        meta, body = parse_frontmatter(raw)
    except Exception:
        return jsonify(error='Could not read user card'), 500
    if not _may_manage_user(caller, username, str(meta.get('level', 'user'))):
        return jsonify(error='Only tech can manage an account at or above your own level'), 403

    if 'name' in data:
        meta['name'] = str(data['name']).strip()
    if 'level' in data:
        new_level = str(data['level']).strip()
        if new_level not in LEVELS:
            return jsonify(error='Invalid level'), 400
        if LEVELS.index(new_level) > LEVELS.index(caller.get('level', 'guest')):
            return jsonify(error='Cannot elevate user above your own level'), 403
        meta['level'] = new_level
    if 'notebooks' in data:
        # notebooks: is a hard access-scope boundary (enforced in
        # _notebook_scope_check), not an ordinary profile field -- only
        # tech may change it, in either direction (setting OR clearing a
        # restriction), so an admin-level caller can't quietly widen their
        # own or another account's scope back open.
        if caller.get('level') != 'tech':
            return jsonify(error='Only tech can edit notebooks scope'), 403
        meta['notebooks'] = list(data['notebooks'])
    if 'password' in data and data['password']:
        meta['password_hash'] = generate_password_hash(str(data['password']))

    # Rewrite only the changed keys: the old full rewrite dropped every other field (2026-10-13)
    updates = {}
    if 'name' in data:
        updates['name'] = f' {meta["name"]}'
    if 'level' in data:
        updates['level'] = f' {meta["level"]}'
    if 'notebooks' in data:
        nbs = meta['notebooks']
        updates['notebooks'] = ''.join(f'\n  - {nb}' for nb in nbs) if nbs else ' []'
    if 'password' in data and data['password']:
        updates['password_hash'] = f' "{meta["password_hash"]}"'
    path.write_text(_set_fm_lines(raw, updates))
    return jsonify({'success': True})

@app.route('/api/users/<username>', methods=['DELETE'])
def api_delete_user(username):
    err = _admin_check()
    if err: return err
    if not _RE_USERNAME.match(username):
        return jsonify(error='Invalid username'), 400
    caller = session.get('user', {})
    if caller.get('username') == username:
        return jsonify(error='Cannot delete your own account'), 400
    path = USERS_DIR / f'{username}.md'
    if not path.exists():
        return jsonify(error='User not found'), 404
    try:
        target_level = str(parse_frontmatter(path.read_text())[0].get('level', 'user'))
    except Exception:
        target_level = 'tech'
    if not _may_manage_user(caller, username, target_level):
        return jsonify(error='Only tech can delete an account at or above your own level'), 403
    path.unlink()
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# API: Rename / Move note
# ---------------------------------------------------------------------------

def _resolve_dest_dir(dest: str) -> 'Path | None':
    """Resolve nb move dest like 'work:folder/file.md' or 'work:folder/' to the directory, or
    None if it isn't inside the notebook it names ('home:../../' used to reach out of ~/.nb;
    found 2026-10-08, test_path_endpoints.py)."""
    if ':' in dest:
        nb_name, rest = dest.split(':', 1)
        folder = rest.strip('/')
    else:
        nb_name = dest.strip('/')
        folder = ''
    if not _safe_notebook(nb_name):
        return None
    base = Path(os.path.normpath(NB_DIR / nb_name))
    p = Path(os.path.normpath(base / folder)) if folder else base
    try:
        p.relative_to(base)
    except ValueError:
        return None
    # If dest included a filename (has an extension), return its parent directory
    return p.parent if p.suffix else p


def _place_refusal(user, d, write=True):
    """None if `user` may write into (or, write=False, read) the folder `d`, else an error
    response. 'user' level to write (invariant 17), the account's notebooks: scope (a `dest`
    or a path never reaches _notebook_scope_check), and access to that folder's own config.
    Folder delete/rename/move/copy and note move/copy destinations had none of this until
    2026-10-08 (test_path_endpoints.py)."""
    if d is None:
        return jsonify({'success': False, 'error': 'not a folder in a notebook'}), 400
    if write and not _level_gte(user.get('level', ''), 'user'):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    try:
        nb = Path(os.path.normpath(d)).relative_to(os.path.normpath(NB_DIR)).parts[0]
    except (ValueError, IndexError):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    if not _safe_notebook(nb) or not _notebook_in_scope(user, nb) \
            or not _can_access(user, {}, _folder_config(nb, d)):
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    return None


@app.route('/api/note/rename', methods=['POST'])
def api_rename():
    """Rename the note file (and its annotation sidecar if present)."""
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    name     = data.get('name', '').strip()
    if not selector or not name:
        return jsonify({'error': 'selector and name required'}), 400

    user = session.get('user', {})
    if not _can_write(user, selector):
        return jsonify({'error': 'forbidden'}), 403
    blocked = _locked(_resolve_to_nb_path(selector))
    if blocked:
        return blocked

    path_r = run_nb('show', selector, '--path')
    if not nb_ok(path_r):
        return jsonify({'error': 'not found'}), 404
    fpath = Path(path_r['stdout'].strip())

    # Sanitize: allow word chars, hyphens, underscores, dots
    new_stem = re.sub(r'[^\w.-]+', '-', name).strip('-')
    if not new_stem:
        return jsonify({'error': 'invalid name'}), 400

    # Build new filename preserving the original extension
    if fpath.name.lower().endswith('.md.enc'):
        new_name = new_stem + '.md.enc'
    else:
        ext = fpath.suffix  # '.md', '.pdf', '.png', etc.
        new_name = new_stem + ext if not new_stem.lower().endswith(ext.lower()) else new_stem

    ann_path = _annotation_path(str(fpath))

    r = run_nb('rename', selector, new_name, '--force')
    if not nb_ok(r):
        return jsonify({'success': False, 'stderr': strip_ansi(r['stderr'])})

    # Rename annotation sidecar (non-fatal if missing or fails)
    ann_moved = False
    if ann_path.exists():
        new_ann = fpath.parent / f'.{new_name}.annotations.md'
        try:
            ann_path.rename(new_ann)
            ann_moved = True
        except OSError:
            pass

    relinked = _relink_task_note(fpath, fpath.parent / new_name)   # a task note's task follows it
    _sidecar_scan_cache.clear()
    return jsonify({'success': True, 'ann_moved': ann_moved, 'relinked': relinked})


@app.route('/api/note/move', methods=['POST'])
def api_move():
    """Move a note (and its annotation sidecar) to a new notebook/folder."""
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    dest     = data.get('dest', '').strip()   # e.g. "work:" or "tasks:folder/"
    if not selector or not dest:
        return jsonify({'error': 'selector and dest required'}), 400

    user = session.get('user', {})
    if not _can_write(user, selector):
        return jsonify({'error': 'forbidden'}), 403
    blocked = (_place_refusal(user, _resolve_dest_dir(dest))
               or _locked(_resolve_to_nb_path(selector)) or _locked(_resolve_dest_dir(dest), note=False))
    if blocked:
        return blocked

    # Capture annotation path before the move
    path_r   = run_nb('show', selector, '--path')
    fpath    = Path(path_r['stdout'].strip()) if nb_ok(path_r) else None
    ann_path = _annotation_path(str(fpath)) if fpath else None

    r = run_nb('move', selector, dest, '--force')
    if not nb_ok(r):
        return jsonify({'success': False, 'stderr': strip_ansi(r['stderr'])})

    # Move annotation sidecar to the destination directory (non-fatal)
    ann_moved = False
    if ann_path and ann_path.exists() and fpath:
        try:
            dest_dir = _resolve_dest_dir(dest)
            dest_dir.mkdir(parents=True, exist_ok=True)
            new_ann = dest_dir / f'.{fpath.name}.annotations.md'
            ann_path.rename(new_ann)
            ann_moved = True
        except OSError:
            pass

    dest_dir = _resolve_dest_dir(dest)
    relinked = _relink_task_note(fpath, dest_dir / fpath.name) if fpath and dest_dir else 0
    _sidecar_scan_cache.clear()
    return jsonify({'success': True, 'ann_moved': ann_moved, 'relinked': relinked})


@app.route('/api/note/copy', methods=['POST'])
def api_copy():
    """Copy a note (and its annotation sidecar) to a new notebook/folder."""
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    dest     = data.get('dest', '').strip()   # e.g. "work:" or "tasks:folder/"
    if not selector or not dest:
        return jsonify({'error': 'selector and dest required'}), 400

    user = session.get('user', {})
    if not _can_write(user, selector):
        return jsonify({'error': 'forbidden'}), 403
    blocked = _place_refusal(user, _resolve_dest_dir(dest)) or _locked(_resolve_dest_dir(dest), note=False)
    if blocked:
        return blocked

    fpath_r  = run_nb('show', selector, '--path')
    fpath    = Path(fpath_r['stdout'].strip()) if nb_ok(fpath_r) else None
    ann_path = _annotation_path(str(fpath)) if fpath else None

    r = run_nb('copy', selector, dest)
    if not nb_ok(r):
        return jsonify({'success': False, 'stderr': strip_ansi(r['stderr'])})

    # Copy annotation sidecar to the destination directory (non-fatal; source copy stays)
    ann_copied = False
    if ann_path and ann_path.exists() and fpath:
        try:
            import shutil as _shutil
            dest_dir = _resolve_dest_dir(dest)
            dest_dir.mkdir(parents=True, exist_ok=True)
            new_ann = dest_dir / f'.{fpath.name}.annotations.md'
            _shutil.copy2(ann_path, new_ann)
            ann_copied = True
        except OSError:
            pass

    _sidecar_scan_cache.clear()
    return jsonify({'success': True, 'ann_copied': ann_copied})


@app.route('/api/note/export-bulk', methods=['POST'])
def api_export_bulk():
    import io
    data      = request.get_json() or {}
    selectors = data.get('selectors', [])
    concat    = data.get('concat', False)
    if not selectors:
        return jsonify({'error': 'selectors required'}), 400

    parts = []
    for sel in selectors:
        fpath = _resolve_to_nb_path(sel)
        if fpath and fpath.exists():
            content = fpath.read_text(errors='replace').strip()
            title   = fpath.stem
        else:
            content = '*(not found)*'
            title   = sel
        parts.append(content if concat else f'# {title}\n\n{content}')

    compiled = '\n\n'.join(parts) if concat else '\n\n---\n\n'.join(parts)
    buf = io.BytesIO(compiled.encode('utf-8'))
    return send_file(buf, as_attachment=True,
                     download_name='nb-export.md',
                     mimetype='text/markdown')


# ---------------------------------------------------------------------------
# API: Folder operations
# ---------------------------------------------------------------------------

@app.route('/api/folder/rename', methods=['POST'])
def api_folder_rename():
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    name     = data.get('name', '').strip()
    if not selector or not name:
        return jsonify({'error': 'selector and name required'}), 400
    src_dir = _folder_selector_to_dir(selector)
    if not src_dir:
        return jsonify({'error': 'folder not found'}), 404
    blocked = _place_refusal(session.get('user', {}), src_dir) or _locked(src_dir, note=False)
    if blocked:
        return blocked
    r = run_nb('move', selector, name, '--force')
    return jsonify({'success': nb_ok(r), 'stderr': strip_ansi(r['stderr'])})


@app.route('/api/folder/move', methods=['POST'])
def api_folder_move():
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    dest     = data.get('dest', '').strip()
    if not selector or not dest:
        return jsonify({'error': 'selector and dest required'}), 400

    src_dir = _folder_selector_to_dir(selector)
    if not src_dir:
        return jsonify({'error': 'source folder not found'}), 404

    user        = session.get('user', {})
    dest_parent = _resolve_dest_dir(dest)
    blocked = (_place_refusal(user, src_dir) or _place_refusal(user, dest_parent)
               or _locked(src_dir, note=False) or _locked(dest_parent, note=False))
    if blocked:
        return blocked
    dest_dir    = dest_parent / src_dir.name
    if blocked:
        return blocked
    if dest_dir.exists():
        return jsonify({'success': False, 'stderr': f'"{src_dir.name}" already exists at the destination.'}), 400

    try:
        shutil.move(str(src_dir), str(dest_dir))
        _rebuild_dir_indexes(dest_dir)

        # Remove from source parent's .index
        src_index = src_dir.parent / '.index'
        if src_index.exists():
            lines = [l for l in src_index.read_text().splitlines() if l != src_dir.name]
            src_index.write_text('\n'.join(lines) + '\n' if lines else '')

        # Add to dest parent's .index
        dest_index = dest_parent / '.index'
        if dest_index.exists():
            existing = dest_index.read_text().splitlines()
            if src_dir.name not in existing:
                dest_index.write_text('\n'.join(existing + [src_dir.name]) + '\n')

        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        src_nb  = selector.split(':')[0]
        dest_nb = dest.split(':')[0]
        subprocess.run(['git', 'add', '-A'], cwd=str(NB_DIR / src_nb), capture_output=True, env=env)
        subprocess.run(['git', 'commit', '-m', f'[nb] Move {selector} → {dest}'],
                       cwd=str(NB_DIR / src_nb), capture_output=True, env=env)
        if dest_nb != src_nb:
            subprocess.run(['git', 'add', '-A'], cwd=str(NB_DIR / dest_nb), capture_output=True, env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb] Move {selector} → {dest}'],
                           cwd=str(NB_DIR / dest_nb), capture_output=True, env=env)

        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'stderr': str(e)})


@app.route('/api/folder/copy', methods=['POST'])
def api_folder_copy():
    """Copy an entire folder tree to a new location, rebuilding indexes properly."""
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()   # e.g. "acct_ref:hledger/"
    dest     = data.get('dest', '').strip()        # e.g. "home:" or "home:reference/"
    if not selector or not dest:
        return jsonify({'error': 'selector and dest required'}), 400

    src_dir = _folder_selector_to_dir(selector)
    if not src_dir:
        return jsonify({'error': 'source folder not found'}), 404

    user        = session.get('user', {})
    dest_parent = _resolve_dest_dir(dest)
    blocked = (_place_refusal(user, src_dir, write=False) or _place_refusal(user, dest_parent)
               or _locked(src_dir, note=False) or _locked(dest_parent, note=False))
    if blocked:
        return blocked
    dest_copy   = dest_parent / src_dir.name
    if blocked:
        return blocked
    if dest_copy.exists():
        return jsonify({'success': False, 'stderr': f'"{src_dir.name}" already exists at the destination.'}), 400

    try:
        shutil.copytree(src_dir, dest_copy, ignore=shutil.ignore_patterns('.git'))
        _rebuild_dir_indexes(dest_copy)

        # Also add the new folder to the parent's .index
        parent_index = dest_parent / '.index'
        if parent_index.exists():
            existing = parent_index.read_text().splitlines()
            if src_dir.name not in existing:
                parent_index.write_text('\n'.join(existing + [src_dir.name]) + '\n')

        dest_nb    = dest.split(':')[0]
        dest_nb_dir = NB_DIR / dest_nb
        import subprocess as _sp
        _sp.run(['git', 'add', '-A'], cwd=dest_nb_dir, capture_output=True)
        _sp.run(['git', 'commit', '-m', f'[nb] Copy {selector} → {dest}'],
                cwd=dest_nb_dir, capture_output=True)

        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'stderr': str(e)})


@app.route('/api/folder', methods=['DELETE'])
def api_folder_delete():
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    d = _folder_selector_to_dir(selector)
    if not d:
        return jsonify({'error': 'folder not found'}), 404
    blocked = _place_refusal(session.get('user', {}), d) or _locked(d, note=False)
    if blocked:
        return blocked
    r = run_nb('folders', 'delete', selector, '--force')
    return jsonify({'success': nb_ok(r), 'stderr': strip_ansi(r['stderr'])})


@app.route('/api/folder/lock', methods=['GET', 'POST', 'DELETE'])
def api_folder_lock():
    if request.method == 'GET':
        selector = request.args.get('selector', '').strip()
        if not selector:
            return jsonify({'error': 'selector required'}), 400
        folder_path = _folder_selector_to_dir(selector)
        if not folder_path:
            return jsonify({'error': 'folder not found'}), 404
        lk = folder_path / '.nb-lock'
        ul = folder_path / '.nb-unlock'
        can = _may_lock(session.get('user', {}), _notebook_for_path(folder_path), folder_path / '.x')
        if lk.exists():
            return jsonify({'locked': True,  'reason': lk.read_text(errors='replace').strip() or None, 'can_lock': can})
        if ul.exists():
            return jsonify({'locked': False, 'reason': ul.read_text(errors='replace').strip() or None, 'can_lock': can})
        return jsonify({'locked': False, 'reason': None, 'can_lock': can})

    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    folder_path = _folder_selector_to_dir(selector)
    if not folder_path:
        return jsonify({'error': 'folder not found'}), 404
    # locking and unlocking: admin, with access to the folder (2026-10-07; was anyone)
    user = session.get('user', {})
    if not _may_lock(user, _notebook_for_path(folder_path), folder_path / '.x'):
        return jsonify({'error': 'forbidden'}), 403
    lk = folder_path / '.nb-lock'
    ul = folder_path / '.nb-unlock'
    if request.method == 'POST':
        reason = data.get('reason', '').strip()
        content = reason + '\n' if reason else ''
        if ul.exists():
            ul.rename(lk)          # .nb-unlock → .nb-lock (preserve existing content)
            if reason:             # only overwrite if a new reason was supplied
                lk.write_text(content)
        else:
            lk.write_text(content)
        return jsonify({'ok': True})
    else:
        if lk.exists():
            lk.rename(ul)          # .nb-lock → .nb-unlock (preserve reason for next time)
        return jsonify({'ok': True})


@app.route('/api/nb/lock', methods=['GET', 'POST', 'DELETE'])
def api_nb_lock():
    if request.method == 'GET':
        notebook = request.args.get('notebook', '').strip()
        if not notebook or not _safe_notebook(notebook):
            return jsonify({'error': 'notebook required'}), 400
        lk = nb_dir_for(notebook) / '.nb-lock'
        ul = nb_dir_for(notebook) / '.nb-unlock'
        if lk.exists():
            return jsonify({'locked': True,  'reason': lk.read_text(errors='replace').strip() or None})
        if ul.exists():
            return jsonify({'locked': False, 'reason': ul.read_text(errors='replace').strip() or None})
        return jsonify({'locked': False, 'reason': None})

    data     = request.get_json() or {}
    notebook = data.get('notebook', '').strip()
    if not notebook or not _safe_notebook(notebook):
        return jsonify({'error': 'notebook required'}), 400
    if not _may_lock(session.get('user', {}), notebook):    # lock_level:, default admin
        return jsonify({'error': 'forbidden'}), 403
    lk = nb_dir_for(notebook) / '.nb-lock'
    ul = nb_dir_for(notebook) / '.nb-unlock'
    if request.method == 'POST':
        reason = data.get('reason', '').strip()
        content = reason + '\n' if reason else ''
        if ul.exists():
            ul.rename(lk)
            if reason:
                lk.write_text(content)
        else:
            lk.write_text(content)
        return jsonify({'ok': True})
    else:
        if lk.exists():
            lk.rename(ul)
        return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# API: Note history (git-backed undo)
# ---------------------------------------------------------------------------

def _nb_root_and_rel(fpath):
    """Return (nb_root_Path, rel_path_str) for a file inside NB_DIR."""
    parts = fpath.relative_to(NB_DIR).parts
    nb_root = NB_DIR / parts[0]
    rel_path = str(fpath.relative_to(nb_root))
    return nb_root, rel_path


@app.route('/api/note/history')
def api_note_history():
    selector = request.args.get('selector', '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    fpath = _resolve_to_nb_path(selector)
    if not fpath:
        return jsonify({'error': 'not found'}), 404
    nb_root, rel_path = _nb_root_and_rel(fpath)
    r = subprocess.run(
        ['git', 'log', '--format=%H\t%s\t%cd', '--date=short', '--', rel_path],
        capture_output=True, text=True, cwd=str(nb_root))
    commits = []
    for line in r.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split('\t', 2)
        commits.append({
            'hash':    parts[0] if len(parts) > 0 else '',
            'subject': parts[1] if len(parts) > 1 else '',
            'date':    parts[2] if len(parts) > 2 else '',
        })
    return jsonify({'commits': commits})


@app.route('/api/note/version')
def api_note_version():
    selector = request.args.get('selector', '').strip()
    git_hash = request.args.get('hash', '').strip()
    if not selector or not git_hash:
        return jsonify({'error': 'selector and hash required'}), 400
    if not re.match(r'^[0-9a-f]{4,64}$', git_hash):
        return jsonify({'error': 'invalid hash'}), 400
    if not _can_write(session.get('user', {}), selector):
        return jsonify({'error': 'forbidden'}), 403
    fpath = _resolve_to_nb_path(selector)
    if not fpath:
        return jsonify({'error': 'not found'}), 404
    nb_root, rel_path = _nb_root_and_rel(fpath)
    r = subprocess.run(
        ['git', 'show', f'{git_hash}:{rel_path}'],
        capture_output=True, text=True, cwd=str(nb_root))
    if r.returncode != 0:
        return jsonify({'error': r.stderr.strip()}), 404
    raw = r.stdout
    meta, body = parse_frontmatter(raw)
    title = meta.get('title') or meta.get('name') or note_title(fpath.name, body)
    return jsonify({'raw': raw, 'body': body, 'meta': meta, 'title': title,
                    'type': classify(fpath.name, fpath.relative_to(NB_DIR).parts[0]),
                    'hash': git_hash})


@app.route('/api/note/restore', methods=['POST'])
def api_note_restore():
    data     = request.get_json() or {}
    selector = data.get('selector', '').strip()
    git_hash = data.get('hash', '').strip()
    if not selector or not git_hash:
        return jsonify({'error': 'selector and hash required'}), 400
    if not re.match(r'^[0-9a-f]{4,64}$', git_hash):
        return jsonify({'error': 'invalid hash'}), 400
    if not _can_write(session.get('user', {}), selector):
        return jsonify({'error': 'forbidden'}), 403
    fpath = _resolve_to_nb_path(selector)
    if not fpath:
        return jsonify({'error': 'not found'}), 404
    blocked = _locked(fpath)
    if blocked:
        return blocked
    nb_root, rel_path = _nb_root_and_rel(fpath)
    r = subprocess.run(
        ['git', 'show', f'{git_hash}:{rel_path}'],
        capture_output=True, text=True, cwd=str(nb_root))
    if r.returncode != 0:
        return jsonify({'error': r.stderr.strip()}), 500
    fpath.write_text(r.stdout)
    subprocess.run(['git', 'add', '--', rel_path], cwd=str(nb_root))
    subprocess.run(
        ['git', 'commit', '-m', f'[nb] Restore: {fpath.name} to {git_hash[:7]}'],
        cwd=str(nb_root))
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# API: Config / settings
# ---------------------------------------------------------------------------

@app.route('/api/config')
def api_config():
    settings = {}
    for key in ('editor', 'nb_dir', 'default_extension', 'limit', 'auto_sync',
                'color_theme', 'encryption_tool'):
        r = run_nb('settings', 'get', key)
        if nb_ok(r):
            settings[key] = r['stdout']
    return jsonify({'settings': settings})


@app.route('/api/nb-settings', methods=['GET', 'PATCH'])
def api_nb_settings():
    global _settings
    if request.method == 'PATCH':
        patch = request.get_json(silent=True) or {}
        validated = {}
        for key, val in patch.items():
            if key not in _SETTINGS_SCHEMA:
                return jsonify({'error': f'Unknown setting: {key}'}), 400
            try:
                validated[key] = _SETTINGS_SCHEMA[key]['coerce'](val)
            except Exception as e:
                return jsonify({'error': f'Invalid value for {key}: {e}'}), 400
        _save_settings(validated)
        _settings = _load_settings()
    # codeblock_access isn't a settings.json key (see _SETTINGS_SCHEMA) -- it
    # lives in ~/.nb/.nb.md's frontmatter, resolved via _effective_setting().
    # Merged in read-only here so the frontend's _cbAccess gate (nbweb-codeblocks.js)
    # has something real to read; a PATCH naming it still 400s as an unknown setting.
    resp = dict(_settings)
    resp['codeblock_access'] = _effective_setting('codeblock_access') or {}
    return jsonify(resp)


@app.route('/api/locale')
def api_locale():
    lang = (_effective_setting('lang') or 'en')
    locale_path = Path(__file__).parent / 'locales' / f'{lang}.json'
    if not locale_path.exists():
        locale_path = Path(__file__).parent / 'locales' / 'en.json'
    try:
        return app.response_class(
            response=locale_path.read_text(encoding='utf-8'),
            mimetype='application/json'
        )
    except Exception:
        return jsonify({}), 500


# ---------------------------------------------------------------------------
# Plugin manager
# ---------------------------------------------------------------------------

@app.route('/nb-web-plugins/<path:filename>')
def serve_web_plugin(filename):
    """Serve managed plugin JS files from ~/.nb/.web/plugins/."""
    return send_from_directory(str(WEB_PLUGINS_DIR), filename)


_COURIER_PRIME_DIR = WEB_DIR / 'external' / 'nbweb-cine-fonts'
_COURIER_PRIME_ALLOWED = {
    'Courier Prime.otf', 'Courier Prime Bold.otf',
    'Courier Prime Italic.otf', 'Courier Prime Bold Italic.otf',
}

@app.route('/fonts/courier-prime/<path:filename>')
def serve_courier_prime(filename):
    """Serve Courier Prime OTF files bundled with the nbweb-cine plugin."""
    if filename not in _COURIER_PRIME_ALLOWED or not _COURIER_PRIME_DIR.is_dir():
        return '', 404
    return send_from_directory(str(_COURIER_PRIME_DIR), filename)


_RE_PLUGIN_TAG = re.compile(r'^//\s*@(\w+)\s*(.*?)\s*$')

def _read_plugin_meta(path: Path) -> dict:
    """Parse @tag comment header from a plugin JS file.

    Reads only the leading comment block (stops at the first non-comment line).
    Returns a dict with keys: name, version, type, homepage — empty strings for
    any tag that is absent or has no value.
    """
    meta = {'name': '', 'version': '', 'type': 'plugin', 'homepage': ''}
    try:
        with path.open(encoding='utf-8', errors='replace') as fh:
            for line in fh:
                line = line.rstrip('\n')
                if not line.startswith('//'):
                    break
                m = _RE_PLUGIN_TAG.match(line)
                if m:
                    tag, val = m.group(1), m.group(2)
                    if tag in meta:
                        meta[tag] = val
    except OSError:
        pass
    if not meta['name']:
        meta['name'] = path.stem
    return meta


def _plugin_filename_from_url(url: str) -> str:
    """Extract a safe filename from a URL or path."""
    from urllib.parse import urlparse
    name = urlparse(url).path.split('/')[-1] or 'plugin.js'
    name = re.sub(r'[^\w.\-]', '_', name)
    if not name.endswith('.js'):
        name += '.js'
    return name


@app.route('/api/plugins/install', methods=['POST'])
def api_plugin_install():
    """Download, copy, or upload a plugin JS file into WEB_PLUGINS_DIR, register in settings."""
    global _settings
    WEB_PLUGINS_DIR.mkdir(parents=True, exist_ok=True)

    ct = request.content_type or ''
    if 'multipart/form-data' in ct:
        # Browser file upload via Browse button
        f = request.files.get('file')
        if not f or not f.filename:
            return jsonify({'error': 'file required'}), 400
        filename = re.sub(r'[^\w.\-]', '_', f.filename)
        if not filename.endswith('.js'):
            return jsonify({'error': 'Plugin must be a .js file'}), 400
        name = request.form.get('name', '').strip() or filename[:-3]
        dest = WEB_PLUGINS_DIR / filename
        f.save(str(dest))
        stored_url = f'/nb-web-plugins/{filename}'
    else:
        body   = request.get_json(silent=True) or {}
        source = (body.get('url') or '').strip()
        name   = (body.get('name') or '').strip()
        if not source:
            return jsonify({'error': 'url required'}), 400

        if source.startswith(('http://', 'https://')):
            filename = _plugin_filename_from_url(source)
            dest = WEB_PLUGINS_DIR / filename
            try:
                import urllib.request
                req = urllib.request.Request(source, headers={'User-Agent': 'nb-web/1.0'})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    dest.write_bytes(resp.read())
            except Exception as e:
                return jsonify({'error': f'Download failed: {e}'}), 502
            stored_url = f'/nb-web-plugins/{filename}'

        elif source.startswith('/nb-web-plugins/'):
            stored_url = source
            filename   = source.split('/')[-1]

        else:
            src_path = Path(os.path.expanduser(source))
            if not src_path.is_file():
                return jsonify({'error': f'File not found: {source}'}), 404
            filename = src_path.name
            if not filename.endswith('.js'):
                return jsonify({'error': 'Plugin must be a .js file'}), 400
            dest = WEB_PLUGINS_DIR / filename
            shutil.copy2(str(src_path), str(dest))
            stored_url = f'/nb-web-plugins/{filename}'

        if not name:
            name = filename[:-3] if filename.endswith('.js') else filename

    plugins = list(_settings.get('plugins', []))
    if any(p['url'] == stored_url for p in plugins):
        return jsonify({'error': f'Plugin already installed: {stored_url}'}), 409

    plugins.append({'url': stored_url, 'name': name, 'enabled': True, 'type': 'plugin', 'homepage': ''})
    _save_settings({'plugins': plugins})
    _settings = _load_settings()
    return jsonify({'ok': True, 'plugins': _settings['plugins']})


@app.route('/api/plugins/uninstall', methods=['DELETE'])
def api_plugin_uninstall():
    """Remove a plugin from settings; delete its file if managed."""
    global _settings
    url = (request.args.get('url') or '').strip()
    if not url:
        body = request.get_json(silent=True) or {}
        url = (body.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url required'}), 400

    current = _settings.get('plugins', [])
    target = next((p for p in current if p['url'] == url), None)
    if target is None:
        return jsonify({'error': 'Plugin not found'}), 404
    if target.get('type') in ('core', 'bundled'):
        return jsonify({'error': f'Cannot remove {target["type"]} plugin'}), 403

    plugins = [p for p in current if p['url'] != url]

    if url.startswith('/nb-web-plugins/'):
        filename = url.split('/')[-1]
        plugin_file = WEB_PLUGINS_DIR / filename
        if plugin_file.is_file():
            plugin_file.unlink()

    _save_settings({'plugins': plugins})
    _settings = _load_settings()
    return jsonify({'ok': True, 'plugins': _settings['plugins']})


@app.route('/api/plugins/toggle', methods=['PATCH'])
def api_plugin_toggle():
    """Enable or disable a plugin by URL. Core plugins cannot be toggled."""
    global _settings
    body = request.get_json(silent=True) or {}
    url     = (body.get('url') or '').strip()
    enabled = bool(body.get('enabled', True))
    if not url:
        return jsonify({'error': 'url required'}), 400

    plugins = list(_settings.get('plugins', []))
    for p in plugins:
        if p['url'] == url:
            if p.get('type') == 'core':
                return jsonify({'error': 'Cannot toggle a core plugin'}), 403
            p['enabled'] = enabled
            break
    else:
        return jsonify({'error': 'Plugin not found'}), 404

    _save_settings({'plugins': plugins})
    _settings = _load_settings()
    return jsonify({'ok': True, 'plugins': _settings['plugins']})


@app.route('/api/nb/plugin-activate', methods=['POST'])
def api_nb_plugin_activate():
    """Write a plugin config file into a notebook directory to activate that plugin."""
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'admin'):
        return jsonify({'error': 'Admin access required'}), 403
    body        = request.get_json(silent=True) or {}
    notebook    = (body.get('notebook') or '').strip()
    config_file = (body.get('config_file') or '').strip()
    default_cfg = body.get('default_config', {})
    if not notebook or not config_file:
        return jsonify({'error': 'notebook and config_file required'}), 400
    if not re.match(r'^\.nb-[\w-]+\.json$', config_file):
        return jsonify({'error': 'config_file must match .nb-<name>.json'}), 400
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir() or not (nb_path / '.index').exists():
        return jsonify({'error': f'Notebook not found: {notebook}'}), 404
    dest = nb_path / config_file
    if dest.exists():
        return jsonify({'error': f'{config_file} already exists in {notebook}'}), 409
    try:
        content = json.dumps(default_cfg, indent=2) if isinstance(default_cfg, dict) else '{}'
        dest.write_text(content + '\n', encoding='utf-8')
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    return jsonify({'ok': True, 'path': str(dest)})


# ---------------------------------------------------------------------------
# NbWeb-cine: film production scheduling
# ---------------------------------------------------------------------------

def _cine_int(val, default=None):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _expand_subfields(meta):
    """Second-pass YAML parse: any string value that is itself valid YAML dict/list
    becomes a nested structure.  Block scalars (|) are already plain strings after
    parse_frontmatter; this makes e.g. tech: {camera:…, sound:…, lights:…}.
    Falls back to the original string on parse failure or non-mapping/non-list result.
    """
    if not _YAML_OK:
        return meta
    out = {}
    for k, v in meta.items():
        if isinstance(v, str) and v.strip():
            try:
                parsed = _yaml.safe_load(v)
                if isinstance(parsed, (dict, list)):
                    out[k] = parsed
                    continue
            except Exception:
                pass
        out[k] = v
    return out


def _cine_csv(val):
    if not val:
        return []
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    return [v.strip() for v in str(val).replace('\n', ',').split(',') if v.strip()]


@app.route('/api/cine/data')
def api_cine_data():
    """Return all shots + lookup maps + project config for a cine notebook.

    Response: { shots, actors (from cast/), locations, resources, config }
    Shots are sorted by day then seq.
    """
    notebook = request.args.get('notebook', '').strip()
    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'error': 'notebook not found'}), 404

    config = {}
    cine_json = nb_path / '.nb-cine.json'
    if cine_json.exists():
        try:
            config = json.loads(cine_json.read_text())
        except Exception:
            pass
    else:
        nb_cfg = _notebook_config(notebook)
        config = nb_cfg.get('cine') or {}

    shots = []
    shots_dir = nb_path / 'shots'
    if shots_dir.is_dir():
        for f in sorted(f for f in shots_dir.glob('*.md') if not f.name.startswith('.')):
            try:
                meta, _ = parse_frontmatter(f.read_text(errors='replace'))
                expanded  = _expand_subfields(meta)

                # resources: block-scalar dict/list passes through; legacy CSV strings
                # are normalised to a list for backward-compat with the frontend counter.
                _res_raw = expanded.get('resources', '')
                resources = _res_raw if isinstance(_res_raw, (dict, list)) \
                            else _cine_csv(_res_raw)

                shots.append({
                    'selector':  f'{notebook}:shots/{f.name}',
                    'filename':  f.name,
                    'type':      meta.get('type', 'scene'),
                    'day':       _cine_int(meta.get('day')),
                    'seq':       _cine_int(meta.get('seq'), 999),
                    'scene':     str(meta.get('scene', '')),
                    'shot':      str(meta.get('shot', '')),
                    'alias':     str(meta.get('alias', '')),
                    'day_night': str(meta.get('day_night', '')).upper()[:1],
                    'int_ext':   str(meta.get('int_ext', '')).upper()[:1],
                    'desc':      str(meta.get('desc', '')).strip(),
                    'loc':       str(meta.get('loc', '')),
                    'cameras':   str(meta.get('cameras', '')),
                    'lens':      str(meta.get('lens', '')),
                    'platform':  str(meta.get('platform', '')),
                    'actors':    _cine_csv(
                                     meta.get('actors') or
                                     (expanded.get('cast') or {}).get('actors', '')
                                 ),
                    'resources': resources,
                    # expanded sub-block dicts
                    'tech':      expanded.get('tech', {}),
                    'art':       expanded.get('art', {}),
                    'cast':      expanded.get('cast', {}),
                    'locked':    bool(re.match(r'^(yes|on|true|1)$',
                                     str(meta.get('lock', '')).strip(), re.I)),
                })
            except Exception:
                pass
    shots.sort(key=lambda s: (s['day'] if s['day'] is not None else 0, s['seq']))

    def _scan_dir(subdir, code_field=None):
        """Scan a subfolder of .md files into a lookup dict.

        code_field=None keys by filename stem; otherwise by that frontmatter field.
        """
        out = {}
        d = nb_path / subdir
        if d.is_dir():
            for f in (x for x in d.glob('*.md') if not x.name.startswith('.')):
                try:
                    meta, _ = parse_frontmatter(f.read_text(errors='replace'))
                    code = f.stem if code_field is None \
                           else str(meta.get(code_field, '')).strip()
                    if code:
                        out[code] = {
                            'selector': f'{notebook}:{subdir}/{f.name}',
                            'meta': {k: str(v).strip() if v is not None else ''
                                     for k, v in meta.items()},
                        }
                except Exception:
                    pass
        return out

    # characters/ keyed by stem (BILL, AMY…); cast/ keyed by stem (jim_dandy…)
    characters = _scan_dir('characters')
    cast       = _scan_dir('cast')
    locations  = _scan_dir('locations', 'alias')
    resources  = _scan_dir('resources', 'code')

    scenes = []
    script_cover = None
    script_dir = nb_path / 'script'
    if script_dir.is_dir():
        for f in sorted(script_dir.glob('*.md')):
            try:
                meta, body = parse_frontmatter(f.read_text(errors='replace'))
                # Captured in the same walk that already skips this file for
                # scenes below -- avoids a second script_dir scan just for this.
                if meta.get('type') == 'script' and script_cover is None:
                    script_cover = {
                        'selector': f'{notebook}:script/{f.name}',
                        'title':    str(meta.get('title', '') or notebook),
                    }
                if meta.get('type') != 'scene':
                    continue  # skip cover page and non-scene files
                synopsis = next(
                    (l.strip() for l in body.splitlines() if l.strip() and not l.startswith('#')),
                    ''
                )
                scenes.append({
                    'selector':  f'{notebook}:script/{f.name}',
                    'alias':     str(meta.get('alias',    '')),
                    'int_ext':   str(meta.get('int_ext',  '')).upper()[:1],
                    'day_night': str(meta.get('day_night','N')).upper()[:1],
                    'loc':       str(meta.get('loc',      '')),
                    'synopsis':  synopsis[:120],
                })
            except Exception:
                pass
    def _scene_sort_key(s):
        v = s['alias']
        return (int(v) if v.isdigit() else 999, v)
    scenes.sort(key=_scene_sort_key)

    # Build a lookup for scene resolution: alias → selector, stem → selector
    _scene_lookup = {}
    for sc in scenes:
        if sc['alias']:
            _scene_lookup[sc['alias'].lower()] = sc['selector']
        stem = sc['selector'].rsplit('/', 1)[-1]
        if stem.endswith('.md'):
            stem = stem[:-3]
        _scene_lookup[stem.lower()] = sc['selector']

    def _resolve_scene_refs(raw):
        """Split a comma-separated scenes: field, resolve each to a selector."""
        resolved = []
        for token in re.split(r'[,\s]+', str(raw or '')):
            token = token.strip()
            if not token:
                continue
            sel = _scene_lookup.get(token.lower())
            resolved.append({'ref': token, 'selector': sel})
        return resolved

    _project = request.args.get('project', '').strip()
    storylines_dir = nb_path / 'storylines'
    if _project:
        storylines_dir = storylines_dir / _project
    lanes           = []
    _story_raws     = []   # collected before lane lookup is built
    _milestone_raws = []

    # New convention: master storyline note may live at storylines/{project}.md
    # (one level above the project subfolder) rather than inside the subfolder.
    # Check for it first so it gets an is_storyline lane even when not in the glob below.
    if _project:
        _master = nb_path / 'storylines' / f'{_project}.md'
        if _master.is_file():
            try:
                _mraw = _master.read_text(errors='replace')
                _mmeta, _ = parse_frontmatter(_mraw)
                if str(_mmeta.get('type', '')).strip().lower() in ('plotline', 'storyline'):
                    _morders = {k[len('order_'):]: v for k, v in _mmeta.items()
                                if k.startswith('order_') and str(v).strip()}
                    lanes.append({
                        'selector':     f'{notebook}:storylines/{_master.name}',
                        'filename':     _master.name,
                        'stem':         _master.stem,
                        'title':        str(_mmeta.get('title', _master.stem)),
                        'color':        str(_mmeta.get('color', '')),
                        'seq':          _cine_int(_mmeta.get('seq'), 999),
                        'is_storyline': True,
                        'orders':       _morders,
                        'locked':       bool(re.match(r'^(yes|on|true|1)$',
                                             str(_mmeta.get('lock', '')).strip(), re.I)),
                    })
            except Exception:
                pass

    if storylines_dir.is_dir():
        for f in sorted(storylines_dir.glob('*.md')):
            try:
                raw_text = f.read_text(errors='replace')
                meta, body = parse_frontmatter(raw_text)
                ftype = str(meta.get('type', '')).strip().lower()
                stem  = f.stem
                _sl_rel = f'storylines/{_project + "/" if _project else ""}{f.name}'
                if ftype in ('plotline', 'storyline'):
                    orders = {k[len('order_'):]: v
                              for k, v in meta.items()
                              if k.startswith('order_') and str(v).strip()}
                    lanes.append({
                        'selector':     f'{notebook}:{_sl_rel}',
                        'filename':     f.name,
                        'stem':         stem,
                        'title':        str(meta.get('title', stem)),
                        'color':        str(meta.get('color', '')),
                        'seq':          _cine_int(meta.get('seq'), 999),
                        'is_storyline': ftype == 'storyline',
                        'orders':       orders,
                        'locked':       bool(re.match(r'^(yes|on|true|1)$',
                                             str(meta.get('lock', '')).strip(), re.I)),
                    })
                elif ftype == 'story':
                    _story_raws.append((f, meta, stem, body))
                elif ftype == 'milestone':
                    _milestone_raws.append((f, meta, stem, body))
            except Exception:
                pass

    # Resolve storyline: by stem OR title (natural to write the title)
    _lane_lookup = {}
    for lane in lanes:
        _lane_lookup[lane['stem'].lower()]          = lane['stem']
        _lane_lookup[lane['title'].strip().lower()] = lane['stem']

    stories = []
    for f, meta, stem, body in _story_raws:
        raw_sl     = str(meta.get('plotline', '') or meta.get('storyline', '')).strip()
        storyline  = _lane_lookup.get(raw_sl.lower(), raw_sl)
        scenes_raw = meta.get('scenes', '')
        stories.append({
            'selector':     f'{notebook}:storylines/{_project + "/" if _project else ""}{f.name}',
            'filename':     f.name,
            'stem':         stem,
            'title':        str(meta.get('title', stem)).strip(),
            'plotline':     storyline,
            'seq':          _cine_int(meta.get('seq'), 999),
            'story_seq':    _cine_int(meta.get('story_seq')),   # None when unset
            'scenes':       _resolve_scene_refs(scenes_raw),
            'scenes_raw':   str(scenes_raw),
            'color':        str(meta.get('color', '')),
            'body_preview': body.strip()[:280] if body else '',
            'meta':         {k: v for k, v in meta.items() if k != 'type'},
        })

    milestones = []
    for f, meta, stem, body in _milestone_raws:
        milestones.append({
            'selector':      f'{notebook}:storylines/{_project + "/" if _project else ""}{f.name}',
            'filename':      f.name,
            'stem':          stem,
            'title':         str(meta.get('title', stem)).strip(),
            'milestone_seq': _cine_int(meta.get('milestone_seq')),
            'story_seq':     _cine_int(meta.get('story_seq')),
            'body_preview':  body.strip()[:280] if body else '',
            'meta':          {k: v for k, v in meta.items() if k != 'type'},
        })
    milestones.sort(key=lambda m: (m['milestone_seq'] is None, m['milestone_seq'] or 0))

    lanes.sort(key=lambda l: (0 if l['is_storyline'] else 1, l['seq']))
    stories.sort(key=lambda s: (s['plotline'], s['seq']))

    # Scene coverage: which scene selectors are claimed by at least one story
    claimed = {ref['selector'] for st in stories for ref in st['scenes'] if ref['selector']}
    orphan_scenes = [sc for sc in scenes if sc['selector'] not in claimed]

    return jsonify({
        'shots':         shots,
        'scenes':        scenes,
        'characters':    characters,
        'cast':          cast,
        'locations':     locations,
        'resources':     resources,
        'config':        config,
        'lanes':         lanes,
        'stories':       stories,
        'milestones':    milestones,
        'orphan_scenes': orphan_scenes,
        'script':        script_cover,
    })


def _patch_fm_fields(raw_text, **fields):
    """Update specific frontmatter fields in-place, preserving all other content.

    Processes line-by-line to avoid regex \s* consuming newlines into the key
    prefix, which caused blank-line corruption when writing empty values.
    Also drops orphaned bare-integer continuation lines (e.g. 'day:\\n1').

    A note with no frontmatter block at all (e.g. a plain `nb todo add`
    note -- just `# [ ] Title`, no `---`) gets one created, rather than
    silently no-op'ing. Confirmed real 2026-07-10: every #agent todo is
    exactly this shape, so refusing to add fields here meant tokens:/
    status:/claude_ask: never landed on the single most common target for
    them -- "doesn't have FM yet" is the reason to add it, not a reason
    to refuse.
    """
    if not raw_text.startswith('---'):
        new_fm = '\n'.join(f'{k}: {v}' if v != '' else f'{k}:' for k, v in fields.items())
        return f"---\n{new_fm}\n---\n{raw_text}"
    end = raw_text.find('\n---', 3)
    if end == -1:
        return raw_text
    fm_text = raw_text[3:end]
    body    = raw_text[end + 4:]

    lines   = fm_text.split('\n')
    updated = set()
    result  = []
    skip_next = False
    key_pat = {k: re.compile(r'^' + re.escape(k) + r':[ \t]*') for k in fields}

    for i, line in enumerate(lines):
        if skip_next:
            skip_next = False
            continue
        matched = next((k for k, p in key_pat.items() if p.match(line)), None)
        if matched is not None:
            v = fields[matched]
            result.append(f'{matched}: {v}' if v != '' else f'{matched}:')
            updated.add(matched)
            # Drop an orphaned bare-integer on the very next line
            if i + 1 < len(lines) and re.match(r'^[ \t]*\d+[ \t]*$', lines[i + 1]):
                skip_next = True
        else:
            result.append(line)

    for key, value in fields.items():
        if key not in updated:
            result.append(f'{key}: {value}' if value != '' else f'{key}:')

    return f"---{chr(10).join(result)}\n---{body}"


@app.route('/api/cine/resequence', methods=['POST'])
def api_cine_resequence():
    """Batch-update day: and seq: frontmatter fields across a set of shots.

    Body: {
        "notebook": "Takeout",
        "moves": [{"selector": "Takeout:shots/1a.md", "day": 1, "seq": 1}, ...]
    }
    Returns: {"updated": [...selectors], "errors": [...{selector, error}]}
    """
    data  = request.get_json(silent=True) or {}
    moves = data.get('moves', [])
    if not moves:
        return jsonify({'error': 'moves required'}), 400

    notebook = data.get('notebook', '')
    updated  = []
    errors   = []

    for move in moves:
        selector = move.get('selector', '')
        try:
            day_raw = move.get('day')
            day = int(day_raw) if day_raw is not None else None
            seq = int(move['seq'])
        except (KeyError, TypeError, ValueError):
            errors.append({'selector': selector, 'error': 'day and seq must be integers'})
            continue

        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            errors.append({'selector': selector, 'error': 'not found'})
            continue

        if not notebook:
            try:
                notebook = fpath.relative_to(NB_DIR).parts[0]
            except ValueError:
                pass

        try:
            raw     = fpath.read_text(errors='replace')
            patched = _patch_fm_fields(raw, day=day if day is not None else '""', seq=seq)
            fpath.write_text(patched)
            updated.append(selector)
        except Exception as e:
            errors.append({'selector': selector, 'error': str(e)})

    if updated and notebook:
        nb_path = NB_DIR / notebook
        if nb_path.is_dir() and (nb_path / '.git').exists():
            try:
                subprocess.run(['git', 'add', '-A'], capture_output=True,
                               cwd=str(nb_path), timeout=10)
                subprocess.run(
                    ['git', 'commit', '-m',
                     f'[nb-web] Resequence {len(updated)} shot(s)'],
                    capture_output=True, cwd=str(nb_path), timeout=10)
            except Exception:
                pass  # git failure is non-fatal; files are already written

    return jsonify({'updated': updated, 'errors': errors})


@app.route('/api/cine/story/resequence', methods=['POST'])
def api_cine_story_resequence():
    """Batch-update storyline: and seq: frontmatter fields on story cards.

    Body: {
        "notebook": "Takeout",
        "moves": [{"selector": "Takeout:storylines/they-lose-the-car.md",
                   "storyline": "main-plot", "seq": 3}, ...]
    }
    Returns: {"updated": [...selectors], "errors": [...{selector, error}]}
    """
    data  = request.get_json(silent=True) or {}
    moves = data.get('moves', [])
    if not moves:
        return jsonify({'error': 'moves required'}), 400

    notebook = data.get('notebook', '')
    updated  = []
    errors   = []

    for move in moves:
        selector = move.get('selector', '')
        try:
            storyline = str(move.get('plotline') or move.get('storyline', ''))
            seq       = int(move.get('seq', 0))
        except (TypeError, ValueError):
            errors.append({'selector': selector, 'error': 'invalid seq'})
            continue

        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            errors.append({'selector': selector, 'error': 'not found'})
            continue

        if not notebook:
            try:
                notebook = fpath.relative_to(NB_DIR).parts[0]
            except ValueError:
                pass

        # story_seq / milestone_seq: absent = don't touch; null = clear; integer = set
        patch = {}
        if storyline:
            patch['plotline'] = storyline
        if seq:
            patch['seq'] = seq
        if 'story_seq' in move:
            ss = move['story_seq']
            patch['story_seq'] = '' if ss is None else int(ss)
        if 'milestone_seq' in move:
            ms = move['milestone_seq']
            patch['milestone_seq'] = '' if ms is None else int(ms)

        try:
            raw     = fpath.read_text(errors='replace')
            patched = _patch_fm_fields(raw, **patch)
            fpath.write_text(patched)
            updated.append(selector)
        except Exception as e:
            errors.append({'selector': selector, 'error': str(e)})

    if updated and notebook:
        nb_path = NB_DIR / notebook
        if nb_path.is_dir() and (nb_path / '.git').exists():
            try:
                subprocess.run(['git', 'add', '-A'], capture_output=True,
                               cwd=str(nb_path), timeout=10)
                subprocess.run(
                    ['git', 'commit', '-m',
                     f'[nb-web] Resequence {len(updated)} story card(s)'],
                    capture_output=True, cwd=str(nb_path), timeout=10)
            except Exception:
                pass

    return jsonify({'updated': updated, 'errors': errors})


@app.route('/api/cine/storyline/order', methods=['POST'])
def api_cine_storyline_order():
    """Save a named storyline order to the storyline note's frontmatter.

    Body: {notebook, selector, name, order}
      selector — the storyline note (type:storyline)
      name     — order name (alphanumeric/underscore/hyphen)
      order    — comma-separated filename stems; empty string to delete
    """
    data     = request.get_json(silent=True) or {}
    selector = data.get('selector', '').strip()
    name     = data.get('name', '').strip()
    order    = str(data.get('order', ''))

    if not selector or not name:
        return jsonify({'error': 'selector and name required'}), 400
    if not re.match(r'^[a-z0-9_-]+$', name, re.I):
        return jsonify({'error': 'name must be alphanumeric, underscore, or hyphen'}), 400

    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return jsonify({'error': 'storyline note not found'}), 404

    notebook = data.get('notebook', '')
    if not notebook:
        try:
            notebook = str(fpath.relative_to(NB_DIR).parts[0])
        except ValueError:
            pass

    raw     = fpath.read_text(errors='replace')
    key     = f'order_{name}'
    if order:
        patched = _patch_fm_fields(raw, **{key: order})
    else:
        # Delete: strip the key line from frontmatter
        patched = _patch_fm_fields(raw, **{key: ''})

    fpath.write_text(patched)

    nb_path = NB_DIR / notebook
    if nb_path.is_dir() and (nb_path / '.git').exists():
        try:
            subprocess.run(['git', 'add', '-A'], capture_output=True,
                           cwd=str(nb_path), timeout=10)
            subprocess.run(
                ['git', 'commit', '-m', f'[nb-web] Save storyline order "{name}"'],
                capture_output=True, cwd=str(nb_path), timeout=10)
        except Exception:
            pass

    return jsonify({'ok': True, 'name': name, 'order': order})


@app.route('/api/cine/story/create', methods=['POST'])
def api_cine_story_create():
    """Create a new story card in storylines/.

    Body: {
        "notebook":  "Takeout",
        "title":     "They lose the car",
        "storyline": "main-plot",   # lane stem (already resolved)
        "seq":       4              # optional; auto-assigned if absent
    }
    Returns: {"selector": "Takeout:storylines/they-lose-the-car.md", "ok": true}
    """
    data      = request.get_json(silent=True) or {}
    notebook  = data.get('notebook', '').strip()
    title     = data.get('title', '').strip()
    storyline = (data.get('plotline', '') or data.get('storyline', '')).strip()
    _project  = data.get('project', '').strip()

    if not notebook or not title:
        return jsonify({'error': 'notebook and title required'}), 400

    nb_path        = NB_DIR / notebook
    storylines_dir = nb_path / 'storylines'
    if _project:
        storylines_dir = storylines_dir / _project
    if not nb_path.is_dir():
        return jsonify({'error': 'notebook not found'}), 404

    storylines_dir.mkdir(parents=True, exist_ok=True)

    # Auto-assign seq: max existing seq in this lane + 1
    seq = data.get('seq')
    if seq is None:
        max_seq = 0
        if storylines_dir.is_dir():
            for f in storylines_dir.glob('*.md'):
                try:
                    m, _ = parse_frontmatter(f.read_text(errors='replace'))
                    if str(m.get('type', '')).strip().lower() == 'story' \
                            and (str(m.get('plotline', '') or m.get('storyline', '')).strip()) == storyline:
                        max_seq = max(max_seq, int(m.get('seq') or 0))
                except Exception:
                    pass
        seq = max_seq + 1

    # Build filename from title — slugify
    slug = re.sub(r'[^a-z0-9]+', '_', title.lower()).strip('_')[:48]
    fpath = storylines_dir / f'{slug}.md'
    # Avoid collision
    counter = 1
    while fpath.exists():
        fpath = storylines_dir / f'{slug}_{counter}.md'
        counter += 1

    # Load template if it exists, otherwise use minimal scaffold
    tmpl_path = nb_path / '.templates' / 'story.md'
    global_tmpl = NB_DIR / '.templates' / 'story.md'
    if tmpl_path.exists():
        scaffold = tmpl_path.read_text(errors='replace')
        scaffold = _resolve_template_vars(scaffold, title=title)
        # Inject storyline + seq into the frontmatter
        scaffold = _patch_fm_fields(scaffold, plotline=storyline, seq=seq)
    elif global_tmpl.exists():
        scaffold = global_tmpl.read_text(errors='replace')
        scaffold = _resolve_template_vars(scaffold, title=title)
        scaffold = _patch_fm_fields(scaffold, plotline=storyline, seq=seq)
    else:
        # Minimal hardcoded scaffold — works before the template exists
        scaffold = (
            f'---\ntype: story\ntitle: {title}\nplotline: {storyline}\n'
            f'seq: {seq}\nscenes:\ncharacters:\ndesc:\n---\n'
        )

    fpath.write_text(scaffold)

    # Update nb index and git commit
    selector = f'{notebook}:storylines/{_project + "/" if _project else ""}{fpath.name}'
    idx_path = storylines_dir / '.index'
    if idx_path.exists():
        existing = idx_path.read_text().splitlines()
        if fpath.name not in existing:
            idx_path.write_text('\n'.join(existing + [fpath.name]) + '\n')
    else:
        idx_path.write_text(fpath.name + '\n')

    if (nb_path / '.git').exists():
        try:
            subprocess.run(['git', 'add', '-A'], capture_output=True,
                           cwd=str(nb_path), timeout=10)
            subprocess.run(
                ['git', 'commit', '-m', f'[nb-web] Add story: {title}'],
                capture_output=True, cwd=str(nb_path), timeout=10)
        except Exception:
            pass

    return jsonify({'ok': True, 'selector': selector, 'filename': fpath.name})


@app.route('/api/cine/milestone/create', methods=['POST'])
def api_cine_milestone_create():
    """Create a new milestone note in storylines/<project>/.

    Body: {"notebook": "Takeout", "title": "Picture Lock", "project": "makemovies",
           "milestone_seq": 1}
    Returns: {"selector": "...", "ok": true}
    """
    data         = request.get_json(silent=True) or {}
    notebook     = data.get('notebook', '').strip()
    title        = data.get('title', '').strip()
    _project     = data.get('project', '').strip()
    milestone_seq = data.get('milestone_seq')

    if not notebook or not title:
        return jsonify({'error': 'notebook and title required'}), 400

    nb_path        = NB_DIR / notebook
    storylines_dir = nb_path / 'storylines'
    if _project:
        storylines_dir = storylines_dir / _project
    if not nb_path.is_dir():
        return jsonify({'error': 'notebook not found'}), 404

    storylines_dir.mkdir(parents=True, exist_ok=True)

    if milestone_seq is None:
        max_seq = 0
        for f in storylines_dir.glob('*.md'):
            try:
                m, _ = parse_frontmatter(f.read_text(errors='replace'))
                if str(m.get('type', '')).strip().lower() == 'milestone':
                    max_seq = max(max_seq, int(m.get('milestone_seq') or 0))
            except Exception:
                pass
        milestone_seq = max_seq + 1

    slug  = re.sub(r'[^a-z0-9]+', '_', title.lower()).strip('_')[:48]
    fpath = storylines_dir / f'{slug}.md'
    counter = 1
    while fpath.exists():
        fpath = storylines_dir / f'{slug}_{counter}.md'
        counter += 1

    scaffold = (
        f'---\ntype: milestone\ntitle: {title}\n'
        f'milestone_seq: {milestone_seq}\n---\n'
    )
    fpath.write_text(scaffold)

    rel_stem = f'storylines/{_project + "/" if _project else ""}{fpath.name}'
    selector = f'{notebook}:{rel_stem}'

    idx_path = storylines_dir / '.index'
    if idx_path.exists():
        existing = idx_path.read_text().splitlines()
        if fpath.name not in existing:
            idx_path.write_text('\n'.join(existing + [fpath.name]) + '\n')
    else:
        idx_path.write_text(fpath.name + '\n')

    if (nb_path / '.git').exists():
        try:
            subprocess.run(['git', 'add', '-A'], capture_output=True,
                           cwd=str(nb_path), timeout=10)
            subprocess.run(
                ['git', 'commit', '-m', f'[nb-web] Add milestone: {title}'],
                capture_output=True, cwd=str(nb_path), timeout=10)
        except Exception:
            pass

    return jsonify({'ok': True, 'selector': selector, 'filename': fpath.name})


@app.route('/api/cine/lock', methods=['POST'])
def api_cine_lock():
    """Set or remove the lock: field in a note's frontmatter.

    Body: {"selector": "Takeout:shots/1a.md", "locked": true|false}
    Returns: {"ok": true}
    """
    data     = request.get_json(silent=True) or {}
    selector = data.get('selector', '')
    locked   = bool(data.get('locked', False))
    if not selector:
        return jsonify({'error': 'selector required'}), 400

    try:
        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            return jsonify({'error': 'not found'}), 404
        # a note's lock: is set and lifted by an admin with access to the note (2026-10-07; was
        # anyone), and not at all inside a locked folder
        user = session.get('user', {})
        nb_name = _notebook_for_path(fpath)
        try:
            note_meta, _ = parse_frontmatter(fpath.read_text(errors='replace'))
        except Exception:
            note_meta = {}
        if not _may_lock(user, nb_name, fpath, note_meta):    # lock_level:, default admin
            return jsonify({'error': 'forbidden'}), 403
        blocked = _locked(fpath, note=False)
        if blocked:
            return blocked
        raw = fpath.read_text(errors='replace')
        if locked:
            patched = _patch_fm_fields(raw, lock='yes')
        else:
            patched = _patch_fm_fields(raw, lock='')
        fpath.write_text(patched)
        try:
            notebook = fpath.relative_to(NB_DIR).parts[0]
            nb_path  = NB_DIR / notebook
            if (nb_path / '.git').exists():
                subprocess.run(['git', 'add', str(fpath)], capture_output=True,
                               cwd=str(nb_path), timeout=10)
                action = 'Lock' if locked else 'Unlock'
                subprocess.run(['git', 'commit', '-m',
                                f'[nb-web] {action}: {fpath.name}'],
                               capture_output=True, cwd=str(nb_path), timeout=10)
        except Exception:
            pass  # git failure is non-fatal
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    return jsonify({'ok': True})


_AW_BIN = Path(__file__).parent / 'node_modules' / '.bin' / 'afterwriting'

_SHOT_CUE_RE = re.compile(r'\s*\[\[[^\]]+\]\]')

def _strip_shot_cues(text):
    """Remove shot-cue markers ([[filename-stem]]) from formal/print output.

    App-internal shot-boundary bookkeeping -- afterwriting has no idea what
    [[...]] means, so left in place it renders as literal bracket text in the
    real PDF. Collapses any space left dangling before it, e.g.
    "stops [[cue]]." -> "stops.". Mirrored client-side in nbweb-cine.js's
    _stripShotCues for the on-screen formal Screenplay render, so both agree
    on the same underlying prose.
    """
    return _SHOT_CUE_RE.sub('', text)


def _build_fountain(notebook):
    """Return (fountain_text, title_slug) for all script/ scenes in alias order.

    Reads cover note (type: script) for title-page FM. Skips non-numeric aliases.
    Raises ValueError with a message on structural errors.
    """
    nb_path    = NB_DIR / notebook
    script_dir = nb_path / 'script'
    if not nb_path.is_dir():
        raise ValueError('notebook not found')
    if not script_dir.is_dir():
        raise ValueError('no script/ folder')

    cover_meta = {}
    for f in script_dir.glob('*.md'):
        if f.name.startswith('.'):
            continue
        try:
            meta, _ = parse_frontmatter(f.read_text(errors='replace'))
            if str(meta.get('type', '')) == 'script':
                cover_meta = meta
                break
        except Exception:
            pass

    parts = []
    if cover_meta:
        for key, val in [('Title',      cover_meta.get('title')),
                         ('Credit',     cover_meta.get('credit', 'Written by') if cover_meta.get('author') else None),
                         ('Author',     cover_meta.get('author')),
                         ('Source',     cover_meta.get('source')),
                         ('Draft Date', cover_meta.get('draft')),
                         ('Copyright',  f"© {cover_meta['copyright']}" if cover_meta.get('copyright') else None),
                         ('Contact',    cover_meta.get('contact'))]:
            if val:
                parts.append(f'{key}: {val}')
    if parts:
        parts.append('')
        parts.append('')

    scenes = []
    for f in script_dir.glob('*.md'):
        if f.name.startswith('.'):
            continue
        try:
            meta, body = parse_frontmatter(f.read_text(errors='replace'))
            alias = str(meta.get('alias', ''))
            if not alias.isdigit():
                continue
            scenes.append((int(alias), meta, body.strip()))
        except Exception:
            pass
    scenes.sort(key=lambda x: x[0])

    for _, meta, body in scenes:
        ie  = 'INT.' if str(meta.get('int_ext',   '')).upper().startswith('I') else 'EXT.'
        dn  = 'DAY'  if str(meta.get('day_night', '')).upper().startswith('D') else 'NIGHT'
        loc = str(meta.get('loc', '')).upper()
        parts.append(f'{ie} {loc} - {dn}')
        parts.append('')
        parts.append(_strip_shot_cues(body))
        parts.append('')
        parts.append('')

    title = str(cover_meta.get('title', notebook))
    slug  = re.sub(r'[^\w\s-]', '', title).strip()
    slug  = re.sub(r'\s+', '-', slug).lower() or 'script'
    return '\n'.join(parts), slug, cover_meta


@app.route('/api/cine/export-fountain')
def api_cine_export_fountain():
    """Download all script/ scenes as a .fountain file."""
    notebook = request.args.get('notebook', '').strip()
    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    try:
        content, slug, _ = _build_fountain(notebook)
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    return Response(
        content,
        mimetype='text/plain; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{slug}.fountain"'}
    )


@app.route('/api/cine/export-pdf')
def api_cine_export_pdf():
    """Generate a WGA-format PDF via afterwriting and return it as a download."""
    notebook = request.args.get('notebook', '').strip()
    if not notebook:
        return jsonify({'error': 'notebook required'}), 400
    if not _AW_BIN.exists():
        return jsonify({'error': 'afterwriting not installed (run: npm install afterwriting)'}), 503
    try:
        content, slug, _ = _build_fountain(notebook)
    except ValueError as e:
        return jsonify({'error': str(e)}), 404

    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f'{slug}.fountain'
        out = Path(tmp) / f'{slug}.pdf'
        src.write_text(content, encoding='utf-8')
        # paper: is a whole-production setting (same tier as strip_colors), not a
        # per-cover-note one -- lives in the notebook's own cine: config block so
        # every scene/shot view can read it too via the same /api/cine/data.config
        # they already fetch, not just the export path. See nbweb-cine.js's own
        # page-width logic for the client-side half of this.
        cine_cfg = _notebook_config(notebook).get('cine') or {}
        paper    = str(cine_cfg.get('paper', 'usletter')).lower().replace(' ', '')
        profile  = 'usletter' if paper in ('usletter', 'letter', 'us') else 'a4'
        result = subprocess.run(
            [str(_AW_BIN), '--source', str(src), '--pdf', str(out), '--overwrite',
             '--setting', f'print_profile={profile}'],
            capture_output=True, timeout=60
        )
        if not out.exists():
            err = result.stderr.decode(errors='replace') or result.stdout.decode(errors='replace')
            return jsonify({'error': f'afterwriting failed: {err[:200]}'}), 500
        pdf_bytes = out.read_bytes()

    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'attachment; filename="{slug}.pdf"'}
    )


# ---------------------------------------------------------------------------
# Dev: restart server
# ---------------------------------------------------------------------------

@app.route('/restart')
def restart_page():
    """Emergency restart page — reachable from address bar when UI is broken."""
    return Response('''<!doctype html>
<html><head><meta charset="utf-8"><title>nb-web restart</title>
<style>body{font-family:monospace;padding:2em;background:#1a1a1a;color:#ccc}
button{padding:.5em 1.5em;background:#c66;color:#fff;border:none;border-radius:4px;
cursor:pointer;font-size:1em}button:hover{background:#e55}</style></head>
<body><h2>nb-web</h2>
<p>Click to restart the server and reload.</p>
<button onclick="fetch('/api/restart',{method:'POST'}).then(()=>{
  setTimeout(()=>location.href='/',1500)})">Restart Server</button>
<p id="s"></p>
<script>document.querySelector('button').addEventListener('click',function(){
  document.getElementById('s').textContent='Restarting…';this.disabled=true})</script>
</body></html>''', mimetype='text/html')


@app.route('/api/restart', methods=['POST'])
def api_restart():
    # Under gunicorn, os.execv-ing *this worker* would re-exec the Python
    # interpreter with gunicorn's own argv (not app.py's) -- nonsensical,
    # and a real incident: it crashed the worker (exit 127) every time,
    # 2026-07-19. Detected via SERVER_SOFTWARE (WSGI environ, set by
    # gunicorn) while still inside request context -- request is a
    # context-local proxy, unusable from the background thread below, so
    # capture the bool now rather than reading it in _do_restart.
    is_gunicorn = 'gunicorn' in request.environ.get('SERVER_SOFTWARE', '').lower()

    def _kill_zombies():
        my_pid = os.getpid()
        try:
            result = subprocess.run(['pgrep', '-f', 'app.py'],
                                    capture_output=True, text=True)
            for pid_str in result.stdout.strip().split():
                try:
                    pid = int(pid_str)
                    if pid != my_pid:
                        os.kill(pid, signal.SIGTERM)
                except (ValueError, ProcessLookupError):
                    pass
        except Exception:
            pass

    def _do_restart():
        time.sleep(0.3)
        if is_gunicorn:
            # SIGHUP to the arbiter (our parent process) is gunicorn's own
            # graceful reload: re-imports app.py, replaces workers one at a
            # time, never drops the listening socket.
            os.kill(os.getppid(), signal.SIGHUP)
            return
        _kill_zombies()
        time.sleep(0.5)  # let zombies die before we take the port
        for fd in range(3, 256):
            try: os.close(fd)
            except OSError: pass
        os.execv(sys.executable, [sys.executable] + sys.argv)
    threading.Thread(target=_do_restart, daemon=True).start()
    return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# Themes
# ---------------------------------------------------------------------------

THEMES_DIR = NB_DIR / '.themes'

@app.route('/api/themes')
def api_themes():
    themes = []
    if THEMES_DIR.exists():
        for f in sorted(THEMES_DIR.glob('*.md')):
            try:
                meta, _ = parse_frontmatter(f.read_text())
                themes.append({
                    'name':  meta.get('name', f.stem),
                    'slug':  f.stem,
                    'dark':  meta.get('dark', {}),
                    'light': meta.get('light', {}),
                })
            except Exception:
                pass
    return jsonify(themes)

@app.route('/api/theme/<slug>')
def api_theme(slug):
    if '/' in slug or slug.startswith('.'):
        return jsonify({'error': 'invalid'}), 400
    path = THEMES_DIR / f'{slug}.md'
    if not path.exists():
        return jsonify({'error': 'not found'}), 404
    try:
        meta, _ = parse_frontmatter(path.read_text())
        return jsonify({
            'name':  meta.get('name', slug),
            'slug':  slug,
            'dark':  meta.get('dark',  {}),
            'light': meta.get('light', {}),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/theme-set-key', methods=['POST'])
def api_theme_set_key():
    """Write a single FM key into a notebook or folder dotfile."""
    data     = request.json or {}
    notebook = data.get('notebook', '')
    folder   = data.get('folder', '')
    key      = data.get('key', '')
    value    = data.get('value', '')
    if not notebook or not key:
        return jsonify({'error': 'notebook and key required'}), 400
    nb_path = NB_DIR / notebook
    if not nb_path.is_dir():
        return jsonify({'error': 'notebook not found'}), 404
    if folder:
        cfg_path = nb_path / folder / f'.{folder.split("/")[-1]}.md'
    else:
        cfg_path = nb_path / '.notebook'
    try:
        text = cfg_path.read_text() if cfg_path.exists() else '---\ntype: dotfile\n---\n'
        meta, body = parse_frontmatter(text)
        meta[key] = value
        import yaml
        new_fm   = yaml.dump(meta, default_flow_style=False, allow_unicode=True).strip()
        new_text = f'---\n{new_fm}\n---\n{body}'
        cfg_path.write_text(new_text)
        return jsonify({'ok': True, 'path': str(cfg_path)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/theme-save', methods=['POST'])
def api_theme_save():
    data = request.json or {}
    name = (data.get('name') or '').strip() or 'Untitled'
    slug = (data.get('slug') or '').strip().lower()
    if not slug:
        slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'theme'
    slug = re.sub(r'[^a-z0-9-]', '', slug)
    if not slug or slug.startswith('.') or '/' in slug:
        return jsonify({'error': 'invalid slug'}), 400
    desc  = (data.get('desc') or '').strip()
    dark  = data.get('dark',  {})
    light = data.get('light', {})
    import yaml
    meta    = {'type': 'theme', 'name': name, 'dark': dark, 'light': light}
    body    = f'\n{desc}' if desc else ''
    content = f"---\n{yaml.dump(meta, default_flow_style=False, allow_unicode=True).strip()}\n---\n{body}"
    THEMES_DIR.mkdir(exist_ok=True)
    (THEMES_DIR / f'{slug}.md').write_text(content)
    return jsonify({'ok': True, 'slug': slug})


@app.route('/api/theme-delete/<slug>', methods=['DELETE'])
def api_theme_delete(slug):
    if '/' in slug or slug.startswith('.') or slug == 'default':
        return jsonify({'error': 'cannot delete'}), 400
    path = THEMES_DIR / f'{slug}.md'
    if not path.exists():
        return jsonify({'error': 'not found'}), 404
    path.unlink()
    return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# Static / SPA
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return send_from_directory('.', 'index.html')


@app.route('/sw.js')
def serve_sw():
    """Serve sw.js with the current commit as the cache key, so every build invalidates the
    (cache-first) SW cache without manual bumps. The container has no .git: its image carries
    the commit as NB_WEB_COMMIT (Containerfile). Without either, every image served
    'nb-web-dev' and a rebuild never reached the browser (2026-11-01)."""
    rev = os.environ.get('NB_WEB_COMMIT', '').strip()
    if not re.fullmatch(r'[0-9a-f]{7,40}', rev):
        try:
            rev = subprocess.check_output(
                ['git', 'rev-parse', '--short', 'HEAD'],
                cwd=str(Path(__file__).parent), text=True
            ).strip()
        except Exception:
            rev = 'dev'
    content = (Path(__file__).parent / 'sw.js').read_text()
    content = re.sub(r"const CACHE = 'nb-web-[^']*'",
                     f"const CACHE = 'nb-web-{rev}'", content)
    return Response(content, mimetype='application/javascript',
                    headers={'Cache-Control': 'no-store'})


@app.errorhandler(404)
def not_found(_):
    return send_from_directory('.', 'index.html')


# ---------------------------------------------------------------------------
# Startup: assert correct git tracking for all notebooks
# ---------------------------------------------------------------------------

_PREPUSH_HOOK = """\
#!/bin/bash
# nb-web: block pushes to any branch other than this notebook's own branch.
# Prevents cross-notebook contamination from 'nb sync' or accidental git push.
NOTEBOOK=$(basename "$(git rev-parse --show-toplevel)")
while read local_ref local_sha remote_ref remote_sha; do
    [ "$remote_ref" = "refs/heads/$NOTEBOOK" ] && continue
    echo "[nb-web] BLOCKED: push to $remote_ref" >&2
    echo "[nb-web]   This notebook only pushes to refs/heads/$NOTEBOOK" >&2
    echo "[nb-web]   Use the nb-web sync dialog to push correctly." >&2
    exit 1
done
exit 0
"""

def _install_prepush_hooks():
    """Write a pre-push hook into every notebook git repo that has a remote.

    The hook blocks pushes to any branch other than the notebook's own branch,
    preventing 'nb sync' or stray git commands from causing cross-contamination.
    Idempotent — only writes if the file is missing or outdated.
    """
    installed, skipped = [], []
    try:
        notebooks = sorted(
            d for d in NB_DIR.iterdir()
            if d.is_dir() and not d.name.startswith('.')
            and not d.name.startswith('-') and (d / '.git').exists()
        )
    except Exception as e:
        print(f'[nb-web] pre-push hook install failed: {e}', flush=True)
        return

    for nb_path in notebooks:
        hook_path = nb_path / '.git' / 'hooks' / 'pre-push'
        try:
            if hook_path.exists() and hook_path.read_text() == _PREPUSH_HOOK:
                skipped.append(nb_path.name)
                continue
            hook_path.write_text(_PREPUSH_HOOK)
            hook_path.chmod(0o755)
            installed.append(nb_path.name)
        except Exception as e:
            print(f'[nb-web] pre-push hook failed for {nb_path.name}: {e}', flush=True)

    if installed:
        print(f'[nb-web] pre-push hook installed: {", ".join(installed)}', flush=True)
    print(f'[nb-web] pre-push hook OK ({len(skipped)} already set, {len(installed)} updated)', flush=True)


def _assert_notebook_tracking():
    """Ensure every nb notebook with a remote tracks origin/<name>, not origin/master.

    Safe and idempotent — read-only unless a config value is wrong.
    """
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/bin/true'}
    fixed, checked = [], 0
    try:
        notebooks = sorted(
            d for d in NB_DIR.iterdir()
            if d.is_dir() and not d.name.startswith('.')
            and not d.name.startswith('-') and (d / '.git').exists()
        )
    except Exception as e:
        print(f'[nb-web] tracking check failed: {e}', flush=True)
        return

    for nb_path in notebooks:
        name = nb_path.name
        remote_r = subprocess.run(['git', 'remote'], capture_output=True, text=True,
                                  cwd=str(nb_path), timeout=5, env=env)
        if not remote_r.stdout.strip():
            continue  # no remote — nothing to assert
        checked += 1

        want_merge  = f'refs/heads/{name}'
        have_merge  = subprocess.run(
            ['git', 'config', 'branch.master.merge'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env
        ).stdout.strip()
        have_remote = subprocess.run(
            ['git', 'config', 'branch.master.remote'],
            capture_output=True, text=True, cwd=str(nb_path), timeout=5, env=env
        ).stdout.strip()

        if have_merge != want_merge:
            subprocess.run(['git', 'config', 'branch.master.merge', want_merge],
                           cwd=str(nb_path), timeout=5, env=env)
            fixed.append(f'{name}: merge {have_merge!r}→{want_merge!r}')
        if have_remote and have_remote != 'origin':
            subprocess.run(['git', 'config', 'branch.master.remote', 'origin'],
                           cwd=str(nb_path), timeout=5, env=env)
            fixed.append(f'{name}: remote {have_remote!r}→origin')

    if fixed:
        print(f'[nb-web] tracking corrected: {"; ".join(fixed)}', flush=True)
    else:
        print(f'[nb-web] tracking OK ({checked} notebooks checked)', flush=True)


def _assert_nb_auto_sync_off():
    """Force NB_AUTO_SYNC=0 on every startup.

    nb's auto-sync pulls from origin on every add/edit/delete. With per-notebook
    branches this causes silent cross-contamination. nb-web's sync dialog is the
    only intended sync mechanism.

    Persisting via `nb set auto_sync 0` writes ~/.nbrc, which is not writable
    under this image's --read-only root filesystem -- confirmed live
    2026-07-20 the write silently failed there for months (masked by this
    function's own success-check, which only looked for "set to 0" in output
    and printed the same reassuring message on failure as on success) while
    nb's auto_sync quietly ran at its own built-in default on every `nb`
    invocation inside the container. The real fix is the Containerfile's own
    `ENV NB_AUTO_SYNC=0` (wins over .nbrc's file default per nb's own
    `${NB_AUTO_SYNC:-0}` convention, no write required) -- this function now
    just verifies that actually took effect, rather than trying to re-persist
    it, and fails loudly instead of masking the gap a second way.
    """
    try:
        with _nb_lock():
            r = subprocess.run([NB_BIN, 'settings', 'get', 'auto_sync'],
                               capture_output=True, text=True, timeout=5)
        value = r.stdout.strip()
        if value == '0':
            print('[nb-web] NB_AUTO_SYNC: OK (0)', flush=True)
        else:
            print(f'[nb-web] NB_AUTO_SYNC IS NOT 0 (got {value!r}) -- cross-notebook '
                  f'contamination risk is live. Check ENV NB_AUTO_SYNC=0 in the '
                  f'Containerfile and that it actually reached this process.', flush=True)
    except Exception as e:
        print(f'[nb-web] NB_AUTO_SYNC check failed: {e}', flush=True)


# ---------------------------------------------------------------------------
# API: nbweb-claude Rung 1 — headless claude CLI shell-out
# ---------------------------------------------------------------------------
# tech-gated deliberately, not the full per-level access this will eventually
# need: shells out to the HOST MACHINE's own authenticated `claude` CLI, so
# every click uses the same one Anthropic account regardless of who's asking.
# That's fine today (single real user, djp, on his own laptop) but doesn't
# generalize past one self-hosted operator -- a real per-user auth story
# (MCP wrapper + per-session credentials, or a vendor-key SaaS mode) is a
# known, deferred gap, not an oversight. See claude:nbweb-claude v2 design
# doc's "Deferred/future" section and the security-architecture thread.
#
# The MCP wrapper piece IS built (nbweb-claude's mcp_server.py, sibling repo):
# a scoped token minted below rides in an env var into that subprocess, so
# its own calls back to /api/* run as the asking user, not the host operator.
# That closes the "zero tool access" gap in the shell-out, but not the
# whose-Anthropic-account-pays gap above -- still one CLI, one host.

_NBWEB_CLAUDE_MCP_SERVER = WEB_DIR / 'external' / 'nbweb-claude' / 'mcp_server.py'


def _build_context_prompt(selector, context):
    """One-line 'what is the user currently looking at' blurb for
    --append-system-prompt. Purely informational -- never touches an access
    decision, so client-supplied values need no validation here; MCP tool
    calls still independently re-check _can_access on every real data pull.
    """
    parts = []
    if selector:
        parts.append(f"note {selector}")
    notebook = (context.get('notebook') or '').strip()
    if notebook:
        parts.append(f"notebook '{notebook}'")
    folder = (context.get('folder') or '').strip()
    if folder:
        parts.append(f"folder '{folder}'")
    active_cmd = (context.get('activeCmd') or '').strip()
    if active_cmd:
        parts.append(f"view '{active_cmd}'")
    sort_mode = (context.get('sortMode') or '').strip()
    if sort_mode and sort_mode != 'default':
        parts.append(f"sort '{sort_mode}'")
    search_query = (context.get('searchQuery') or '').strip()
    if search_query:
        parts.append(f'search "{search_query}"')
    tags_query = (context.get('tagsQuery') or '').strip()
    if tags_query:
        parts.append(f'tags "{tags_query}"')
    note_type = (context.get('noteType') or '').strip()
    if note_type:
        parts.append(f"type '{note_type}'")
    note_help = (context.get('noteHelp') or '').strip()
    if note_help:
        parts.append(f"help topic '{note_help}' available via .lib/help-type-{note_help}.md")
    if not parts:
        return ''
    return 'Current nb-web view: ' + ', '.join(parts) + '.'


def _build_note_text_block(context):
    """The focused note's own body text, handed over directly rather than
    requiring a get_note round-trip for content the user is already looking
    at. Capped client-side (nbweb-claude.js) before it ever reaches here;
    this is just presentation, not the size limit itself.
    """
    text = (context.get('noteText') or '').strip()
    if not text:
        return ''
    return 'Full text of the note currently open (read this before deciding to look anything up):\n\n' + text


_AGENT_SESSIONS_PATH = NB_DIR / 'claude' / 'accounting' / 'agent_sessions.md'


_MODEL_CONTEXT_WINDOWS = {
    'sonnet': 1_000_000, 'opus': 1_000_000, 'fable': 1_000_000, 'haiku': 200_000,
}


def _extract_usage(payload, model=None):
    """Real, measured values only (duration_ms, usage, total_cost_usd from
    the claude -p JSON response) -- shared by the ledger write and the
    note's own claude_context: update so both agree on the same numbers,
    never a self-reported estimate either place.

    context_pct is the input side only (input + cache_creation +
    cache_read, not output) -- that's what the model actually had to hold
    to generate this turn's response, which is the "how close to the wall
    was this" question, not "how much did this turn cost total" (that's
    what `tokens` is for). Each turn's own usage already reflects the
    accumulated conversation history at that point in a --resume'd
    session, so this is a real, current snapshot, not something that
    needs to be summed across turns.
    """
    usage      = payload.get('usage') or {}
    input_side = (usage.get('input_tokens', 0) + usage.get('cache_creation_input_tokens', 0)
                  + usage.get('cache_read_input_tokens', 0))
    tokens      = input_side + usage.get('output_tokens', 0)
    cost        = payload.get('total_cost_usd', 0) or 0
    hours       = round(payload.get('duration_ms', 0) / 1000 / 3600, 4)
    window      = _MODEL_CONTEXT_WINDOWS.get(model, 1_000_000)
    context_pct = round(input_side / window * 100, 1) if window else 0
    return tokens, cost, hours, context_pct


def _log_agent_session(model, notebook, selector, session_id, tokens, cost, hours,
                        context_pct, account=''):
    """Append one timedot entry per /api/claude/ask call to
    claude:accounting/agent_sessions.md -- the single source of truth for
    token/cost accounting (a note's own FM only ever gets a cheap current
    snapshot, claude_context:, never a cumulative total -- querying this
    ledger is how you get a real total, not a second bookkeeping system
    tracking the same fact). context_pct logged per-entry so a future
    richer view (a segmented history bar, one color per turn) can be
    reconstructed from these entries directly -- not built yet, this is
    just making sure the data needed for it exists from day one.

    Account is the resolved claude_account: cascade when a note/notebook
    actually set one (e.g. nb-web:help) -- real project/aspect accounting,
    matching the same convention dev_timelog.md already uses by hand.
    Falls back to a model-based label (claude-modal:<model>) for anything
    untagged, so every entry still has *some* account rather than a guess.
    Model is always logged in the comment either way, so per-model cost
    stays queryable (grep) even when the account itself is project-based.

    Pure append, never rewrites existing content -- same file-safety
    reasoning as everywhere else in this repo that avoids --overwrite-
    shaped bugs: nothing here can ever corrupt a prior entry, worst case
    is a missing one if this itself throws.
    """
    try:
        date    = datetime.now().strftime('%Y-%m-%d')
        account = account or f'claude-modal:{model or "default"}'
        comment = (f'session: {session_id} · notebook: {notebook} · '
                   f'selector: {selector} · model: {model or "default"} · '
                   f'tokens: {tokens} · cost: ${cost:.4f} · context: {context_pct}%')
        block = (f'\n## {date}\n```timedot\n{date}\n'
                 f'{account}  {hours}  ; {comment}\n```\n')
        with open(_AGENT_SESSIONS_PATH, 'a') as f:
            f.write(block)
        env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        nb_root = NB_DIR / 'claude'
        subprocess.run(['git', 'add', 'accounting/agent_sessions.md'],
                       cwd=str(nb_root), capture_output=True, env=env)
        subprocess.run(['git', 'commit', '-m', f'[nb] Log agent session: {model or "default"}'],
                       cwd=str(nb_root), capture_output=True, env=env)
    except Exception:
        pass  # logging must never break the actual answer path


def _ensure_note_ai_stats_baseline(selector):
    """Write claude_status: the moment an ask starts, before the (possibly
    slow, possibly abandoned) claude -p call even runs -- confirmed real
    2026-07-10: a slow response or an abandoned tab shouldn't mean the note
    never shows any trace that something was asked. 'initiated' is a floor
    marker, not a claim of progress -- safe to (re)write unconditionally.
    Namespaced claude_status:/claude_context: (not the generic status:) --
    status: is already a core nb-web FM key with its own, different
    meaning (a project's own lifecycle, e.g. status: active/draft);
    writing the bare key would have silently clobbered that on any note
    that already used it, confirmed real risk 2026-07-10, caught before
    shipping. claude_ask: and claude_context: aren't written here -- the
    session id and context level genuinely aren't known until the call
    completes, and the client's own fresh-start block already gives
    instant visual feedback regardless of FM state.
    """
    try:
        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            return
        raw = fpath.read_text(errors='replace')
        fields = {'claude_status': 'initiated'}
        # Stamp type: todo the first time a session touches a plain todo --
        # never overrides an existing type (a type:project note asked a
        # question stays type:project), and only for notes that actually
        # look like a todo (# [ ] / # [x] body) so an ordinary note never
        # gets mislabeled. classify() already infers 'todo' from filename
        # regardless of this -- the point of stamping it into FM is making
        # it a real, visible fact on the note once a real session exists,
        # not just an internal classification.
        meta, body = parse_frontmatter(raw)
        if 'type' not in meta and body.lstrip().startswith(('# [ ]', '# [x]')):
            fields['type'] = 'todo'
        patched = _patch_fm_fields(raw, **fields)
        if patched == raw:
            return  # nothing to change -- skip a no-op commit
        fpath.write_text(patched)
        notebook = fpath.relative_to(NB_DIR).parts[0]
        nb_path  = NB_DIR / notebook
        if (nb_path / '.git').exists():
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            subprocess.run(['git', 'add', str(fpath)], capture_output=True, cwd=str(nb_path), env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb-web] AI stats: {fpath.name} (started)'],
                           capture_output=True, cwd=str(nb_path), env=env)
    except Exception:
        pass  # never break the ask path


def _update_note_ai_stats(selector, context_pct, session_id='', status=None):
    """claude_context: (current window-fill snapshot, overwritten each
    call -- not cumulative, there's nothing to sum: it's "how full is the
    window right now") and, when known, claude_ask: session id -- written
    at the same checkpoint as the accounting ledger entry, one
    read-patch-write-commit pass, not two. Token/cost totals live only in
    the ledger (claude:accounting/agent_sessions.md, _log_agent_session)
    -- deliberately no cumulative token counter here, that would be a
    second bookkeeping system tracking the same fact the ledger already
    tracks correctly. claude_ask: <session_id> is what lets the claude_ask
    barblock (nbweb-claude.js) resume the same conversation next time the
    note is opened, instead of only remembering it for as long as the
    browser tab stays on that page.

    status, when given, overrides claude_status -- used only by the
    circuit-breaker/timeout path (status='waiting', the same "stopped,
    needs feedback" red-bar meaning the list-row visual spec already
    defines) so a tripped run is visibly distinct from one still quietly
    sitting at its 'initiated' baseline. A normal completion passes
    nothing here and leaves claude_status untouched, same as before.
    """
    try:
        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            return
        raw = fpath.read_text(errors='replace')
        fields = {'claude_context': context_pct}
        if session_id:
            fields['claude_ask'] = session_id
        if status:
            fields['claude_status'] = status
        patched = _patch_fm_fields(raw, **fields)
        fpath.write_text(patched)
        notebook = fpath.relative_to(NB_DIR).parts[0]
        nb_path  = NB_DIR / notebook
        if (nb_path / '.git').exists():
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            subprocess.run(['git', 'add', str(fpath)], capture_output=True, cwd=str(nb_path), env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb-web] AI stats: {fpath.name}'],
                           capture_output=True, cwd=str(nb_path), env=env)
    except Exception:
        pass  # never break the answer path


_CLAUDE_SESSION_PLACEHOLDER = '__NBWEB_SESSION__'

_CLAUDE_WRITE_GUIDANCE = (
    "You have an append_to_note MCP tool that appends content to the current "
    "note's body. This is a firm rule, not a judgment call: whenever your "
    "response involves writing or describing an actual code change -- not "
    "just answering a question in prose -- always append a fenced "
    "```claude_code codeblock via append_to_note, every single time, even if "
    "your prose answer is itself complete and correct. The person on the "
    "other end wants to watch the real work happen (commits landing, files "
    "changing) and be able to interrupt if something goes sideways -- an "
    "accurate description of a change is not a substitute for showing it "
    "happen live. Do not decide the work 'doesn't count' as commands just "
    "because you reached it through MCP tools rather than a shell -- if code "
    "changed or will change, open the terminal. Write the command as exactly "
    f"\"claude --resume {_CLAUDE_SESSION_PLACEHOLDER}\" -- {_CLAUDE_SESSION_PLACEHOLDER} "
    "is a literal placeholder token (copy it verbatim, do not invent a "
    "session id yourself); the server substitutes the real session id in "
    "after your response, once it's known. Do not add a `|label` suffix -- no "
    "pipe character at all -- or the block sits as a pending click-to-launch "
    "widget instead of starting immediately; the whole point is that it's "
    "already running by the time the person looks at the note. Use "
    "append_to_note for anything that should persist in the note itself "
    "(codeblocks, timedot entries, working notes); keep your direct answer "
    "for conversation. After using "
    "append_to_note, call the reload_note tool once so the note refreshes "
    "in the user's browser -- otherwise they won't see the change until "
    "they refresh it themselves. When referring to a note in your reply, use "
    "the numeric selector (e.g. docs:29) internally for tool calls and links, "
    "but when describing it in prose use notebook:Title (the exact title the "
    "tool returned) instead -- an id number means nothing to the person "
    "reading the answer. You also have create_note, toggle_todo, and "
    "set_annotation -- each wraps the same endpoint the UI itself uses for "
    "that action (see .rules/mcp-tools.md). Prefer these over append_to_note "
    "when the request actually matches one of them (creating a new note, "
    "closing a todo, setting an annotation) -- append_to_note is for content "
    "that belongs inside an existing note's body (codeblocks, timedot "
    "entries, working notes), not a substitute for the more specific tool. "
    "Before calling create_note, always call list_templates first -- if a "
    "template matches the note's intended type, pass its path as "
    "template_path rather than hand-writing the note's shape yourself."
)

_CLAUDE_GOAL_GUIDANCE = (
    "This note may carry a /goal-mode setup, written via the set_goal_fields "
    "tool: claude_goal: (a completion condition), claude_goal_bound: (a turn "
    "count), and claude_goal_scope: (comma-separated file patterns the work "
    "must stay within). Only call set_goal_fields when the user explicitly "
    "asks you to draft, propose, or revise a goal for this note -- never "
    "propose one unprompted, and never invoke /goal yourself; a human "
    "reviews and launches it separately (the Run Goal button), which is "
    "the whole point of writing the proposal to FM instead of just saying "
    "it in chat. "
    "A good condition names one measurable end state and how to prove it "
    "-- 'grep confirms zero hardcoded colors remain in styles.css', not "
    "'make the CSS better'. Whatever must actually happen has to be *in* "
    "the condition text itself: the evaluator that checks a running goal "
    "only judges the stated condition against what you've surfaced in the "
    "conversation, never anything from a todo's surrounding prose or your "
    "own chat reply -- confirmed real, a goal that completed correctly "
    "still skipped an unstated 'also bump sw.js' instruction because it was "
    "only ever in the note's body text, not the condition. Do not fold a "
    "turn or time limit into the condition text (no 'or stop after N "
    "turns' inside claude_goal: itself) -- that belongs in claude_goal_bound: "
    "as a plain integer, appended automatically only when the goal is "
    "actually launched. Propose claude_goal_scope: whenever the task's "
    "file footprint is inferable (a single file, a directory, or a glob) "
    "-- it's a real safety guardrail the server enforces externally, not "
    "just documentation of intent. After calling set_goal_fields, call "
    "reload_note so the proposal is visible immediately, and still explain "
    "what you proposed and why in your own reply -- the FM write is the "
    "durable, editable record; the chat explanation is what the human "
    "actually reads to decide whether to launch it. "
    "Before drafting a goal, check this note's current FM for "
    "claude_account: -- if it's missing, say so in your reply (don't "
    "silently proceed). Without it, this session's working directory "
    "falls back to the notes notebook instead of the actual code repo, "
    "so CLAUDE.md and other project context never get a chance to "
    "auto-load. Suggest a value if the todo's own content makes the "
    "project obvious (e.g. mentions of app.py/main.js -> nb-web), but "
    "never set it yourself -- there's no tool for that, and it's a "
    "deliberate human decision: setting claude_account: on a note that "
    "already has an active claude_ask: session breaks that session's "
    "ability to --resume from a different working directory than it "
    "originally started in (confirmed real 2026-07-12) -- safe to add "
    "before a session exists, never to 'fix' one already in progress."
)

_HAIKU_RULES_PATH = Path.home() / '.nb' / '.rules' / 'haiku.md'


def _load_haiku_guidance():
    """Assistant-mode system prompt for haiku-tier sessions, replacing
    _CLAUDE_WRITE_GUIDANCE entirely rather than combining with it -- the
    dev-oriented write/codeblock instructions don't apply to this tier.
    Read fresh every call (not cached) so edits to haiku.md take effect on
    the next question, no server restart needed -- it's just a file read,
    not a code change. Empty string (not an exception) if the file is
    missing, so a not-yet-written rules file degrades to "no special
    guidance" rather than a 500.
    """
    try:
        return _HAIKU_RULES_PATH.read_text(errors='replace')
    except OSError:
        return ''


def _substitute_session_placeholder(selector, session_id):
    """Fill in the real session_id after the fact -- Claude can't know its
    own session_id while still generating the answer that contains it (only
    surfaces in the JSON envelope after the CLI process exits), so it writes
    a literal placeholder via append_to_note and this closes the loop in the
    same request, right after the id becomes known. No-ops if the
    placeholder isn't present (most answers don't use it).
    """
    fpath = _resolve_to_nb_path(selector)
    if not fpath or not fpath.is_file():
        return
    try:
        text = fpath.read_text(errors='replace')
    except OSError:
        return
    if _CLAUDE_SESSION_PLACEHOLDER not in text:
        return
    fpath.write_text(text.replace(_CLAUDE_SESSION_PLACEHOLDER, session_id))
    nb_root = NB_DIR / selector.split(':')[0]
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
    try:
        rel = fpath.relative_to(nb_root)
        subprocess.run(['git', 'add', str(rel)], cwd=str(nb_root), capture_output=True, env=env)
        subprocess.run(['git', 'commit', '-m', '[nb] Edit: fill in claude session id'],
                        cwd=str(nb_root), capture_output=True, env=env)
    except ValueError:
        pass


@app.route('/api/claude/mark-reload', methods=['POST'])
def api_claude_mark_reload():
    """Called by the reload_note MCP tool, immediately after append_to_note.
    Flips a per-token flag that api_claude_ask checks once the CLI process
    exits, so the *same* general-purpose refresh action a human triggers via
    the toolbar button also fires for Claude -- one mechanism, two callers,
    not a Claude-only side channel."""
    token = request.headers.get('X-Nbweb-Mcp-Token')
    entry = _MCP_TOKENS.get(token)
    if not entry:
        return jsonify({'error': 'invalid or expired MCP token'}), 401
    entry['reload'] = True
    return jsonify({'ok': True})


@app.route('/api/claude/set-permissions', methods=['POST'])
def api_claude_set_permissions():
    """Set the claude_permissions: scope for a note -- the checkbox row
    next to Ask in the claude_ask barblock calls this on every change.
    Read fresh by _claude_permission_flags() at the moment a claude_code
    terminal actually spawns, so a checkbox change takes effect on the
    next launch without needing to touch an already-running session.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403
    data     = request.get_json(silent=True) or {}
    selector = (data.get('selector') or '').strip()
    perms    = data.get('permissions') or []
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    valid = [p for p in perms if p in _CLAUDE_PERMISSION_SCOPES]
    try:
        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            return jsonify({'error': 'not found'}), 404
        raw = fpath.read_text(errors='replace')
        patched = _patch_fm_fields(raw, claude_permissions=','.join(valid))
        fpath.write_text(patched)
        notebook = fpath.relative_to(NB_DIR).parts[0]
        nb_path  = NB_DIR / notebook
        if (nb_path / '.git').exists():
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            subprocess.run(['git', 'add', str(fpath)], capture_output=True, cwd=str(nb_path), env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb-web] Claude permissions: {fpath.name}'],
                           capture_output=True, cwd=str(nb_path), env=env)
        return jsonify({'success': True, 'permissions': valid})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/claude/set-account', methods=['POST'])
def api_claude_set_account():
    """Set claude_account: on a note -- the pre-flight config modal's
    Account field. Same shape as /api/claude/set-permissions exactly
    (_patch_fm_fields + scoped commit). No validation against
    .manifest.md's own repo list here -- the field's <datalist> already
    steers toward real names, but a value naming an aspect
    (nb-web:help) or a not-yet-registered project is still a legitimate
    thing to type, same tolerance _resolve_repo_cwd itself already has.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403
    data     = request.get_json(silent=True) or {}
    selector = (data.get('selector') or '').strip()
    account  = str(data.get('account') or '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    try:
        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            return jsonify({'error': 'not found'}), 404
        raw = fpath.read_text(errors='replace')
        patched = _patch_fm_fields(raw, claude_account=account)
        fpath.write_text(patched)
        notebook = fpath.relative_to(NB_DIR).parts[0]
        nb_path  = NB_DIR / notebook
        if (nb_path / '.git').exists():
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            subprocess.run(['git', 'add', str(fpath)], capture_output=True, cwd=str(nb_path), env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb-web] Claude account: {fpath.name}'],
                           capture_output=True, cwd=str(nb_path), env=env)
        return jsonify({'success': True, 'account': account})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/claude/repo-files')
def api_claude_repo_files():
    """Real filenames for the pre-flight config modal's File scope
    <datalist> -- git ls-files against the repo a selector (or an
    explicit, possibly-unsaved account override) resolves to, so scope
    patterns can be picked from what's actually there instead of typed
    blind. Capped well short of anything that would make the datalist
    unwieldy; not meant to replace a real file browser.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403
    selector = (request.args.get('selector') or '').strip()
    account  = (request.args.get('account') or '').strip()
    if account:
        project = account.split(':')[0].strip()
        local = _manifest_repo_paths().get(project)
        path = Path(local).expanduser() if local else None
        cwd = str(path) if path and path.is_dir() else ''
    else:
        cwd = _resolve_repo_cwd(selector) if selector else ''
    if not cwd:
        return jsonify({'files': []})
    result = _repo_git(Path(cwd), 'ls-files')
    if result.returncode != 0:
        return jsonify({'files': []})
    files = [f for f in result.stdout.splitlines() if f.strip()][:300]
    return jsonify({'files': files})


@app.route('/api/claude/set-goal', methods=['POST'])
def api_claude_set_goal():
    """Write claude_goal:/claude_goal_bound:/claude_goal_scope: onto a note
    -- the backing endpoint for the set_goal_fields MCP tool, the mechanism
    that turns "draft me a goal" into a durable, editable, reviewable fact
    on the note instead of just chat prose the human would have to
    transcribe into FM by hand before the Run Goal button has anything to
    read. Only a field actually present in the request body is touched --
    the tool only sends the ones it means to set/revise, so calling this
    to fix just the bound doesn't clobber an already-good condition or
    scope back to empty.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403
    data     = request.get_json(silent=True) or {}
    selector = (data.get('selector') or '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400

    fields = {}
    if 'goal' in data:
        fields['claude_goal'] = str(data.get('goal') or '')
    if 'scope' in data:
        fields['claude_goal_scope'] = str(data.get('scope') or '')
    if 'bound' in data:
        bound = data.get('bound')
        if bound in (None, ''):
            fields['claude_goal_bound'] = ''
        else:
            try:
                fields['claude_goal_bound'] = str(int(bound))
            except (TypeError, ValueError):
                return jsonify({'error': 'bound must be an integer'}), 400
    if not fields:
        return jsonify({'error': 'nothing to set'}), 400

    try:
        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            return jsonify({'error': 'not found'}), 404
        raw = fpath.read_text(errors='replace')
        patched = _patch_fm_fields(raw, **fields)
        fpath.write_text(patched)
        notebook = fpath.relative_to(NB_DIR).parts[0]
        nb_path  = NB_DIR / notebook
        if (nb_path / '.git').exists():
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            subprocess.run(['git', 'add', str(fpath)], capture_output=True, cwd=str(nb_path), env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb-web] Claude goal proposed: {fpath.name}'],
                           capture_output=True, cwd=str(nb_path), env=env)
        return jsonify({'success': True, **fields})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/claude/end-session', methods=['POST'])
def api_claude_end_session():
    """Explicit session-end action -- kills the tmux session backing any
    claude_code terminal for this note (best-effort, fine if none is
    running) and marks claude_status: stopped, so an ended session
    actually stops looking like something still in flight instead of
    persisting in whatever state it was last left in. Deliberately not
    claude_status: done -- "done" reads as the task finished
    successfully, which a human-initiated stop never claims; falls
    through to the default grey the same as any other unrecognized
    status (working/waiting/done are the only colored ones), correctly
    distinct from a genuine successful completion. This is the piece that
    was missing before tmux persistence shipped -- sessions could run
    forever with nothing to explicitly close them.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403
    data     = request.get_json(silent=True) or {}
    selector = (data.get('selector') or '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    try:
        fpath = _resolve_to_nb_path(selector)
        if not fpath or not fpath.is_file():
            return jsonify({'error': 'not found'}), 404
        raw = fpath.read_text(errors='replace')
        meta, _ = parse_frontmatter(raw)
        session_id = str(meta.get('claude_ask', '') or '')
        if session_id and shutil.which('tmux'):
            tmux_name = 'claude-' + re.sub(r'[^a-zA-Z0-9_-]', '', session_id)
            subprocess.run(['tmux', 'kill-session', '-t', tmux_name], capture_output=True)
        patched = _patch_fm_fields(raw, claude_status='stopped')
        fpath.write_text(patched)
        notebook = fpath.relative_to(NB_DIR).parts[0]
        nb_path  = NB_DIR / notebook
        if (nb_path / '.git').exists():
            env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
            subprocess.run(['git', 'add', str(fpath)], capture_output=True, cwd=str(nb_path), env=env)
            subprocess.run(['git', 'commit', '-m', f'[nb-web] Claude session ended: {fpath.name}'],
                           capture_output=True, cwd=str(nb_path), env=env)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _ledger_cost_for_selector(selector):
    """Sum tokens/cost from claude:accounting/agent_sessions.md for a given
    selector -- the ledger is the single source of truth (_log_agent_session),
    this queries it fresh rather than trusting any cached total. Read-only,
    tolerant of any parse issue (returns zeros rather than erroring the page).
    """
    total_tokens, total_cost, entries = 0, 0.0, 0
    try:
        text = _AGENT_SESSIONS_PATH.read_text(errors='replace')
    except OSError:
        return {'tokens': 0, 'cost': 0.0, 'entries': 0}
    needle = f'selector: {selector} ·'
    for line in text.splitlines():
        if needle not in line:
            continue
        m_tok  = re.search(r'tokens:\s*(\d+)', line)
        m_cost = re.search(r'cost:\s*\$([\d.]+)', line)
        if m_tok:
            total_tokens += int(m_tok.group(1))
        if m_cost:
            total_cost += float(m_cost.group(1))
        entries += 1
    return {'tokens': total_tokens, 'cost': round(total_cost, 4), 'entries': entries}


@app.route('/api/claude/session-cost')
def api_claude_session_cost():
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403
    selector = (request.args.get('selector') or '').strip()
    if not selector:
        return jsonify({'error': 'selector required'}), 400
    result = _ledger_cost_for_selector(selector)
    # The pre-flight config modal's spend/limits display reads these --
    # same module constants _stream_claude_ask's circuit breaker actually
    # enforces, not a second hardcoded copy that could drift.
    result['max_turns']      = _CLAUDE_MAX_TURNS
    result['max_new_tokens'] = _CLAUDE_MAX_NEW_TOKENS
    return jsonify(result)


def _stream_claude_ask(user, selector, question, context, resume):
    """Core claude -p / --resume runner -- shared by the synchronous POST
    endpoint (api_claude_ask) and the live websocket one (ws_claude_ask),
    so the circuit breaker, scope guardrail, rate-limit tracking, ledger
    logging, and FM updates all happen in exactly one place regardless of
    which transport a caller uses, rather than risking two copies drifting
    apart. A generator: yields live progress events as the stream arrives
    (kind: 'text' | 'tool_use' | 'rate_limit'), then exactly one final
    event (kind: 'done' with the full response dict shaped exactly like
    the old single-shot /api/claude/ask response, or kind: 'error' with a
    message + http status) once everything is finished -- normal
    completion, a circuit-breaker/scope trip, or a timeout, all the same
    as before this was split out. The POST endpoint drains this and
    returns only the final event, reproducing prior behavior unchanged;
    the websocket endpoint pushes every intermediate event live as it's
    yielded, then the same final one.
    """
    # cwd double-duty (design doc §4): run inside the note's notebook dir so
    # CLAUDE.md/.rules auto-load for free, same trick the real dev sessions use.
    # This is the fallback, not the first choice -- a todo living in the
    # `claude` notes notebook is very often actually *about* a different
    # codebase entirely (nb-web, tw-web, ...), and the notes notebook
    # itself never has that codebase's own CLAUDE.md in it. Confirmed real
    # 2026-07-12 (claude:87): an ask session cwd'd into ~/.nb/claude/ had
    # no way to discover nb-web existed at all.
    note_path = _resolve_to_nb_path(selector) if selector else None
    notebook = _notebook_for_path(note_path) if note_path else ''
    cwd = NB_DIR
    if notebook:
        candidate = NB_DIR / notebook
        if candidate.is_dir():
            cwd = candidate
    repo_cwd = _resolve_repo_cwd(selector) if selector else ''
    if repo_cwd:
        cwd = Path(repo_cwd)

    if selector:
        _ensure_note_ai_stats_baseline(selector)

    cmd = ['claude', '-p', question, '--output-format', 'stream-json', '--verbose']
    model = _resolve_claude_model_flag(selector)
    if model:
        cmd += ['--model', model]
    if resume:
        cmd += ['--resume', resume]
    scope_patterns = _resolve_claude_goal_scope(selector) if selector else []
    mcp_config_path = None
    token = None
    has_mcp = _NBWEB_CLAUDE_MCP_SERVER.exists()
    prompt_parts = []
    context_prompt = _build_context_prompt(selector, context)
    if context_prompt:
        prompt_parts.append(context_prompt)
    note_text_block = _build_note_text_block(context)
    if note_text_block:
        prompt_parts.append(note_text_block)
    if model == 'haiku':
        # Assistant mode: haiku.md replaces the dev-oriented write guidance
        # entirely -- not additive. Tool access is unchanged for now
        # (deliberately not narrowed yet), only the instructions are.
        haiku_guidance = _load_haiku_guidance()
        if haiku_guidance:
            prompt_parts.append(haiku_guidance)
    elif has_mcp:
        prompt_parts.append(_CLAUDE_WRITE_GUIDANCE)
        prompt_parts.append(_CLAUDE_GOAL_GUIDANCE)
        if _agent_protocol_enabled(selector, notebook):
            # Opt-in per notebook (or system-wide from root .nb.md) via
            # claude_agent: true -- not hardcoded to the `claude` notebook,
            # since a todo tagged #agent #discuss means the same thing
            # anywhere. An ask on a notebook that never opted in has no
            # use for this vocabulary, no reason to tax the call with it.
            agent_orientation = _load_agent_orientation()
            if agent_orientation:
                prompt_parts.append(agent_orientation)
    if prompt_parts:
        cmd += ['--append-system-prompt', '\n\n'.join(prompt_parts)]
    if has_mcp:
        token = _mint_mcp_token(user)
        mcp_config = {
            'mcpServers': {
                'nbweb': {
                    'command': 'python3',
                    'args':    [str(_NBWEB_CLAUDE_MCP_SERVER)],
                    'env': {
                        'NBWEB_MCP_TOKEN': token,
                        'NBWEB_MCP_BASE':  f'http://127.0.0.1:{PORT}',
                        'NBWEB_MCP_TIER':  'haiku' if model == 'haiku' else 'dev',
                    },
                },
            },
        }
        # Live queryable graph access alongside the static CLAUDE.md nudge --
        # confirmed 2026-07-12 that two independently-named servers under one
        # --strict-mcp-config both load and are both independently callable
        # (see claude:nbweb-claude_—_graphify_integration_2026-07-12.md #4).
        # Only added when the resolved cwd actually has a graph to serve --
        # graphify-mcp errors out immediately on a missing/empty graph.json,
        # so this must never be added speculatively.
        graphify_graph = Path(cwd) / 'graphify-out' / 'graph.json'
        if shutil.which('graphify-mcp') and graphify_graph.is_file():
            mcp_config['mcpServers']['graphify'] = {
                'command': 'graphify-mcp',
                'args':    [str(graphify_graph)],
            }
        fd, mcp_config_path = tempfile.mkstemp(prefix='nbweb-mcp-', suffix='.json')
        with os.fdopen(fd, 'w') as f:
            json.dump(mcp_config, f)
        cmd += ['--mcp-config', mcp_config_path, '--strict-mcp-config']

    # 300s, not 120s -- profiled 2026-07-10: a genuine multi-hop MCP task
    # isn't slow because of round-trip latency (measured ~10-150ms per
    # call, nowhere near enough to explain 120s on its own), it's slow
    # because a deep task legitimately needs many sequential reasoning
    # turns and each one takes real generation time. 120s was an arbitrary
    # wall a sufficiently complex task would always eventually hit; this
    # just moves the wall further out.
    #
    # Streaming Popen, not a single blocking subprocess.run() -- confirmed
    # live 2026-07-11/12 (see claude:nbweb-claude_—_goal_mode_exploration_
    # 2026-07-11.md): --output-format stream-json emits one JSON event per
    # line as the CLI works (system/init, assistant messages including
    # tool_use, tool_result, rate_limit_event, and a final type:result
    # event carrying exactly the same fields plain `json` mode used to
    # hand back in one shot -- so parsing that last event reproduces the
    # old behavior exactly). This is the foundation goal-mode's turn/cost
    # circuit-breaker, scope guardrail, and live UX all need -- none of
    # those are wired up here yet, none are buildable on a single blocking
    # call either. --verbose is not optional: the CLI refuses stream-json
    # under --print without it (confirmed by trying).
    #
    # stderr goes to a real tempfile, not PIPE -- reading two live pipes
    # concurrently without a dedicated drain thread risks the classic
    # subprocess deadlock the moment either OS pipe buffer fills; a
    # tempfile sidesteps that entirely since stderr's content is only
    # needed once, after the process has already exited.
    #
    # Circuit breaker -- confirmed real 2026-07-11/12 (see
    # claude:nbweb-claude_—_goal_mode_exploration_2026-07-11.md): a stated
    # "or stop after N turns" bound inside a /goal condition is prose the
    # model may or may not honor, not a mechanical limit -- a real test ran
    # 51 turns against a stated 15, and there's no --max-turns flag in this
    # CLI to lean on instead. This is the external enforcement that has to
    # exist regardless of what the condition text says. Tracks *token*
    # count, not a hardcoded dollar figure -- Anthropic's per-token pricing
    # already lives only in the `claude` CLI's own final response, never
    # duplicated here, and a hand-maintained price table would silently
    # drift stale. new_tokens deliberately excludes cache_read_input_tokens:
    # a resumed session's cache-read cost is cheap and mostly reflects
    # carrying forward existing history, not new work happening right now
    # -- counting it would penalize long, legitimate --resume'd
    # conversations for their own accumulated context. Thresholds are a
    # blunt safety net, not a calibrated budget system -- picked from the
    # one real data point so far (a genuine 51-turn/~93k-new-token Menu CSS
    # fix), generous enough not to interrupt real work like that, tight
    # enough to stop something an order of magnitude worse. Revisit once
    # more real usage exists, same posture as this doc's other budget
    # questions.
    stderr_fd, stderr_path = tempfile.mkstemp(prefix='nbweb-claude-stderr-', suffix='.log')
    stderr_file = os.fdopen(stderr_fd, 'w')
    stop_reason           = None   # None | 'timeout' | 'max_turns' | 'max_tokens' | 'scope'
    scope_breach          = ''
    proc                  = None
    timer                 = None
    init_session_id       = ''
    last_assistant_text   = ''
    last_usage            = {}
    turn_count            = 0
    new_tokens            = 0
    rate_limits           = {}   # rateLimitType -> latest rate_limit_info seen
    final_payload         = None
    try:
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=stderr_file,
                text=True, bufsize=1,
            )
        except FileNotFoundError:
            yield {'kind': 'error', 'message': 'claude CLI not found on this host', 'status': 502}
            return

        def _on_timeout():
            nonlocal stop_reason
            stop_reason = stop_reason or 'timeout'
            proc.kill()

        timer = threading.Timer(300, _on_timeout)
        timer.start()

        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = evt.get('type')
            if etype == 'system' and evt.get('subtype') == 'init':
                init_session_id = evt.get('session_id') or init_session_id
            elif etype == 'rate_limit_event':
                info = evt.get('rate_limit_info') or {}
                rl_type = info.get('rateLimitType', 'unknown')
                rate_limits[rl_type] = info
                yield {'kind': 'rate_limit', 'rate_limits': list(rate_limits.values())}
            elif etype == 'assistant':
                msg = evt.get('message') or {}
                for block in msg.get('content', []):
                    if block.get('type') == 'text' and block.get('text'):
                        last_assistant_text = block['text']
                        yield {'kind': 'text', 'text': block['text']}
                    elif block.get('type') == 'tool_use':
                        tool_name  = block.get('name', '')
                        tool_input = block.get('input') or {}
                        yield {'kind': 'tool_use', 'name': tool_name,
                               'summary': _summarize_tool_input(tool_name, tool_input)}
                        if scope_patterns and tool_name in _SCOPE_CHECKED_TOOLS:
                            touched = tool_input.get('file_path', '')
                            if touched and not _path_in_scope(touched, cwd, scope_patterns):
                                stop_reason  = 'scope'
                                scope_breach = touched
                usage = msg.get('usage') or {}
                if usage:
                    last_usage  = usage
                    new_tokens += (usage.get('input_tokens', 0)
                                   + usage.get('cache_creation_input_tokens', 0)
                                   + usage.get('output_tokens', 0))
                turn_count += 1
                if stop_reason == 'scope':
                    proc.kill()
                    break
                if turn_count >= _CLAUDE_MAX_TURNS:
                    stop_reason = 'max_turns'
                    proc.kill()
                    break
                if new_tokens >= _CLAUDE_MAX_NEW_TOKENS:
                    stop_reason = 'max_tokens'
                    proc.kill()
                    break
            elif etype == 'result':
                final_payload = evt
        proc.wait()
    finally:
        if timer:
            timer.cancel()
        stderr_file.close()
        if mcp_config_path:
            try:
                os.unlink(mcp_config_path)
            except OSError:
                pass

    try:
        stderr_text = Path(stderr_path).read_text(errors='replace').strip()
    except OSError:
        stderr_text = ''
    try:
        os.unlink(stderr_path)
    except OSError:
        pass

    # Stopped early (timeout or circuit breaker) -- still real, spent
    # tokens, so still logged to the ledger and reflected on the note, not
    # silently dropped the way a plain subprocess.run timeout always used
    # to be (no partial visibility existed before the streaming switch).
    # claude_status: waiting reuses the existing "stopped/needs feedback"
    # red-bar meaning the list-row visual spec already defines -- no new
    # status vocabulary needed. Session id is still known (from system/init,
    # captured before the kill), so the note stays --resume-able.
    if stop_reason:
        reason_text = {
            'timeout':    'the CLI call timed out (300s)',
            'max_turns':  f'turn limit reached ({_CLAUDE_MAX_TURNS} turns)',
            'max_tokens': f'token limit reached ({_CLAUDE_MAX_NEW_TOKENS:,} new tokens)',
            'scope':      f'tried to write outside the declared scope ({scope_breach})',
        }[stop_reason]
        payload    = {'usage': last_usage}
        session_id = init_session_id
        answer     = ((last_assistant_text + '\n\n') if last_assistant_text else '') + \
                     f'⚠ Stopped early: {reason_text}. Session is still resumable.'
    elif final_payload is None:
        if proc.returncode != 0:
            yield {'kind': 'error', 'message': stderr_text or 'claude exited non-zero', 'status': 502}
            return
        payload    = {}
        answer     = last_assistant_text
        session_id = init_session_id
    else:
        payload    = final_payload
        answer     = payload.get('result') or last_assistant_text or ''
        session_id = payload.get('session_id') or init_session_id

    account  = _resolve_claude_account(selector) if selector else ''
    tokens, cost, hours, context_pct = _extract_usage(payload, model)
    _log_agent_session(model, notebook, selector, session_id, tokens, cost, hours,
                        context_pct, account)
    if selector:
        _update_note_ai_stats(selector, context_pct, session_id,
                               status='waiting' if stop_reason else None)

    if session_id and selector:
        _substitute_session_placeholder(selector, session_id)

    # Read back the note's current FM state so the client can refresh its
    # claude_ask header (status dot, context%, account) straight from this
    # response -- a plain conversational turn doesn't set reload_flag (that
    # only fires when Claude wrote to the note body), so without this the
    # header would otherwise show stale data until the next full note load.
    header_fields = {'claude_status': '', 'claude_context': '', 'claude_account': ''}
    if selector:
        try:
            fpath = _resolve_to_nb_path(selector)
            if fpath and fpath.is_file():
                meta, _ = parse_frontmatter(fpath.read_text(errors='replace'))
                header_fields['claude_status']  = meta.get('claude_status', '')
                header_fields['claude_context'] = meta.get('claude_context', '')
                header_fields['claude_account'] = _resolve_claude_account(selector)
        except Exception:
            pass

    reload_flag = bool(token and _MCP_TOKENS.get(token, {}).get('reload'))
    yield {'kind': 'done', 'response': {
        'answer': answer, 'reload': reload_flag, 'session_id': session_id,
        'rate_limits': list(rate_limits.values()),
        **header_fields,
    }}


@app.route('/api/claude/ask', methods=['POST'])
def api_claude_ask():
    """Synchronous wrapper around _stream_claude_ask -- drains the
    generator, discarding intermediate progress events (nothing here
    needs them), and returns exactly its final 'done'/'error' event.
    Same request/response shape as before this was split out. Prefer
    ws_claude_ask (below) for anything that wants live progress.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        return jsonify({'error': 'forbidden'}), 403

    data     = request.get_json(silent=True) or {}
    selector = (data.get('selector') or '').strip()
    question = (data.get('question') or '').strip()
    context  = data.get('context') or {}
    resume   = (data.get('resume') or '').strip()
    if not question:
        return jsonify({'error': 'question required'}), 400

    for evt in _stream_claude_ask(user, selector, question, context, resume):
        if evt['kind'] == 'error':
            return jsonify({'error': evt['message']}), evt['status']
        if evt['kind'] == 'done':
            return jsonify(evt['response'])
    return jsonify({'error': 'no response from claude'}), 502  # defensive; shouldn't happen


@sock.route('/ws/claude-ask')
def ws_claude_ask(ws):
    """Live-streaming counterpart to /api/claude/ask -- same tech-level
    gate, same core runner (_stream_claude_ask), but pushes every
    intermediate event (assistant text, tool calls, rate-limit updates)
    to the browser the moment it's yielded instead of blocking until the
    whole call finishes. The synchronous POST endpoint is untouched and
    still exists for anything that doesn't need live progress.

    If the client goes away mid-stream, sends just stop being attempted
    (client_gone) -- the generator is still drained to exhaustion
    regardless, because its own tail (ledger logging, FM update) has to
    run either way, same as a plain HTTP request whose browser tab closed
    mid-request doesn't stop the server-side handler from finishing.
    """
    user = session.get('user', {})
    if not _level_gte(user.get('level', ''), 'tech'):
        try:
            ws.send(json.dumps({'kind': 'error', 'message': 'forbidden', 'status': 403}))
        except Exception:
            pass
        return

    first = ws.receive(timeout=10)
    if not first:
        return
    try:
        data = json.loads(first)
    except json.JSONDecodeError:
        try:
            ws.send(json.dumps({'kind': 'error', 'message': 'invalid request', 'status': 400}))
        except Exception:
            pass
        return

    selector = (data.get('selector') or '').strip()
    question = (data.get('question') or '').strip()
    context  = data.get('context') or {}
    resume   = (data.get('resume') or '').strip()
    if not question:
        try:
            ws.send(json.dumps({'kind': 'error', 'message': 'question required', 'status': 400}))
        except Exception:
            pass
        return

    client_gone = False
    for evt in _stream_claude_ask(user, selector, question, context, resume):
        if client_gone:
            continue
        try:
            ws.send(json.dumps(evt))
        except Exception:
            client_gone = True


if __name__ == '__main__':
    WEB_PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    _assert_nb_auto_sync_off()
    _assert_notebook_tracking()
    _install_prepush_hooks()
    _announce_setup_code()
    os.environ.pop('WERKZEUG_RUN_MAIN', None)
    os.environ.pop('WERKZEUG_SERVER_FD', None)
    if os.environ.get('NB_WEB_QUIET_REQUESTS'):   # e2e runs: no per-request log lines, errors still shown
        import logging
        logging.getLogger('werkzeug').setLevel(logging.WARNING)
    app.run(host=HOST, port=PORT, debug=DEBUG, use_reloader=False, threaded=True)
